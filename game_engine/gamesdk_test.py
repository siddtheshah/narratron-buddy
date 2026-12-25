"""End-to-end verification that Go gamesdk-compiled game.json runs in Narratron's GameState."""
from __future__ import annotations

from pathlib import Path
from shutil import copytree, which
import subprocess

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


def _build_tictactoe_json(out_path: Path) -> None:
    go_bin = _find_go_binary()
    if go_bin is None:
        pytest.skip("Go toolchain is not installed in this environment.")
    sdk_dir = Path("game_engine/gamesdk").resolve()
    result = subprocess.run(
        [go_bin, "run", "./examples/tictactoe", "-out", str(out_path)],
        cwd=sdk_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"gamesdk build failed:\n{result.stderr}"


def test_gamesdk_tictactoe_runs_in_production_game_state(tmp_path: Path) -> None:
    theater = TheaterManager(tmp_path).theater("tictactoe-sdk")
    copytree(Path("games/example_game"), theater.directory(), dirs_exist_ok=True)
    # Replace the hand-authored game.yaml with Go-compiled game.json.
    (theater.directory() / "game" / "game.yaml").unlink()
    _build_tictactoe_json(theater.directory() / "game" / "game.json")

    canvas = CanvasStateManager(theater)
    canvas.visual.show_image(str(theater.directory() / "stamps/crown.png"))
    game = canvas.game
    assert game is not None
    assert game.error == ""
    assert game.state["board"] == [0] * 9
    assert game.state["turn"] == 1

    # Player moves X at center (4).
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

    # Invalid move on occupied square 4 is rejected.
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

    # Narratron plays O at 0.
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

    # Complete an X win (squares 4, 2, 6) and verify the victory crown stamp is placed.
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

    # Reset clears the board and removes the victory crown stamp.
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
