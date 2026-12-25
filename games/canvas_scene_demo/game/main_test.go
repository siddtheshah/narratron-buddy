package main

import (
	"bytes"
	"os"
	"testing"
)

func computeDerived(s State) Derived {
	d := Derived{}
	d.Complete = derivedComplete(s)
	d.CanMove = derivedCanMove(s, d)
	d.CanCharge = derivedCanCharge(s)
	d.Status = derivedStatus(s, d)
	return d
}

// TestCanvasSceneDemoRulesDirectlyInGo runs the exact transpiled Go game logic natively.
func TestCanvasSceneDemoRulesDirectlyInGo(t *testing.T) {
	s := initialState()
	d := computeDerived(s)
	if !advanceGuard(d) || chargeGuard(d) {
		t.Fatalf("unexpected initial guards: %+v", d)
	}
	if d.Status != "Advance to the relay" {
		t.Fatalf("unexpected initial status: %q", d.Status)
	}

	s = applyAdvance(s)
	d = computeDerived(s)
	if s.Position != 1 || advanceGuard(d) || !chargeGuard(d) {
		t.Fatalf("unexpected state/guards at pad 1: state=%+v derived=%+v", s, d)
	}
	if d.Status != "Charge the relay" {
		t.Fatalf("unexpected status at pad 1: %q", d.Status)
	}

	s = applyCharge(s)
	d = computeDerived(s)
	if !s.Powered || !advanceGuard(d) || chargeGuard(d) {
		t.Fatalf("unexpected state/guards after charging: state=%+v derived=%+v", s, d)
	}
	if d.Status != "Gate unlocked" {
		t.Fatalf("unexpected status after charging: %q", d.Status)
	}

	s = applyAdvance(s)
	d = computeDerived(s)
	if !d.Complete || advanceGuard(d) || chargeGuard(d) || !invPoweredToFinish(s) {
		t.Fatalf("unexpected final state/guards: state=%+v derived=%+v", s, d)
	}
	if d.Status != "Relay online" {
		t.Fatalf("unexpected final status: %q", d.Status)
	}
}

func TestBuildCanvasSceneDemoCompilesCleanly(t *testing.T) {
	compiled, err := buildCanvasSceneDemo().Compile()
	if err != nil {
		t.Fatalf("buildCanvasSceneDemo failed to compile:\n%v", err)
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
