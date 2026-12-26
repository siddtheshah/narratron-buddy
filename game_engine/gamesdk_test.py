"""End-to-end verification that Go gamesdk-compiled game.json runs in Narratron's GameState."""
from __future__ import annotations

from pathlib import Path
from shutil import copytree, which
import subprocess

from pydantic import JsonValue
import pytest

from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import TheaterManager
from game_engine.game_runtime import GameAction


def _find_go_binary() -> str | None:
    found = which("go")
    if found is not None:
        return found
    for candidate in ("/opt/homebrew/bin/go", "/usr/local/go/bin/go"):
        if Path(candidate).is_file():
            return candidate
    return None


def _run_go_game_build(module_dir: Path, pkg: str, out_path: Path) -> None:
    go_bin = _find_go_binary()
    if go_bin is None:
        pytest.skip("Go toolchain is not installed in this environment.")
    result = subprocess.run(
        [go_bin, "run", pkg, "-out", str(out_path)],
        cwd=module_dir.resolve(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"gamesdk build ({module_dir}/{pkg}) failed:\n{result.stderr}"


def test_gamesdk_tictactoe_runs_in_production_game_state(tmp_path: Path) -> None:
    theater = TheaterManager(tmp_path).theater("tictactoe-sdk")
    copytree(Path("games/example_game"), theater.directory(), dirs_exist_ok=True)
    (theater.directory() / "game" / "game.yaml").unlink(missing_ok=True)
    _run_go_game_build(Path("game_engine/gamesdk"), "./examples/tictactoe", theater.directory() / "game" / "game.json")

    canvas = CanvasStateManager(theater)
    canvas.visual.show_image(str(theater.directory() / "stamps/crown.png"))
    game = canvas.game
    assert game is not None
    assert game.error == ""
    assert game.state["board"] == [0] * 9
    assert game.state["turn"] == 1

    game.act(
        GameAction(
            name="move",
            arguments={"index": 4},
            revision=game.revision,
            canvas_revision=canvas.canvas_observation().revision,
        ),
        actor="player",
    )
    assert game.state["board"] == [0, 0, 0, 0, 1, 0, 0, 0, 0]
    assert game.state["turn"] == -1

    with pytest.raises(ValueError):
        game.act(
            GameAction(
                name="move",
                arguments={"index": 4},
                revision=game.revision,
                canvas_revision=canvas.canvas_observation().revision,
            ),
            actor="player",
        )

    game.act(
        GameAction(
            name="narratron_move",
            arguments={"index": 0},
            revision=game.revision,
            canvas_revision=canvas.canvas_observation().revision,
        ),
        actor="narratron",
    )
    assert game.state["board"] == [-1, 0, 0, 0, 1, 0, 0, 0, 0]
    assert game.state["turn"] == 1

    for actor, name, index in (
        ("player", "move", 2),
        ("narratron", "narratron_move", 1),
        ("player", "move", 6),
    ):
        game.act(
            GameAction(
                name=name,
                arguments={"index": index},
                revision=game.revision,
                canvas_revision=canvas.canvas_observation().revision,
            ),
            actor=actor,
        )
    assert game.state["winner"] == 1
    stamps = canvas.canvas_observation().stamps
    assert any(stamp.game_key == "tictactoe-victory-crown" for stamp in stamps.values())

    game.act(
        GameAction(
            name="reset",
            arguments={},
            revision=game.revision,
            canvas_revision=canvas.canvas_observation().revision,
        ),
        actor="player",
    )
    assert game.state["board"] == [0] * 9
    assert game.state["winner"] == 0
    stamps_after = canvas.canvas_observation().stamps
    assert not any(stamp.game_key == "tictactoe-victory-crown" for stamp in stamps_after.values())


def test_example_adventure_game_json_matches_go_source_and_plays_cleanly(tmp_path: Path) -> None:
    game_dir = Path("adventures/example_adventure/game")
    checked_in = game_dir / "game.json"
    assert checked_in.is_file()
    assert not (game_dir / "game.yaml").exists()

    rebuilt = tmp_path / "rebuilt_game.json"
    _run_go_game_build(game_dir, ".", rebuilt)
    assert checked_in.read_bytes() == rebuilt.read_bytes(), (
        "adventures/example_adventure/game/game.json is out of date with main.go; "
        "run `cd adventures/example_adventure/game && go run . -out game.json`"
    )

    theater = TheaterManager(tmp_path).theater("checkers-go")
    copytree(Path("adventures/example_adventure"), theater.directory(), dirs_exist_ok=True)
    canvas = CanvasStateManager(theater)
    canvas.visual.show_image(str(theater.directory() / "stamps/crown.png"))
    game = canvas.game
    assert game is not None
    assert game.error == ""

    def act(name: str, arguments: dict[str, JsonValue], actor: str = "player") -> None:
        game.act(
            GameAction(
                name=name,
                arguments=arguments,
                revision=game.revision,
                canvas_revision=canvas.canvas_observation().revision,
            ),
            actor=actor,
        )

    act("select", {"index": 40})
    assert game.state["selected"] == 40
    act("move", {"source": 40, "target": 33})
    assert game.state["board"][33] == 1
    assert game.state["turn"] == -1
    act("narratron_move", {"source": 17, "target": 24}, actor="narratron")
    assert game.state["board"][24] == -1
    assert game.state["turn"] == 1
