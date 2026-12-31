from io import BytesIO
from pathlib import Path
from typing import Literal
from zipfile import ZipFile
from unittest.mock import Mock

import pytest
import yaml

from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import TheaterManager, extract_asset_package
from services.adventure_service import AdventureService
from services.theater_builder import safe_asset_path, upload_path, validate_text
from game_engine.game_state import GameAction, GameState
from game_engine.game_source import GAME_FILENAMES
from testing.game_fixtures import counter_definition, exchange_definition, make_example_canvas, make_game


def test_game_survives_adventure_mount_and_canvas_reload(tmp_path: Path) -> None:
    references, playlists, lore, config = AdventureService(Path("adventures")).load_adventure_assets("example-adventure")
    manager = TheaterManager(tmp_path)
    manager.create_theater("Checkers", "checkers", reference_files=references, playlists_data=playlists, lore_files=lore, theater_config=config)
    state = CanvasStateManager(manager.theater("checkers"))
    state.game.act(GameAction(name="move", arguments={"source": 40, "target": 33}, revision=0))
    restored = CanvasStateManager(manager.theater("checkers"))
    assert restored.game.state["board"][33] == 1
    assert restored.game.revision == 1


@pytest.mark.parametrize("filename", GAME_FILENAMES)
def test_zip_game_declaration_is_mounted_and_editable(tmp_path: Path, filename: str) -> None:
    definition = counter_definition()
    content = (
        definition.model_dump_json() if filename == "game.json"
        else yaml.safe_dump(definition.model_dump(mode="json"))
    ).encode("utf-8")
    relative = f"game/{filename}"
    svg_content = b'<svg viewBox="0 0 32 32"><circle cx="16" cy="16" r="12" fill="#facc15"/></svg>'
    archive = BytesIO()
    with ZipFile(archive, "w") as package:
        package.writestr(f"checkers/{relative}", content)
        package.writestr("checkers/game/panel.html", b'<p data-panel-text="text"></p><button data-panel-action="increment">Add</button>')
        package.writestr("checkers/game/token.svg", svg_content)
    references, playlists, lore, _ = extract_asset_package(archive.getvalue())
    manager = TheaterManager(tmp_path)
    manager.create_theater("Checkers", "checkers", reference_files=references)
    assert (tmp_path / "checkers" / relative).read_bytes() == content
    assert (tmp_path / "checkers/game/token.svg").read_bytes() == svg_content
    assert safe_asset_path(tmp_path, relative) == tmp_path / relative
    assert safe_asset_path(tmp_path, "game/token.svg") == tmp_path / "game/token.svg"
    assert upload_path(f"checkers/{relative}", folder=True) == relative
    assert upload_path(filename, folder=False) == relative
    assert upload_path("checkers/game/token.svg", folder=True) == "game/token.svg"
    assert upload_path("token.svg", folder=False) == "game/token.svg"
    validate_text(relative, content.decode("utf-8"))
    validate_text("game/token.svg", svg_content.decode("utf-8"))
    game = GameState(tmp_path / "checkers", Mock(), Mock())
    game.act(GameAction(name="add", arguments={"amount": 3}, revision=0))
    assert game.state == {"count": 3}


def test_multiple_game_declarations_are_rejected_before_mount(tmp_path: Path) -> None:
    content = counter_definition().model_dump_json().encode("utf-8")
    manager = TheaterManager(tmp_path)
    with pytest.raises(ValueError, match="one game declaration"):
        manager.create_theater("Counter", "counter", reference_files=[
            ("game/game.json", content), ("game/game.yaml", content),
        ])
    assert not (tmp_path / "counter").exists()


@pytest.mark.parametrize("first_finalizer", ["player", "narratron"])
@pytest.mark.parametrize("first_offer", ["player", "narratron"])
def test_exchange_requires_both_finalizers(tmp_path: Path, first_finalizer: str, first_offer: str) -> None:
    game = make_game(tmp_path, exchange_definition())
    assert game.error == ""

    def act(name: str, actor: Literal["player", "narratron"], arguments: dict[str, str] | None = None) -> None:
        game.act(GameAction(name=name, arguments=arguments or {}, revision=game.revision), actor=actor)

    offers = [
        ("player_place", "player", {"item": "red"}),
        ("player_place", "player", {"item": "blue"}),
        ("narratron_place", "narratron", {"item": "green"}),
    ]
    if first_offer == "narratron":
        offers = [offers[2], *offers[:2]]
    for name, actor, arguments in offers:
        act(name, actor, arguments)
    first = f"{first_finalizer}_finalize"
    second = "narratron_finalize" if first_finalizer == "player" else "player_finalize"
    act(first, "player" if first_finalizer == "player" else "narratron")
    assert game.state["trades"] == 0
    assert "red" in game.state["player_inventory"]
    act(second, "narratron" if first_finalizer == "player" else "player")
    assert game.state["trades"] == 1
    assert "green" in game.state["player_inventory"]
    assert "red" in game.state["narratron_inventory"]
    assert "blue" in game.state["narratron_inventory"]
    assert game.state["player_offer"] == game.state["narratron_offer"] == []


def test_exchange_checks_inventory_and_actor_permissions(tmp_path: Path) -> None:
    game = make_game(tmp_path, exchange_definition())
    before = game.serialize()
    with pytest.raises(ValueError, match="actor"):
        game.act(GameAction(name="narratron_place", arguments={"item": "green"}, revision=0))
    with pytest.raises(ValueError, match="actor"):
        game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0), actor="narratron")
    with pytest.raises(ValueError, match="not permitted"):
        game.act(GameAction(name="player_place", arguments={"item": "green"}, revision=0))
    assert game.serialize() == before
    assert set(game.story_snapshot("narratron")["actions"]) == {"narratron_place"}
    game.act(GameAction(name="narratron_place", arguments={"item": "green"}, revision=0), actor="narratron")
    assert set(game.story_snapshot("narratron")["actions"]) == {"narratron_finalize"}
    assert "actions" not in game.story_snapshot("responder")
    assert "instructions" not in game.story_snapshot("responder")


def set_position(game: GameState, pieces: dict[int, int], quiet: int = 0) -> None:
    assert game.program is not None
    state = {**game.program.definition.initial, "board": [pieces.get(i, 0) for i in range(64)], "quiet": quiet}
    game.load({"definition_hash": game.definition_hash, "state": state, "revision": 0})


def move(game: GameState, source: int, target: int) -> None:
    game.act(GameAction(name="move", arguments={"source": source, "target": target}, revision=game.revision))


def test_package_cel_enforces_captures_and_continuation(tmp_path: Path) -> None:
    game = make_example_canvas(tmp_path).game
    assert game.error == ""
    set_position(game, {42: 1, 46: 1, 35: -1, 21: -1, 1: -1})
    with pytest.raises(ValueError):
        move(game, 46, 37)
    move(game, 42, 28)
    assert game.state["turn"] == 1
    assert game.state["forced"] == 28
    assert game.state["board"][35] == 0
    with pytest.raises(ValueError):
        move(game, 46, 37)
    move(game, 28, 14)
    assert game.state["board"][21] == 0
    assert game.state["forced"] == -1
    assert game.state["turn"] == -1


def test_package_cel_crowns_and_ends_turn_then_kings_move_backwards(tmp_path: Path) -> None:
    game = make_example_canvas(tmp_path).game
    set_position(game, {17: 1, 10: -1, 12: -1})
    move(game, 17, 3)
    assert game.state["board"][3] == 2
    assert game.state["turn"] == -1
    assert game.state["forced"] == -1
    set_position(game, {26: 2, 1: -1})
    move(game, 26, 35)
    assert game.state["board"][35] == 2


def test_package_cel_declares_wins_draws_and_reset(tmp_path: Path) -> None:
    game = make_example_canvas(tmp_path).game
    set_position(game, {42: 1, 35: -1})
    move(game, 42, 28)
    assert game.state["winner"] == 1
    with pytest.raises(ValueError):
        move(game, 28, 19)
    game.act(GameAction(name="reset", revision=game.revision))
    assert game.state["board"].count(1) == 12
    assert game.revision == 2
    set_position(game, {17: 1, 62: -1})
    move(game, 17, 8)
    assert game.state["winner"] == 1
    set_position(game, {42: 2, 1: -2}, quiet=79)
    move(game, 42, 33)
    assert game.state["draw"] is True


def test_headless_game_zip_import_requires_no_panel_html(tmp_path: Path) -> None:
    content = (
        '{"version":2,"headless":true,"initial":{"step":0},'
        '"state_schema":{"type":"object","required":["step"],"additionalProperties":false,'
        '"properties":{"step":{"type":"integer"}}},'
        '"transitions":{"advance":{"actor":"narratron",'
        '"parameters":{"type":"object","additionalProperties":false},'
        '"result":"{\\"step\\": state.step + 1}"}}}'
    ).encode("utf-8")
    archive = BytesIO()
    with ZipFile(archive, "w") as package:
        package.writestr("headless/game/game.json", content)
    references, _, _, _ = extract_asset_package(archive.getvalue())
    manager = TheaterManager(tmp_path)
    manager.create_theater("Headless", "headless", reference_files=references)
    assert (tmp_path / "headless" / "game" / "game.json").read_bytes() == content
    assert not (tmp_path / "headless" / "game" / "panel.html").exists()

    game = GameState(tmp_path / "headless", Mock(), Mock())
    assert game.error == ""
    assert game.program is not None
    assert game.program.definition.headless is True
    payload = game.payload()
    assert payload is not None
    assert payload["headless"] is True
    game.act(GameAction(name="advance", arguments={}, revision=0), actor="narratron")
    assert game.state == {"step": 1}
