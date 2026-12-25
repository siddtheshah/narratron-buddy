package main

import (
	"testing"

	"narratron/game_engine/gamesdk"
)

// TestGameRulesDirectlyInGo proves that the exact same Go functions that transpile
// to CEL can be unit-tested natively with `go test`!
func TestGameRulesDirectlyInGo(t *testing.T) {
	c := gameConstants()
	s := initialState()

	if !moveGuard(s, MoveParams{Index: 4}) {
		t.Fatal("expected center square 4 to be legal initially")
	}
	s = move(s, c, MoveParams{Index: 4})
	if s.Board[4] != PlayerX || s.Turn != PlayerO {
		t.Fatalf("unexpected state after X move: %+v", s)
	}
	if moveGuard(s, MoveParams{Index: 0}) {
		t.Fatal("X should not be able to move on O's turn")
	}

	s = narratronMove(s, c, MoveParams{Index: 0})
	s = move(s, c, MoveParams{Index: 2})
	s = narratronMove(s, c, MoveParams{Index: 1})
	s = move(s, c, MoveParams{Index: 6})

	if s.Winner != PlayerX {
		t.Fatalf("expected X to win on diagonal 2-4-6, got %+v", s)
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
	moveDef := compiled.Definition.Transitions["move"]
	if len(moveDef.Bindings) == 0 {
		t.Fatalf("expected transpiler to emit transition bindings for move, got result: %s", moveDef.Result)
	}
}
