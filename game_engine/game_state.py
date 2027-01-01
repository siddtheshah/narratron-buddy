"""Theater-defined game state, independent of story state and game concepts."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from collections.abc import Iterator
from copy import deepcopy
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from jsonschema import ValidationError as SchemaValidationError
from pydantic import Field, JsonValue, TypeAdapter

from game_engine.game_client import browser_compatible, browser_program
from game_engine.canvas_host import CanvasHost
from game_engine.canvas_contract import CanvasEvent
from game_engine.canvas_evaluation import CanvasEvaluator, ResolvedShortcut
from game_engine.game_source import find_game_file
from game_engine.game_runtime import (
    Budget, GameAction, GameStep, GameModel, GameProgram, MAX_GAME_BYTES, MAX_VALUE_BYTES,
    GameWorkBudgetExceeded, evaluate_with_recovery, validate_game_package,
)

if TYPE_CHECKING:
    from game_engine.go_cel import GoWorker, GoWorkerPool

logger = logging.getLogger(__name__)


class StoryGameCommit(GameModel):
    action: GameAction
    receipt: dict[str, JsonValue]
    pending: bool = False


class SavedGame(GameModel):
    definition_hash: str
    state: dict[str, JsonValue]
    revision: int = Field(ge=0)
    story_commits: dict[str, StoryGameCommit] = Field(default_factory=dict)


class StaleGameAction(ValueError):
    """The action was based on a state that has already changed."""


class UnauthorizedGameAction(ValueError):
    """The caller does not have permission to take this game action."""


class InvalidGameInput(ValueError):
    """The submitted arguments or chosen action are not valid."""


def _view_nodes_allow_contributor(nodes: list[JsonValue], action: GameAction) -> bool:
    for item in nodes:
        if type(item) is not dict:
            continue
        node_action = item.get("action")
        if type(node_action) is dict:
            if (
                node_action.get("name") == action.name
                and node_action.get("permission") == "contributor"
                and node_action.get("arguments") == action.arguments
            ):
                return True
        children = item.get("children")
        if type(children) is list and _view_nodes_allow_contributor(children, action):
            return True
    return False


class GameState:
    def __init__(
        self,
        directory: Path,
        persist: Callable[[], None],
        notify: Callable[..., None],
        *,
        worker: GoWorker | None = None,
        backend: Literal["auto", "go", "python"] = "auto",
        canvas_host: CanvasHost | None = None,
    ) -> None:
        self._lock = canvas_host.canvas_lock if canvas_host is not None else RLock()
        self._canvas_host = canvas_host
        self._canvas_revision = -1
        self._shortcuts: list[ResolvedShortcut] = []
        self._canvas_evaluation: CanvasEvaluator | None = None
        self._persist = persist
        self._notify = notify
        self.on_player_action: Callable[[GameAction, dict[str, JsonValue]], None] | None = None
        self.program: GameProgram | None = None
        self.state: dict[str, JsonValue] = {}
        self.revision = 0
        self.definition_hash = ""
        self.error = ""
        self._view: list[JsonValue] = []
        self._view_username = ""
        self._active_username = ""
        self._model_state: JsonValue = {}
        self._narratron_actions: dict[str, JsonValue] = {}
        self._player_actions: dict[str, JsonValue] = {}
        self._story_commits: dict[str, StoryGameCommit] = {}
        self._serialized_snapshot: SavedGame | None = None
        self._serialized_payload: dict[str, JsonValue] = {}
        self._client: dict[str, JsonValue] | None = None
        self._dedicated_worker = worker is not None
        self._worker: GoWorker | None = worker
        self._worker_pool: GoWorkerPool | None = None
        self._package_key = ""
        self.operation_metrics: dict[str, int] = {}

        if self._worker is None:
            selected = backend if backend != "auto" else os.environ.get("NARRATRON_CEL_BACKEND", "go").strip().lower()
            if selected not in ("auto", "go", "python"):
                raise ValueError(f"Unknown CEL backend: {selected}")
            if selected in ("auto", "go"):
                from game_engine.go_cel import shared_go_worker_pool

                self._worker_pool = shared_go_worker_pool()
                if self._worker_pool is not None:
                    self._worker = self._worker_pool.workers[0]
                if selected == "go" and self._worker is None:
                    raise RuntimeError("CEL-Go worker binary is not available. Build game_engine/cel_go_worker or set NARRATRON_CEL_GO_WORKER.")

        try:
            path = find_game_file(directory)
            if path is None:
                logger.debug("[GameState] No game package found at %s", directory)
                return
            if not path.resolve().is_relative_to(directory.resolve()) or path.stat().st_size > MAX_GAME_BYTES:
                raise ValueError("Game package path or size is invalid.")
            content = path.read_bytes()
            self.definition_hash = sha256(content).hexdigest()
            if self._worker is not None:
                from game_engine.go_cel import load_go_package

                # Assets are part of a package too. Separate instances must not
                # alias cached definitions with different or updated SVG files.
                self._package_key = "" if self._dedicated_worker else uuid4().hex
                if self._worker_pool is not None:
                    with self._worker_pool.borrow() as pooled_worker:
                        self._worker = pooled_worker
                        self.program = load_go_package(
                            pooled_worker, content, filename=path.name, game_dir=path.parent,
                            package_key=self._package_key, auto_start=True,
                        )
                else:
                    self.program = load_go_package(
                        self._worker, content, filename=path.name, game_dir=path.parent,
                        package_key=self._package_key,
                    )
                self.operation_metrics = dict(self._worker.last_metrics)
            else:
                self.definition_hash = ""
                self.program = validate_game_package(content, filename=path.name, game_dir=path.parent)
                self.definition_hash = sha256(content).hexdigest()
            self._client = browser_program(self.program)
            if self.program.panel_html is not None:
                hash_input = content + b"\x00panel\x00" + self.program.panel_html.encode("utf-8")
                if self.program.panel_assets:
                    assets_bytes = json.dumps(
                        self.program.panel_assets, sort_keys=True, separators=(",", ":"),
                    ).encode("utf-8")
                    hash_input += b"\x00assets\x00" + assets_bytes
                self.definition_hash = sha256(hash_input).hexdigest()
            self.state = json.loads(json.dumps(self.program.definition.initial))
            self._view = json.loads(json.dumps(self.program.initial_view))
            self._model_state = json.loads(json.dumps(self.program.initial_model_state))
            self._narratron_actions = json.loads(json.dumps(self.program.initial_narratron_actions))
            self._player_actions = json.loads(json.dumps(self.program.initial_player_actions))
            logger.debug(
                "[GameState] Loaded game package from %s (definition_hash=%s, revision=%d, initial_state=%s)",
                path,
                self.definition_hash[:8],
                self.revision,
                self.state,
            )
        except Exception as exc:
            logger.warning("Game package failed to load: %s", exc, exc_info=True)
            self.definition_hash = ""
            self.error = "Game package could not be loaded. Check its declaration and CEL expressions."
            self.program = None

    @property
    def worker(self) -> GoWorker | None:
        return self._worker

    def _go_request(self, message: dict[str, JsonValue]) -> JsonValue:
        assert self._worker is not None and self.program is not None
        if self._worker_pool is None:
            try:
                return self._worker.request(message)
            finally:
                self.operation_metrics = dict(self._worker.last_metrics)
        with self._worker_pool.borrow() as worker:
            self._worker = worker
            worker.ensure_started()
            if self._package_key not in worker.loaded_packages:
                worker.load(self.program, package=self._package_key)
            try:
                return worker.request(message)
            finally:
                self.operation_metrics = dict(worker.last_metrics)

    def _prepare(self, state: dict[str, JsonValue], budget: Budget | None = None, *, username: str | None = None) -> list[JsonValue]:
        assert self.program is not None
        effective_username = self._active_username if username is None else username
        if self.program.definition.canvas_api is not None and self._canvas_host is not None:
            snapshot = self._canvas_host.canvas_observation()
            with self._canvas_engine() as evaluator:
                prepared = evaluator.prepare(state, snapshot, username=effective_username)
            self._view, self._model_state, self._narratron_actions, self._player_actions = (
                prepared.view, prepared.model_state, prepared.actions, prepared.player_actions,
            )
            self._view_username = effective_username
            self._canvas_revision = snapshot.revision
            self._shortcuts = prepared.shortcuts
            return self._view
        if self._worker is not None:
            from game_engine.go_cel import Prepared, validate_prepared

            logger.debug("[GameState] Preparing state (revision=%d): %s", self.revision, state)
            message: dict[str, JsonValue] = {"op": "prepare", "state": state, "username": effective_username}
            if self._package_key:
                message["package"] = self._package_key
            result = self._go_request(message)
            prepared = Prepared.model_validate(result)
            view = validate_prepared(self.program, prepared)
            self._view = view
            self._view_username = effective_username
            self._model_state = prepared.model_state
            self._narratron_actions = prepared.actions
            self._player_actions = prepared.player_actions
            logger.debug(
                "[GameState] Prepared state successfully (nodes=%d, actions=%s)",
                len(view),
                list(prepared.actions.keys()),
            )
            return view

        if budget is None:
            def prepare(budget: Budget) -> list[JsonValue]:
                return self._prepare(state, budget, username=effective_username)

            return evaluate_with_recovery(prepare)
        logger.debug("[GameState] Preparing state (revision=%d): %s", self.revision, state)
        if len(json.dumps(state, allow_nan=False).encode("utf-8")) > MAX_VALUE_BYTES:
            raise ValueError("Game state exceeds its size budget.")
        execution = self.program.execution(username=effective_username)
        execution.budget = budget
        budget.nodes = 0
        context = execution.context(state)
        execution.validate(state, context)
        view = execution.render_presentation(context)
        if len(json.dumps(view).encode("utf-8")) - execution.svg_expanded_bytes > MAX_VALUE_BYTES:
            raise ValueError("Rendered view exceeds its size budget.")
        model_state, actions, player_actions = execution.model_context(context)
        self._view = view
        self._view_username = effective_username
        self._model_state = model_state
        self._narratron_actions = actions
        self._player_actions = player_actions
        logger.debug(
            "[GameState] Prepared state successfully (nodes=%d, actions=%s)",
            len(view),
            list(actions.keys()),
        )
        return view

    def load(self, saved: JsonValue) -> None:
        if saved is None or self.program is None:
            logger.debug(
                "[GameState] Skipping load: saved_present=%s, program_present=%s",
                saved is not None,
                self.program is not None,
            )
            return
        with self._lock:
            logger.debug("[GameState] Loading saved game (current_revision=%d)", self.revision)
            previous_view, previous_view_username, previous_model_state, previous_actions, previous_player_actions = (
                self._view, self._view_username, self._model_state, self._narratron_actions, self._player_actions,
            )
            try:
                # Inspect the hash before parsing the version-specific saved payload.
                data = TypeAdapter(dict[str, JsonValue]).validate_python(saved)
                if data.get("definition_hash") != self.definition_hash:
                    logger.debug(
                        "[GameState] Definition hash mismatch (saved=%s, current=%s); initializing fresh game",
                        data.get("definition_hash"),
                        self.definition_hash,
                    )
                    self.error = "Game definition changed; a fresh game was initialized."
                    return
                restored = SavedGame.model_validate(data)
                self._active_username = ""
                self._prepare(restored.state)
                self.state, self.revision = restored.state, restored.revision
                self._story_commits = restored.story_commits
                logger.debug(
                    "[GameState] Restored saved game to revision=%d (state=%s)",
                    self.revision,
                    self.state,
                )
            except Exception:
                # A broken game save must not interrupt loading story/chat state.
                self._view = previous_view
                self._view_username = previous_view_username
                self._model_state = previous_model_state
                self._narratron_actions = previous_actions
                self._player_actions = previous_player_actions
                self.error = "Saved game could not be loaded; the current game state was retained."
                logger.exception("Saved game failed to load")

    def serialize(self) -> dict[str, JsonValue]:
        with self._lock:
            if self.program is None:
                logger.debug("[GameState] Serializing empty game state (no program)")
                return {"game_state": None}
            snapshot = self._serialized_snapshot
            # Commits can change without advancing the revision (acknowledgements),
            # and loading a save can replace state at the same revision.
            if (
                snapshot is None
                or snapshot.definition_hash != self.definition_hash
                or snapshot.revision != self.revision
                or snapshot.state != self.state
                or snapshot.story_commits != self._story_commits
            ):
                logger.debug("[GameState] Serializing game state (revision=%d)", self.revision)
                snapshot = SavedGame(
                    definition_hash=self.definition_hash,
                    state=self.state,
                    revision=self.revision,
                    story_commits=self._story_commits,
                ).model_copy(deep=True)
                self._serialized_payload = {"game_state": snapshot.model_dump(mode="json")}
                self._serialized_snapshot = snapshot
            # Preserve independent return values: callers may edit a save before
            # loading it, without changing the game or poisoning the cache.
            return deepcopy(self._serialized_payload)

    def pending_story_actions(self) -> list[tuple[GameAction, dict[str, JsonValue]]]:
        """Recover player ingress even when a post-commit callback failed."""
        with self._lock:
            return [
                (commit.action.model_copy(deep=True), json.loads(json.dumps(commit.receipt)))
                for commit in self._story_commits.values() if commit.pending
            ]

    def story_action_commits(self, prefix: str) -> list[tuple[str, GameAction, dict[str, JsonValue]]]:
        with self._lock:
            return [
                (event_id, commit.action.model_copy(deep=True), json.loads(json.dumps(commit.receipt)))
                for event_id, commit in self._story_commits.items() if event_id.startswith(prefix)
            ]

    def acknowledge_story_action(self, event_id: str) -> None:
        with self._lock:
            commit = self._story_commits[event_id]
            if commit.pending:
                commit.pending = False
                try:
                    self._persist()
                except Exception:
                    commit.pending = True
                    raise

    def commit_story_action(
        self,
        action: GameAction,
        event_id: str,
        *,
        actor: Literal["player", "narratron"] = "narratron",
    ) -> dict[str, JsonValue]:
        """Idempotently commit and return the receipt captured at the commit boundary."""
        with self._lock:
            existing = self._story_commits.get(event_id)
            if existing is not None:
                if existing.action != action:
                    raise ValueError("Game action identity reused with different content.")
                return json.loads(json.dumps(existing.receipt))
            self.act(action, actor=actor, story_event_id=event_id)
            return json.loads(json.dumps(self._story_commits[event_id].receipt))

    def bootstrap_if_needed(self) -> dict[str, JsonValue] | None:
        """Execute a package's declared bootstrap_action once before Turn 1."""
        with self._lock:
            if self.program is None:
                return None
            bootstrap_name = self.program.definition.bootstrap_action
            if bootstrap_name is None:
                return None
            event_id = f"bootstrap:{self.definition_hash}"
            if event_id in self._story_commits:
                return None
            if bootstrap_name not in self._narratron_actions:
                return None
            action = GameAction(name=bootstrap_name, arguments={}, revision=self.revision)
            logger.info(
                "[GameState] Running bootstrap_action '%s' at revision=%d (event_id=%s)",
                bootstrap_name,
                self.revision,
                event_id,
            )
            return self.commit_story_action(action, event_id, actor="narratron")

    def payload(self, username: str = "") -> dict[str, JsonValue] | None:
        with self._lock:
            if self.program is None:
                return {"error": self.error} if self.error else None
            if (
                self.program.definition.canvas_api is None
                and self.program.uses_user
                and username != self._view_username
            ):
                try:
                    self._prepare(self.state, username=username)
                except ValueError as exc:
                    payload_err: dict[str, JsonValue] = {
                        "definition_hash": self.definition_hash,
                        "revision": self.revision,
                        # A failed personalized render must not return another
                        # viewer's cached content.
                        "error": str(exc),
                    }
                    if self.program.definition.headless:
                        payload_err["headless"] = True
                        payload_err["view"] = []
                    elif self.program.definition.rendered_canvas is not None:
                        payload_err["rendered_canvas"] = None
                    else:
                        payload_err["view"] = []
                    if self.program.panel_html is not None:
                        payload_err["panel_html"] = self.program.panel_html
                        if self.program.panel_assets:
                            payload_err["panel_assets"] = dict(self.program.panel_assets)
                    return json.loads(json.dumps(payload_err))
            payload: dict[str, JsonValue] = {"definition_hash": self.definition_hash, "revision": self.revision, "error": self.error}
            view = self._view
            if self.program.panel_html is not None:
                payload["panel_html"] = self.program.panel_html
                if self.program.panel_assets:
                    payload["panel_assets"] = dict(self.program.panel_assets)
            if self.program.definition.canvas_api is not None and self._canvas_host is not None:
                try:
                    snapshot = self._canvas_host.canvas_observation()
                    if snapshot.revision != self._canvas_revision or (self.program.uses_user and username != self._view_username):
                        self._prepare(self.state, username=username)
                    view = self._view
                    payload["canvas_revision"] = self._canvas_revision
                    if self.program.definition.keyboard is not None:
                        payload["shortcuts"] = [shortcut.model_dump(mode="json") for shortcut in self._shortcuts]
                        payload["shortcut_keys"] = [binding.key for binding in self.program.definition.keyboard.bindings]
                except ValueError as exc:
                    if username != self._view_username:
                        view = []
                    payload["error"] = str(exc)
            if self.program.definition.headless:
                payload["headless"] = True
                payload["view"] = []
            elif self.program.definition.rendered_canvas is not None:
                payload["rendered_canvas"] = view[0] if view else None
            else:
                payload["view"] = view
            if self._client is not None and browser_compatible(self.state):
                payload["client"] = self._client
                payload["state"] = self.state
            return json.loads(json.dumps(payload))

    def story_snapshot(
        self, audience: Literal["responder", "player", "narratron"],
    ) -> dict[str, JsonValue] | None:
        """Give each story role its scoped game facts, instructions, and available actions."""
        with self._lock:
            if self.program is None:
                logger.debug("[GameState] Story snapshot requested for audience '%s' but no program is loaded", audience)
                return None
            logger.debug("[GameState] Generating story snapshot for audience '%s' at revision=%d", audience, self.revision)
            snapshot: dict[str, JsonValue] = {"revision": self.revision, "state": self._model_state}
            if audience == "narratron":
                snapshot["instructions"] = self.program.definition.instructions
                snapshot["actions"] = self._narratron_actions
            elif audience == "player":
                snapshot["instructions"] = self.program.definition.instructions
                snapshot["actions"] = self._player_actions
            return json.loads(json.dumps(snapshot))

    def report_error(self, message: str) -> None:
        """Publish a game-only diagnostic without changing the playable state."""
        with self._lock:
            logger.debug("[GameState] Reporting error (revision=%d): %s", self.revision, message)
            self.error = message
            self._notify_safely()

    def _notify_safely(self) -> None:
        try:
            logger.debug("[GameState] Notifying canvas listener at revision=%d", self.revision)
            self._notify("latest")
        except Exception:
            logger.exception("Game update notification failed at revision %s", self.revision)

    @contextmanager
    def _canvas_engine(self) -> Iterator[CanvasEvaluator]:
        assert self.program is not None
        if self._canvas_evaluation is None:
            self._canvas_evaluation = CanvasEvaluator(self.program, self._worker)
        if self._worker_pool is not None:
            with self._worker_pool.borrow() as worker:
                worker.ensure_started()
                self._canvas_evaluation.worker = worker
                yield self._canvas_evaluation
        else:
            yield self._canvas_evaluation

    def _act_go(
        self,
        action: GameAction,
        actor: Literal["player", "contributor", "narratron"],
        *,
        username: str = "",
    ) -> None:
        from game_engine.go_cel import Prepared, validate_prepared

        assert self.program is not None and self._worker is not None
        pending_steps = [*action.draft, GameStep(name=action.name, arguments=action.arguments)]
        for index, candidate in enumerate(pending_steps):
            transition = self.program.definition.transitions.get(candidate.name)
            if transition is None:
                raise InvalidGameInput("Unknown game action.")
            if index < len(pending_steps) - 1 and (not transition.is_player_actor or transition.triggering):
                raise InvalidGameInput("Only exploratory actions can precede a turn commitment.")
            if (actor == "narratron") != (transition.actor == "narratron"):
                raise InvalidGameInput("This actor cannot take that game action.")
            if len(candidate.model_dump_json().encode("utf-8")) > 4096:
                raise InvalidGameInput("Game action exceeds its size budget.")
            try:
                self.program.action_validators[candidate.name].validate(candidate.arguments)
            except SchemaValidationError as exc:
                raise InvalidGameInput(f"Invalid input: {exc.message[:200]}") from exc

        try:
            try:
                message: dict[str, JsonValue] = {
                    "op": "act",
                    "state": self.state,
                    "actor": actor,
                    "username": username,
                    "steps": [candidate.model_dump(mode="json") for candidate in pending_steps],
                }
                if self._package_key:
                    message["package"] = self._package_key
                result = self._go_request(message)
            except ValueError as exc:
                if str(exc) == "Only the active orator can take this game action.":
                    raise UnauthorizedGameAction(str(exc)) from exc
                if str(exc) == "This action is not permitted in the current game state.":
                    raise InvalidGameInput(str(exc)) from exc
                raise
            logger.debug("[GameState] Preparing state (revision=%d): %s", self.revision, self.state)
            proposal = Prepared.model_validate(result)
            view = validate_prepared(self.program, proposal)
            if len(proposal.candidates) != len(pending_steps):
                raise ValueError("Worker returned an incorrect number of candidates")
            if proposal.candidates[-1] != proposal.state:
                raise ValueError("Worker prepared a different final state")
        except (UnauthorizedGameAction, GameWorkBudgetExceeded):
            raise
        except Exception:
            final_transition = self.program.definition.transitions.get(action.name)
            if (
                action.draft
                or final_transition is None
                or final_transition.on_error is None
                or (actor == "contributor" and not final_transition.allows_contributor)
            ):
                raise
            recovery = final_transition.on_error
            recover_msg: dict[str, JsonValue] = {
                "op": "recover",
                "state": self.state,
                "guard": recovery.guard,
                "source": recovery.result,
                "username": username,
            }
            if self._package_key:
                recover_msg["package"] = self._package_key
            recovered_result = self._go_request(recover_msg)
            proposal = Prepared.model_validate(recovered_result)
            view = validate_prepared(self.program, proposal)
            logger.warning("Game action %s failed; applied its declared recovery", action.name, exc_info=True)

        self.state = proposal.state
        self._view = view
        self._view_username = username
        self._model_state = proposal.model_state
        self._narratron_actions = proposal.actions
        self._player_actions = proposal.player_actions
        logger.debug(
            "[GameState] Prepared state successfully (nodes=%d, actions=%s)",
            len(view),
            list(proposal.actions.keys()),
        )

    def act(
        self, action: GameAction, actor: Literal["player", "contributor", "narratron"] = "player",
        *, story_event_id: str = "", username: str = "", expected_definition_hash: str | None = None,
        expected_page_id: str | None = None,
    ) -> dict[str, JsonValue] | None:
        with self._lock:
            if self.program is None:
                logger.debug("[GameState] Act rejected: no playable game")
                raise ValueError("This theater has no playable game.")
            if any(
                expected is not None and expected != self.definition_hash
                for expected in (expected_definition_hash, action.definition_hash)
            ):
                raise StaleGameAction("The game was replaced. Review the current game and try again.")
            canvas_enabled = self.program.definition.canvas_api is not None
            if canvas_enabled and self._canvas_host is None:
                raise ValueError("Canvas-enabled actions require the shared canvas commit host.")
            if canvas_enabled and action.draft:
                raise ValueError("Canvas-enabled games do not accept private drafts.")
            if action.revision != self.revision:
                logger.debug(
                    "[GameState] Act rejected: stale revision (action_revision=%d, current_revision=%d)",
                    action.revision,
                    self.revision,
                )
                raise StaleGameAction(
                    f"The game changed (action revision {action.revision} != current revision {self.revision}). Review its current state and try again."
                )
            observed = None
            input_snapshot = None
            if expected_page_id is not None and (
                self._canvas_host is None or not self._canvas_host.is_active_game_page(expected_page_id, self.definition_hash)
            ):
                raise StaleGameAction("The shared game page changed.")
            if canvas_enabled:
                assert self._canvas_host is not None
                observed = self._canvas_host.canvas_observation()
                if action.canvas_revision is not None and action.canvas_revision != observed.revision:
                    raise StaleGameAction("The canvas changed. Review the current page and try again.")
            if action.binding_id is not None:
                if observed is None or actor == "narratron":
                    raise ValueError("This game does not accept keyboard actions.")
                if action.definition_hash is None or action.canvas_revision is None:
                    raise InvalidGameInput("Keyboard actions require the displayed game and canvas revisions.")
                if observed.revision != self._canvas_revision or (self.program.uses_user and username != self._view_username):
                    self._prepare(self.state, username=username)
                shortcut = next((item for item in self._shortcuts if item.id == action.binding_id), None)
                if shortcut is None or shortcut.action.name != action.name or shortcut.action.arguments != action.arguments:
                    raise InvalidGameInput("This keyboard shortcut is unavailable.")
                if actor == "contributor" and shortcut.action.permission != "contributor":
                    raise UnauthorizedGameAction("Only the active orator can take this game action.")
                input_snapshot = observed.model_copy(update={"event": CanvasEvent(
                    id=uuid4().hex, kind="key_pressed", actor=actor,
                    page_id=observed.page.id if observed.page is not None else None,
                    canvas_revision=observed.revision, object_ids=[], point=None, region_ids=[],
                    key=shortcut.key, binding_id=shortcut.id,
                )})
            effective_username = "" if actor == "narratron" else (username if username else action.username)
            if action.username != effective_username:
                action.username = effective_username
            if len(action.model_dump_json().encode("utf-8")) > 32768:
                logger.debug("[GameState] Act rejected: action exceeds size budget")
                raise ValueError("Game action exceeds its size budget.")
            transition = self.program.definition.transitions.get(action.name)
            if transition is None:
                logger.debug("[GameState] Act rejected: unknown action '%s'", action.name)
                raise ValueError("Unknown game action.")
            if action.draft and (actor == "narratron" or not self.program.definition.local_preview or not transition.triggering):
                raise ValueError("Draft actions require a player turn commitment.")
            if actor == "narratron":
                if transition.actor != "narratron":
                    logger.debug(
                        "[GameState] Act rejected: actor mismatch for '%s' (action actor='%s', required actor='%s')",
                        action.name,
                        actor,
                        transition.actor,
                    )
                    raise ValueError("This actor cannot take that game action.")
            else:
                if not transition.is_player_actor:
                    logger.debug(
                        "[GameState] Act rejected: actor mismatch for '%s' (action actor='%s', required actor='%s')",
                        action.name,
                        actor,
                        transition.actor,
                    )
                    raise ValueError("This actor cannot take that game action.")
            logger.debug(
                "[GameState] Executing action '%s' by actor '%s' at revision=%d (arguments=%s)",
                action.name,
                actor,
                self.revision,
                action.arguments,
            )
            previous, previous_view, previous_view_username, previous_active_username, previous_model_state, previous_actions, previous_player_actions, revision = (
                self.state, self._view, self._view_username, self._active_username, self._model_state, self._narratron_actions, self._player_actions, self.revision
            )
            is_story_commit = bool(story_event_id)
            event_id = story_event_id or f"player:{self.definition_hash}:{action.revision}"

            previous_canvas_revision = self._canvas_revision
            previous_shortcuts = self._shortcuts
            self._active_username = effective_username
            try:
                with ExitStack() as transaction:
                    if canvas_enabled:
                        assert self._canvas_host is not None and observed is not None
                        with self._canvas_engine() as evaluator:
                            try:
                                proposal = evaluator.attempt(
                                    self.state, input_snapshot or observed, GameStep(name=action.name, arguments=action.arguments),
                                    actor, username=effective_username,
                                )
                            except SchemaValidationError as exc:
                                raise InvalidGameInput(f"Invalid input: {exc.message[:200]}") from exc
                            except ValueError as exc:
                                if str(exc) == "Only the active orator can take this game action.":
                                    raise UnauthorizedGameAction(str(exc)) from exc
                                if str(exc) in (
                                    "This actor cannot take that game action.",
                                    "Game action exceeds its size budget.",
                                    "Canvas evidence actor does not match the acting principal's role.",
                                    "This action is not permitted in the current game state.",
                                ):
                                    raise InvalidGameInput(str(exc)) from exc
                                raise
                            try:
                                staged = transaction.enter_context(self._canvas_host.stage_canvas_effects(proposal.canvas_effects, observed))
                            except ValueError as exc:
                                raise InvalidGameInput(str(exc)) from exc
                            prepared = evaluator.prepare(proposal.state, staged, username=effective_username)
                        self.state = prepared.state
                        self._view, self._model_state, self._narratron_actions, self._player_actions = (
                            prepared.view, prepared.model_state, prepared.actions, prepared.player_actions,
                        )
                        self._view_username = effective_username
                        self._canvas_revision = staged.revision
                        self._shortcuts = prepared.shortcuts
                    elif self._worker is not None:
                        self._act_go(action, actor, username=effective_username)
                    else:
                        for step in action.draft:
                            self._apply_step(step, actor, exploratory=True)
                        self._apply_step(GameStep(name=action.name, arguments=action.arguments), actor)
                    self.revision += 1
                    snapshot_audience: Literal["player", "narratron"] = (
                        "player" if is_story_commit and actor != "narratron" else "narratron"
                    )
                    snapshot = self.story_snapshot(snapshot_audience)
                    assert snapshot is not None
                    snapshot["story_event_id"] = event_id
                    self._story_commits[event_id] = StoryGameCommit(
                        action=action, receipt=snapshot,
                        pending=(not is_story_commit) and actor in ("player", "contributor") and transition.triggering,
                    )
                    self._persist()
                logger.debug(
                    "[GameState] Action '%s' applied: revision advanced to %d, new state=%s",
                    action.name,
                    self.revision,
                    self.state,
                )
            except Exception as exc:
                self._canvas_revision = previous_canvas_revision
                self._shortcuts = previous_shortcuts
                self._story_commits.pop(event_id, None)
                self.state, self._view, self._view_username, self._active_username, self._model_state, self._narratron_actions, self._player_actions, self.revision = (
                    previous, previous_view, previous_view_username, previous_active_username, previous_model_state, previous_actions, previous_player_actions, revision
                )
                logger.exception("Game action failed: %s", action.name)
                if type(exc) is GameWorkBudgetExceeded:
                    message = "Game evaluation is too expensive; the previous position was retained. Try another action."
                elif type(exc) in (InvalidGameInput, UnauthorizedGameAction):
                    message = str(exc)
                else:
                    logger.debug("[GameState] Unexpected game action failure: %s", exc, exc_info=True)
                    message = "Game action could not be completed; the action was undone. Try another action."
                self.report_error(message)
                if type(exc) is GameWorkBudgetExceeded:
                    raise GameWorkBudgetExceeded(f"{exc} {message}") from exc
                if type(exc) is UnauthorizedGameAction:
                    raise
                raise ValueError(message) from exc
            self.error = ""
            self._notify_safely()
            callback = (
                self.on_player_action
                if (not is_story_commit) and actor in ("player", "contributor") and transition.triggering
                else None
            )
            result = self.payload(username=effective_username)
        # Story intake may acquire journal/note locks. Never invoke it while
        # holding the game lock: story stages can also read or mutate the game.
        if callback is not None:
            try:
                callback(action, snapshot)
            except Exception:
                logger.exception("Player game action callback failed at revision %s", snapshot["revision"])
        return result

    def _apply_step(
        self, step: GameStep, actor: Literal["player", "contributor", "narratron"],
        *, exploratory: bool = False,
    ) -> None:
        """Give each replayed action its own work budget and bounded recovery."""
        def evaluate_step(budget: Budget) -> None:
            self._evaluate_step(step, actor, budget, exploratory=exploratory)

        try:
            evaluate_with_recovery(evaluate_step)
        except UnauthorizedGameAction:
            raise
        except Exception:
            assert self.program is not None
            transition = self.program.definition.transitions.get(step.name)
            if exploratory or transition is None or transition.on_error is None:
                raise
            # A broken permission view must never authorize a contributor fallback.
            if actor == "contributor" and not transition.allows_contributor:
                raise

            def recover(budget: Budget) -> bool:
                assert self.program is not None
                execution = self.program.execution(username=self._active_username)
                execution.budget = budget
                # Recovery must not repeat failing derived values or use unvalidated input.
                context: dict[str, JsonValue] = {
                    "state": self.state,
                    "initial": self.program.definition.initial,
                    "constants": self.program.definition.constants,
                    "user": {"username": self._active_username},
                }
                recovery = transition.on_error
                assert recovery is not None
                if not TypeAdapter(bool).validate_python(execution.evaluate(recovery.guard, context), strict=True):
                    return False
                candidate = TypeAdapter(dict[str, JsonValue]).validate_python(
                    execution.evaluate(recovery.result, context), strict=True,
                )
                self._prepare(candidate, budget)
                self.state = candidate
                return True

            if not evaluate_with_recovery(recover):
                raise
            logger.warning("Game action %s failed; applied its declared recovery", step.name, exc_info=True)

    def _evaluate_step(
        self, step: GameStep, actor: Literal["player", "contributor", "narratron"], budget: Budget,
        *, exploratory: bool = False,
    ) -> None:
        """Publish a step's candidate only after all of its evaluation succeeds."""
        assert self.program is not None
        transition = self.program.definition.transitions.get(step.name)
        if transition is None:
            raise InvalidGameInput("Unknown game action.")
        if exploratory and (not transition.is_player_actor or transition.triggering):
            raise InvalidGameInput("Only exploratory actions can precede a turn commitment.")
        if (actor == "narratron") != (transition.actor == "narratron"):
            raise InvalidGameInput("This actor cannot take that game action.")
        if actor == "contributor" and not transition.allows_contributor:
            if self.program.presentation is None:
                raise UnauthorizedGameAction("Only the active orator can take this game action.")
            view_execution = self.program.execution(username=self._active_username)
            view_execution.budget = budget
            budget.nodes = 0
            view = [node.model_dump(mode="json") for node in view_execution.render(
                self.program.presentation, view_execution.context(self.state),
            )]
            if not _view_nodes_allow_contributor(
                view, GameAction(name=step.name, arguments=step.arguments, revision=self.revision),
            ):
                raise UnauthorizedGameAction("Only the active orator can take this game action.")
        if len(step.model_dump_json().encode("utf-8")) > 4096:
            raise InvalidGameInput("Game action exceeds its size budget.")
        try:
            self.program.action_validators[step.name].validate(step.arguments)
        except SchemaValidationError as exc:
            raise InvalidGameInput(f"Invalid input: {exc.message[:200]}") from exc
        execution = self.program.execution(username=self._active_username)
        execution.budget = budget
        context = execution.context(self.state)
        context["action"] = step.arguments
        if not TypeAdapter(bool).validate_python(execution.evaluate(transition.guard, context), strict=True):
            raise InvalidGameInput("This action is not permitted in the current game state.")
        execution.bindings(transition.bindings, context)
        candidate = TypeAdapter(dict[str, JsonValue]).validate_python(execution.evaluate(transition.result, context), strict=True)
        if exploratory:
            execution.validate(candidate, execution.context(candidate))
        else:
            self._prepare(candidate, budget)
        self.state = candidate
