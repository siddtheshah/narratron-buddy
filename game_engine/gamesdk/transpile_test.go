package gamesdk

import (
	"strings"
	"testing"
)

type nestedStats struct {
	HP    int `json:"hp" schema:"min=0,max=100"`
	Score int `json:"score" schema:"min=0"`
}

type sampleState struct {
	Phase string      `json:"phase" schema:"enum=lobby|play|done"`
	Round int         `json:"round" schema:"min=1,max=10"`
	Items []int       `json:"items" schema:"maxItems=5,itemMin=0,itemMax=10"`
	Stats nestedStats `json:"stats"`
}

type sampleConstants struct {
	MaxRound int   `json:"max_round"`
	Slots    []int `json:"slots"`
}

type sampleDerived struct {
	IsDone bool `json:"is_done"`
}

type sampleParams struct {
	Delta int `json:"delta" schema:"min=1,max=5"`
}

func helperDouble(x int) int {
	return x * 2
}

func helperWithConst(c sampleConstants, x int) bool {
	return x <= c.MaxRound
}

func derivedIsDone(s sampleState, c sampleConstants) bool {
	return s.Round >= c.MaxRound || s.Phase == "done"
}

func guardAdvance(s sampleState, d sampleDerived, a sampleParams) bool {
	return !d.IsDone && a.Delta > 0
}

func resultAdvance(s sampleState, c sampleConstants, a sampleParams) sampleState {
	nextRound := s.Round + a.Delta
	if !helperWithConst(c, nextRound) {
		nextRound = c.MaxRound
	}
	bonus := helperDouble(a.Delta)
	s.Round = nextRound
	if nextRound >= c.MaxRound {
		s.Phase = "done"
	} else {
		s.Phase = "play"
	}
	s.Items = append(s.Items, bonus)
	return s
}

func badForLoopResult(s sampleState) sampleState {
	for i := 0; i < 3; i++ {
		s.Round++
	}
	return s
}

func TestGoTranspilerEndToEnd(t *testing.T) {
	g := NewGame().
		StateStruct(sampleState{
			Phase: "lobby",
			Round: 1,
			Items: []int{},
			Stats: nestedStats{HP: 100, Score: 0},
		}).
		ConstantsStruct(sampleConstants{
			MaxRound: 10,
			Slots:    Range(3),
		}).
		DerivedStruct(sampleDerived{})

	g.FunctionFn("helperDouble", helperDouble).
		FunctionFn("helperWithConst", helperWithConst).
		DerivedFn("is_done", derivedIsDone)

	g.Action("advance").
		ParamsStruct(sampleParams{}).
		GuardFn(guardAdvance).
		ResultFn(resultAdvance)

	g.Panel().
		ParamFn("label", func(s sampleState, d sampleDerived) string {
			switch s.Phase {
			case "lobby":
				return "Waiting"
			case "done":
				return "Finished"
			default:
				return "Round " + String(s.Round)
			}
		}).
		Action("go", "advance", ActionArgs(map[string]string{"delta": "1"}))

	compiled, err := g.Compile()
	if err != nil {
		t.Fatalf("expected transpiled game to compile, got:\n%v", err)
	}

	// Verify helperWithConst stripped the Constants parameter from CEL parameters.
	for _, fn := range compiled.Definition.Functions {
		if fn.Name == "helperWithConst" {
			if len(fn.Parameters) != 1 || fn.Parameters[0] != "x" {
				t.Fatalf("expected helperWithConst params [x], got %v", fn.Parameters)
			}
			if !strings.Contains(fn.Expr, "constants.max_round") {
				t.Fatalf("expected constants.max_round in helperWithConst expr, got %s", fn.Expr)
			}
		}
	}

	// Verify derived struct field access rewrote d.IsDone -> is_done.
	adv := compiled.Definition.Transitions["advance"]
	if !strings.Contains(adv.Guard, "is_done") {
		t.Fatalf("expected derived binding is_done in guard, got: %s", adv.Guard)
	}
	// Verify append(s.Items, bonus) transpiled to CEL list concat.
	if !strings.Contains(adv.Result, "state.items + [bonus]") {
		t.Fatalf("expected CEL list append in result, got: %s", adv.Result)
	}
}

func TestNativeTypesDeepStaticChecking(t *testing.T) {
	g := NewGame().
		StateStruct(sampleState{
			Phase: "lobby",
			Round: 1,
			Items: []int{},
			Stats: nestedStats{HP: 100, Score: 0},
		})
	// Nested field typo on state.stats.hpx should be caught by ext.NativeTypes!
	g.Action("bad").
		Guard(`state.stats.hpx > 0`).
		ResetToInitial()
	g.View(Text(`state.phase`))

	_, err := g.Compile()
	if err == nil {
		t.Fatal("expected deep static type error for state.stats.hpx, got nil")
	}
	if !strings.Contains(err.Error(), "undefined field 'hpx'") {
		t.Fatalf("expected undefined field 'hpx' error, got:\n%v", err)
	}
}

func TestNativeTypesTypeMismatchCaught(t *testing.T) {
	g := NewGame().
		StateStruct(sampleState{
			Phase: "lobby",
			Round: 1,
			Items: []int{},
			Stats: nestedStats{HP: 100, Score: 0},
		})
	// Comparing int state.stats.hp to string should be caught by ext.NativeTypes!
	g.Action("bad").
		Guard(`state.stats.hp == "high"`).
		ResetToInitial()
	g.View(Text(`state.phase`))

	_, err := g.Compile()
	if err == nil {
		t.Fatal("expected type mismatch error for state.stats.hp == \"high\", got nil")
	}
	if !strings.Contains(err.Error(), "no matching overload") {
		t.Fatalf("expected overload type mismatch error, got:\n%v", err)
	}
}

func TestTranspilerRejectsForLoopWithHelpfulMessage(t *testing.T) {
	g := NewGame().
		StateStruct(sampleState{Phase: "lobby", Round: 1, Items: []int{}, Stats: nestedStats{HP: 100}})
	g.Action("bad").ResultFn(badForLoopResult)
	g.View(Text(`state.phase`))

	_, err := g.Compile()
	if err == nil {
		t.Fatal("expected error for for-loop in transpiled function, got nil")
	}
	if !strings.Contains(err.Error(), "for loops cannot be transpiled") {
		t.Fatalf("expected helpful for-loop error, got:\n%v", err)
	}
}
