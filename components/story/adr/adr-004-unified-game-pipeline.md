# ADR-004: Unified Player/Narratron Game Pipeline in StoryGameModule

- Status: Accepted
- Date: 2027-01-01
- Scope: Adventure Mode game orchestration in `components/story` and `game_engine`
- Supersedes in part: [ADR-002](adr-002-story-game-module.md) (dual ingress paths and monolithic `StoryGameModule`)

## Context

[ADR-002](adr-002-story-game-module.md) extracted `StoryGameModule` from `StoryRecorderModule` and defined two separate execution paths depending on how a turn entered `StoryEngine`:

1. **Game state update ingress (UI moves, e.g. Checkers)**:
   `Game UI -> StoryGameModule.control_game -> (optional) StoryResponseModule -> StoryRecorderModule -> StoryPlanningModule`
2. **Voice / text input ingress (spoken/typed actions, e.g. headless dungeon maps)**:
   `Voice/text -> StoryResponseModule -> StoryGameModule.apply_story_response -> StoryRecorderModule -> StoryPlanningModule`

In practice, this dual-path split creates a fundamental mismatch for headless or voice-driven stateful games (such as *The Umbral Dungeon*'s 4×3×3 vertical map):

- **Responder flies blind on voice/text turns**: By design ([ADR-001](adr-001-recorder-planner-responder.md)), `StoryResponseModule` never receives raw `# Current Game State`. On UI ingress, `StoryGameModule` bridges this by running first and passing a grounded `narration_request.brief` to the Responder. On voice/text ingress, `StoryResponseModule` runs *before* `StoryGameModule` and has no game brief, so it can narrate impossible transitions (e.g., inventing downward stairs past the bottom level of a 3-level dungeon) that `StoryGameModule` subsequently rejects.
- **Turn 1 initialization race**: On voice/text ingress, Turn 1's Responder runs before `StoryGameModule` has a chance to initialize randomized game state or commit the player's opening move.
- **Fragile workarounds**: Keeping Responder synchronized on voice/text turns forces adventures to mirror game state into Recorder-owned sticky notes, duplicating authoritative game state and lagging one turn behind.
- **Why not simply move all game logic before Responder?**: Some Narratron game actions depend on outcomes decided *during* Responder narration or dice rolls (e.g., persuading an NPC to concede a Checkers match, or barricading a passage in prose). Running a single game pass solely before Responder cannot react to narrative-resolved fallout.

## Decision

Collapse the dual ingress paths of [ADR-002](adr-002-story-game-module.md) into **one unified pipeline** for all Adventure Mode turns, and split `StoryGameModule` into **two actor-isolated submodules**:

1. **`PlayerGameModule`** (pre-response, `actor="player"`): Resolves player-initiated game actions—whether submitted directly via a UI control or interpreted from player speech/text—before `StoryResponseModule` narrates.
2. **`NarratronGameModule`** (post-response, `actor="narratron"`): Resolves Narratron-owned opponent moves and world/narrative state reactions after player actions and narration settle.

### Unified execution pipeline

```mermaid
flowchart LR
    IN["Player Input (UI action or Voice/Text)"] --> PGM["PlayerGameModule (actor=player)"]
    PGM -->|"UI routine move (skip narration)"| NGM["NarratronGameModule (actor=narratron)"]
    PGM -->|"Voice/text or dramatic UI brief"| SM["StoryResponseModule"]
    SM --> NGM
    NGM -->|"Narratron move warrants narration (UI-skipped turn)"| SM2["StoryResponseModule"]
    NGM -->|"Done"| REC["StoryRecorderModule"]
    SM2 --> REC
    REC --> PLN["StoryPlanningModule (background)"]
```

Every turn follows the same logical sequence:

1. **Player-side game resolution (`PlayerGameModule`)**:
   - **UI ingress**: The player's `GameAction` is already validated and committed through `GameState.act(action, actor="player")`. `PlayerGameModule` inspects the committed receipt and decides whether the player's move alone warrants immediate narration (`narration_request`) or can proceed silently to `NarratronGameModule`.
   - **Voice/text ingress**: A fast `DecisionProvider` gate (`should_take_player_game_action`) checks whether the player's communicated action attempts a player-side game transition (skipping the game model on pure dialogue or observation turns). When triggered, a single-pass structured model translates the player's intent into validated `player`-actor `GameAction`s and commits them via `GameState.act(action, actor="player")`.
   - **Grounded brief for Responder**: On any turn proceeding to `StoryResponseModule`, `PlayerGameModule` emits a concise `narrative_brief` containing established outcomes only (no raw state dumps, revisions, or schemas)—including both committed transitions (e.g., new chamber, features, open exits, discovered items) and rejected/blocked attempts (e.g., locked hatch requiring a specific key, or Level 2 bedrock with no downward exit). This brief is passed to `StoryResponseModule` as authoritative context before narration begins.

2. **Immediate narrative resolution (`StoryResponseModule`)**:
   - Receives the player's communicated action (if any) plus `PlayerGameModule`'s grounded `narrative_brief`.
   - Resolves narration, NPC dialogue, authored dice rolls, and scene fallout consistent with the already-committed player game outcome—never inventing illegal transitions or bypassing game guards.
   - Skipped only on routine UI-only moves where `PlayerGameModule` sets `narration_request = None`.

3. **Narratron-side game resolution (`NarratronGameModule`)**:
   - Runs after `StoryResponseModule` (or immediately after `PlayerGameModule` when a routine UI move skipped Responder).
   - Evaluates the current game state, committed player receipts, and completed story response (if any) using a `DecisionProvider` gate (`should_take_narratron_game_action`).
   - When triggered, executes a single-pass structured model call to submit validated `narratron`-actor `GameAction`s via `GameState.act(action, actor="narratron")`—covering opponent counter-moves (e.g., Ivory's Checkers move), narrative-contingent concessions (`narratron_concede`), and dynamic world mutations (`set_exit`, `update_room`).
   - If the turn entered via UI and skipped Responder earlier, `NarratronGameModule` may return a `narration_request` when Narratron's own counter-move is consequential (e.g., a multi-jump capture or match victory), triggering `StoryResponseModule` once before recording. On turns that already ran `StoryResponseModule`, `narration_request` must be `None`.

4. **Factual recording and background planning (`StoryRecorderModule` & `StoryPlanningModule`)**:
   - `StoryRecorderModule` reconciles the full turn—player game receipts, story response (if any), and Narratron game receipts—into recorder-owned sticky notes and canonical references, then publishes history.
   - `StoryPlanningModule` runs asynchronously in the background with read-only access to `# Current Game State`.

### Enforced submodule separation

Splitting `StoryGameModule` into `PlayerGameModule` and `NarratronGameModule` enforces authority boundaries in both prompt scope and runtime validation:

| Role / Submodule | Stage | GameState Actor | Snapshot Audience | Authorized Game Actions | Can Request Narration? |
| --- | --- | --- | --- | --- | --- |
| **`PlayerGameModule`** | Pre-response | `"player"` | `story_snapshot("player")` (player-actor actions only) | Player-initiated moves (UI pass-through or voice/text interpretation) | Yes (`narration_request` on UI moves; grounded brief on voice/text) |
| **`StoryResponseModule`** | Foreground response | None | None (receives prose brief only) | None | N/A |
| **`NarratronGameModule`** | Post-response | `"narratron"` | `story_snapshot("narratron")` (narratron-actor actions only) | Opponent counter-moves, narrative-driven world updates | Only if UI move skipped Responder earlier; `None` after spoken response |
| **`StoryRecorderModule`** | Recording | None | Committed receipts (read-only) | None | No |
| **`StoryPlanningModule`** | Background | None | `story_snapshot("narratron")` (read-only) | None | No |

- **Runtime actor enforcement**: `GameState.act(action, actor=...)` already rejects mismatched actors (`actor="player"` cannot execute `narratron` transitions; `actor="narratron"` cannot execute `player` transitions). Binding `PlayerGameModule` strictly to `actor="player"` and `NarratronGameModule` strictly to `actor="narratron"` guarantees neither submodule can cross its boundary even if a model hallucinates an action name.
- **Snapshot scoping**: Extend `GameState.story_snapshot` with a `"player"` audience alongside `"narratron"` and `"responder"` so `PlayerGameModule` only sees schemas for `player`-actor transitions and `NarratronGameModule` only sees schemas for `narratron`-actor transitions.
- **Shared lore (`lore/GAME.md`)**: Both submodules share pinned `lore/GAME.md` (which may organize guidance into player-action interpretation and Narratron-response sections) and pre-select shared lore via `DecisionProvider`.

### Game package authoring and session bootstrap

- **Explicit actor tagging in `gamesdk`**: Headless and voice-driven games declare player-initiated transitions (e.g., `move`, `claim_journal`, `pick_up`) with `Actor("player")` and world/opponent transitions (e.g., `set_exit`, `update_room`, `narratron_move`, `narratron_concede`) with `Actor("narratron")`.
- **Pre-Turn-1 initialization**: Games requiring randomized runtime setup (such as `init_dungeon`) should execute their initialization transition during session bootstrap (before Turn 1 enters `PlayerGameModule`) rather than relying on Turn 1's post-response pass to chain initialization and movement.

### Durability and recovery

- Split `StoryTurn.game_completed` into `player_game_completed` and `narratron_game_completed` so crash/retry recovery in `StoryEngine` resumes at the exact unfinished boundary without duplicating committed player or Narratron receipts.
- Namespace durable game-control decisions in `StoryRecordingJournal` by stage (`"player_game"` vs. `"narratron_game"`) so both submodules can persist decisions for the same `event_id` without collision.

## Consequences

### Positive
- **Single mental model and code path**: Eliminates the dual-path divergence in `StoryEngine._run_batch` and the recording task.
- **Authoritative state before narration**: Voice/text games receive the same grounded pre-response guarantees as UI games, preventing impossible narration (such as bottomless descent past grid bounds) and removing the need for Recorder sticky-note map bridges.
- **Hard actor isolation**: Separating `PlayerGameModule` and `NarratronGameModule` enforces player vs. Narratron permissions at both the prompt-schema and `GameState.act` levels.
- **Preserves narrative-driven game effects**: Keeping `NarratronGameModule` post-response ensures dice rolls, persuasion, and prose consequences can still mutate game state cleanly.

### Trade-offs & Migration
- **Foreground latency (Time to Story Response) on voice/text turns**: Running `PlayerGameModule` before `StoryResponseModule` trades foreground latency for authoritative game state and hard guard enforcement before narration begins. Measured via `testlab.labs.adventure_runner` on *The Umbral Dungeon* (`gemini-3.5-flash-lite` + `gemini-decision-2`):
  - **No active game (`game_state is None` or `program is None`)**: Both `PlayerGameModule` and `NarratronGameModule` short-circuit immediately with zero `DecisionProvider` calls, zero game-model calls, and zero prompt overhead. Foreground story-engine latency is strictly `responder_lore_decision` + `responder` (~2.6–2.8s; ~4.0s end-to-end **Time to Story Response** including Live Agent routing).
  - **Active game — non-action turns** (pure dialogue/observation where `should_take_player_game_action` returns `False`): Incurs only the fast `DecisionProvider` gate (~0.3–0.4s) on the foreground path; `PlayerGameModule` is skipped.
  - **Active game — player-action turns** (spoken moves, inventory actions, or blocked attempts): Incurs `player_game_decision` (~0.3–0.4s) + `game_lore_decision` (~0.2s) + one single-pass `PlayerGameModule` call (~2.0–3.5s) before `StoryResponseModule` runs—roughly doubling foreground **Time to Story Response** (~6.1–8.3s vs. ~4.0s without a game) in exchange for grounded room briefs and zero illegal transitions.
  - **Post-response stages stay off the critical path**: `NarratronGameModule`, `StoryRecorderModule`, and `StoryPlanningModule` execute after `StoryResponseModule` completes, so they do not increase user-perceived **Time to Story Response** (only full synchronous drain in test harnesses).
- **Two-stage journal state**: `StoryTurn` and `StoryRecordingJournal` track two game checkpoints per turn instead of one.
- **Headless game migration**: Existing headless games that declared player-initiated moves as `Actor("narratron")` (such as *The Umbral Dungeon*) will re-tag player-driven actions as `Actor("player")` and can remove their Recorder sticky-note map-sync bridge once this ADR is implemented.

## Verification

- **Actor isolation tests**: Verify `PlayerGameModule` receives only `player`-actor schemas and fails loudly if asked to commit a `narratron`-actor action, and vice versa for `NarratronGameModule`.
- **Unified pipeline integration tests**:
  1. *Routine UI move* (Checkers): UI `player` commit -> `PlayerGameModule` skips Responder -> `NarratronGameModule` plays Ivory counter-move -> Recorder commits both receipts.
  2. *Dramatic UI or Narratron move* (Checkers): Brief triggers Responder once, with no duplicate narration or re-entry.
  3. *Voice/text move & blocked move* (Umbral Dungeon): Spoken descent resolves in `PlayerGameModule` before Responder; illegal descent (Level 2 bedrock or locked hatch) produces a grounded blocked brief and zero invalid `GameState` mutations; narrative-triggered `set_exit`/`update_room` executes afterward in `NarratronGameModule`.
- **Crash/recovery tests**: Interrupt and replay turns after `player_game_completed` and after Responder completion to verify idempotent receipt reuse and no duplicate actions.

## Implementation notes

- **`game_engine`**: Added `"player"` audience to `GameState.story_snapshot`, `player_actions` across Python (`game_runtime.py`, `canvas_evaluation.py`) and Go (`cel_go_worker/main.go`, `go_cel.py`), actor-scoped `GameState.commit_story_action(..., actor=...)` (suppressing duplicate UI callbacks/pending queue on story commits), and `bootstrap_action` validation/execution (`GameDefinition.bootstrap_action`, `gamesdk.GameBuilder.BootstrapAction`, `GameState.bootstrap_if_needed()`).
- **`components/story`**: Split `story_game_module.py` into actor-isolated `PlayerGameModule` and `NarratronGameModule` with `GameActorBoundaryError`; split `StoryTurn.game_completed` into `player_game_completed` and `narratron_game_completed` with legacy migration; namespaced `StoryRecordingJournal.game_control_decisions` by `stage` (`"player_game"` / `"narratron_game"`) with SQLite table migration and atomic commit of pre-response player receipts; injected `# Authoritative Game Outcome Brief` into `StoryResponseModule`; updated `StoryRecorderModule` to reconcile both player and Narratron receipts; unified `StoryEngine` execution and session bootstrap.
- **Adventure migration**: Migrated `adventures/umbral-dungeon` (`bootstrap_action: "init_dungeon"`, `Actor("player")` on `move`/`update_inventory`/`mark_escaped`, removed the `Dungeon Map State` Recorder sticky bridge, and split `lore/GAME.md`) and updated `adventures/example_adventure/lore/GAME.md`.
