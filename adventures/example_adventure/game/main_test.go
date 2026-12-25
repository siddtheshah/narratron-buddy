package main

import (
	"bytes"
	"os"
	"testing"

	"narratron/game_engine/gamesdk"
)

func computeDerived(s State, c Constants) Derived {
	moves := derivedMoves(s, c)
	d := Derived{Moves: moves}
	d.Sources = derivedSources(d)
	d.Targets = derivedTargets(s, d)
	return d
}

// TestCheckersRulesDirectlyInGo runs the exact transpiled Go game logic natively.
func TestCheckersRulesDirectlyInGo(t *testing.T) {
	c := gameConstants()
	if len(c.Edges) != 170 {
		t.Fatalf("expected 170 checkers edges, got %d", len(c.Edges))
	}

	s := initialState()
	d := computeDerived(s, c)
	if !selectGuard(d, SelectParams{Index: 40}) {
		t.Fatal("expected square 40 (a3) to be selectable initially")
	}
	s = selectPiece(s, SelectParams{Index: 40})
	if s.Selected != 40 {
		t.Fatalf("expected selected=40, got %d", s.Selected)
	}

	d = computeDerived(s, c)
	if !moveGuard(d, MoveParams{Source: 40, Target: 33}) {
		t.Fatal("expected move 40->33 (a3->b4) to be legal")
	}
	next := applyPlayerMove(s, c, d, MoveParams{Source: 40, Target: 33})
	if next.Turn != Ivory || next.Board[40] != Empty || next.Board[33] != Red {
		t.Fatalf("unexpected state after a3->b4: %+v", next)
	}
	if statusParam(next) != "Ivory to move" {
		t.Fatalf("expected 'Ivory to move', got %q", statusParam(next))
	}
	effects := moveCanvasEffects(s, next, gamesdk.Canvas{Page: &gamesdk.CanvasPage{ID: "p1"}})
	if len(effects) != 0 {
		t.Fatalf("non-winning move should produce no canvas effects, got %+v", effects)
	}
}

func TestBuildCheckersCompilesCleanly(t *testing.T) {
	compiled, err := buildCheckers().Compile()
	if err != nil {
		t.Fatalf("buildCheckers failed to compile:\n%v", err)
	}
	if len(compiled.JSON) == 0 {
		t.Fatal("expected non-empty game.json")
	}
	if compiled.Definition.Transitions["request_narratron_action"].Result != "state" {
		t.Fatalf("expected unmodified return s to emit 'state', got %q", compiled.Definition.Transitions["request_narratron_action"].Result)
	}
	if len(compiled.Definition.Transitions["move"].Bindings) != 8 {
		t.Fatalf("expected 8 bindings in move transition, got %d: %+v", len(compiled.Definition.Transitions["move"].Bindings), compiled.Definition.Transitions["move"].Bindings)
	}

	onDisk, err := os.ReadFile("game.json")
	if err != nil {
		t.Fatalf("read checked-in game.json: %v", err)
	}
	if !bytes.Equal(onDisk, compiled.JSON) {
		t.Fatalf("checked-in game.json is out of date with main.go; run `go run . -out game.json`")
	}
}
