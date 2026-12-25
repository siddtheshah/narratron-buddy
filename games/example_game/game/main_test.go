package main

import (
	"bytes"
	"os"
	"testing"

	"narratron/game_engine/gamesdk"
)

// TestTicTacToeRulesDirectlyInGo runs the exact transpiled Go game logic natively.
func TestTicTacToeRulesDirectlyInGo(t *testing.T) {
	c := gameConstants()
	s := initialState()

	if !moveGuard(s, MoveParams{Index: 0}) {
		t.Fatal("expected square 0 to be playable initially")
	}
	if narratronAvailable(s) {
		t.Fatal("expected narratron not available on X's turn")
	}

	s = applyPlayerMove(s, c, MoveParams{Index: 0})
	if s.Turn != O || s.Board[0] != X || s.Winner != Empty || s.Draw {
		t.Fatalf("unexpected state after X at 0: %+v", s)
	}
	if !narratronAvailable(s) {
		t.Fatal("expected narratron available on O's turn")
	}

	s = applyNarratronMove(s, c, MoveParams{Index: 3})
	s = applyPlayerMove(s, c, MoveParams{Index: 1})
	s = applyNarratronMove(s, c, MoveParams{Index: 4})
	s = applyPlayerMove(s, c, MoveParams{Index: 2})
	if s.Winner != X || s.Draw {
		t.Fatalf("expected X to win across top row: %+v", s)
	}
	effects := moveCanvasEffects(s, gamesdk.Canvas{Page: &gamesdk.CanvasPage{ID: "p1"}})
	if len(effects) != 1 || effects[0].Key != "tictactoe-victory-crown" {
		t.Fatalf("expected victory crown stamp effect, got %+v", effects)
	}
}

func TestBuildTicTacToeCompilesCleanly(t *testing.T) {
	compiled, err := buildTicTacToe().Compile()
	if err != nil {
		t.Fatalf("buildTicTacToe failed to compile:\n%v", err)
	}
	if len(compiled.JSON) == 0 {
		t.Fatal("expected non-empty game.json")
	}

	onDisk, err := os.ReadFile("game.json")
	if err != nil {
		t.Fatalf("read checked-in game.json: %v", err)
	}
	if !bytes.Equal(onDisk, compiled.JSON) {
		t.Fatalf("checked-in game.json is out of date with main.go; run `go run . -out game.json`")
	}
}
