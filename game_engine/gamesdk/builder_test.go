package gamesdk

import (
	"encoding/json"
	"strings"
	"testing"
)

func minimalCounterGame() *GameBuilder {
	g := NewGame()
	g.StateInt("count", 0, Min(0), Max(10))
	g.Action("increment").
		Permission("contributor").
		Guard(`state.count < 10`).
		PatchResult(map[string]string{
			"count": `state.count + 1`,
		})
	g.Panel().
		Param("count", `state.count`).
		Action("increment", "increment", "{}", WithActionPermission("contributor"))
	return g
}

func TestMinimalCounterCompilesToJSON(t *testing.T) {
	compiled, err := minimalCounterGame().Compile()
	if err != nil {
		t.Fatalf("expected valid game, got error: %v", err)
	}
	if compiled.Definition.Version != 2 {
		t.Fatalf("expected version 2, got %d", compiled.Definition.Version)
	}
	if len(compiled.JSON) == 0 {
		t.Fatal("expected non-empty JSON output")
	}

	var parsed map[string]any
	if err := json.Unmarshal(compiled.JSON, &parsed); err != nil {
		t.Fatalf("invalid JSON output: %v", err)
	}
	transitions := parsed["transitions"].(map[string]any)
	inc := transitions["increment"].(map[string]any)
	if inc["result"] != `{"count": state.count + 1}` {
		t.Fatalf("unexpected PatchResult output: %v", inc["result"])
	}
}

func TestOrderedFunctionsPreservedInJSON(t *testing.T) {
	g := minimalCounterGame()
	g.Function("twice", []string{"x"}, `x * 2`)
	g.Function("fourTimes", []string{"x"}, `twice(twice(x))`)

	compiled, err := g.Compile()
	if err != nil {
		t.Fatalf("expected valid ordered functions, got error: %v", err)
	}
	jsonStr := string(compiled.JSON)
	idxTwice := strings.Index(jsonStr, `"twice":`)
	idxFour := strings.Index(jsonStr, `"fourTimes":`)
	if idxTwice < 0 || idxFour < 0 || idxTwice >= idxFour {
		t.Fatalf("expected 'twice' before 'fourTimes' in JSON, got: %s", jsonStr)
	}
}

func TestPatchResultCopiesUnchangedFields(t *testing.T) {
	g := NewGame()
	g.StateInt("a", 1)
	g.StateString("b", "hello", MaxLen(20))
	g.StateBool("c", false)
	g.Action("bump").PatchResult(map[string]string{"a": "state.a + 1"})
	g.Panel().Param("b", `state.b`)

	compiled, err := g.Compile()
	if err != nil {
		t.Fatalf("compile failed: %v", err)
	}
	got := compiled.Definition.Transitions["bump"].Result
	want := `{"a": state.a + 1, "b": state.b, "c": state.c}`
	if got != want {
		t.Fatalf("PatchResult mismatch:\n got: %s\nwant: %s", got, want)
	}
}

func TestCompileCatchesErrors(t *testing.T) {
	tests := []struct {
		name    string
		build   func() *GameBuilder
		wantSub string
	}{
		{
			name: "unknown state field in guard",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("bad").Guard(`state.cnt < 5`).PatchResult(map[string]string{"count": "state.count + 1"})
				return g
			},
			wantSub: "unknown state variable state.cnt",
		},
		{
			name: "unknown action parameter",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("add").
					ParamInt("amount", Min(1), Max(5)).
					PatchResult(map[string]string{"count": "state.count + action.amt"})
				return g
			},
			wantSub: "unknown action parameter action.amt",
		},
		{
			name: "unknown constant",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Const("limit", 10)
				g.Action("bad").Guard(`state.count < constants.lim`).ResetToInitial()
				return g
			},
			wantSub: "unknown constant constants.lim",
		},
		{
			name: "unknown state field in PatchResult",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("bad").PatchResult(map[string]string{"nonexistent": "1"})
				return g
			},
			wantSub: `unknown state variable "nonexistent"`,
		},
		{
			name: "CEL syntax error",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("bad").Guard(`state.count <`).ResetToInitial()
				return g
			},
			wantSub: "CEL compile error",
		},
		{
			name: "non-bool guard",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("bad").Guard(`1 + 2`).ResetToInitial()
				return g
			},
			wantSub: "expected bool expression",
		},
		{
			name: "forward function reference rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Function("first", []string{"x"}, `second(x)`)
				g.Function("second", []string{"x"}, `x + 1`)
				return g
			},
			wantSub: "undeclared reference to 'second'",
		},
		{
			name: "recursive function rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Function("fact", []string{"n"}, `n <= 1 ? 1 : n * fact(n - 1)`)
				return g
			},
			wantSub: "undeclared reference to 'fact'",
		},
		{
			name: "unsupported CEL method rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("bad").Guard(`"hello".startsWith("h")`).ResetToInitial()
				return g
			},
			wantSub: `unsupported CEL method "startsWith"`,
		},
		{
			name: "action in available rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("narr").Actor("narratron").Available(`action.x > 0`).ResetToInitial()
				return g
			},
			wantSub: "undeclared reference to 'action'",
		},
		{
			name: "canvas without canvas_api rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("bad").Guard(`canvas.page != null`).ResetToInitial()
				return g
			},
			wantSub: "undeclared reference to 'canvas'",
		},
		{
			name: "next_state outside canvas_effects rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame().CanvasAPI("put_stamp")
				g.Action("bad").Guard(`next_state.count > 0`).ResetToInitial()
				return g
			},
			wantSub: "undeclared reference to 'next_state'",
		},
		{
			name: "function accessing state implicitly rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Function("bad", []string{"x"}, `state.count + x`)
				return g
			},
			wantSub: "undeclared reference to 'state'",
		},
		{
			name: "narratron action with contributor permission rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("bad").Actor("narratron").Permission("contributor").ResetToInitial()
				return g
			},
			wantSub: "narratron actions cannot declare contributor permission",
		},
		{
			name: "user field other than username rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Action("bad").Guard(`user.email != ""`).ResetToInitial()
				return g
			},
			wantSub: "user only exposes user.username",
		},
		{
			name: "schema $ref rejected",
			build: func() *GameBuilder {
				g := NewGame()
				g.StateField("x", 0, Schema{"$ref": "#/defs/foo"})
				g.Action("noop").ResetToInitial()
				g.Panel().Param("hi", `"hi"`)
				return g
			},
			wantSub: `cannot contain "$ref" references`,
		},
		{
			name: "multiple presentations rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.RenderedCanvas(SVG("0 0 10 10"))
				return g
			},
			wantSub: "specify exactly one of Panel, RenderedCanvas, or Headless",
		},
		{
			name: "no presentation rejected",
			build: func() *GameBuilder {
				g := NewGame()
				g.StateInt("count", 0)
				g.Action("noop").ResetToInitial()
				return g
			},
			wantSub: "specify exactly one of Panel, RenderedCanvas, or Headless",
		},
		{
			name: "headless combined with panel rejected",
			build: func() *GameBuilder {
				g := minimalCounterGame()
				g.Headless()
				return g
			},
			wantSub: "specify exactly one of Panel, RenderedCanvas, or Headless",
		},
		{
			name: "headless combined with rendered_canvas rejected",
			build: func() *GameBuilder {
				g := NewGame()
				g.StateInt("count", 0)
				g.Action("noop").ResetToInitial()
				g.Headless()
				g.RenderedCanvas(SVG("0 0 10 10"))
				return g
			},
			wantSub: "specify exactly one of Panel, RenderedCanvas, or Headless",
		},
		{
			name: "headless combined with local_preview rejected",
			build: func() *GameBuilder {
				g := NewGame()
				g.StateInt("count", 0)
				g.Action("noop").ResetToInitial()
				g.Headless().LocalPreview(true)
				return g
			},
			wantSub: "headless games cannot enable LocalPreview",
		},
		{
			name: "headless combined with keyboard rejected",
			build: func() *GameBuilder {
				g := NewGame()
				g.StateInt("count", 0)
				g.Action("noop").ResetToInitial()
				g.CanvasAPI().Keyboard("true", KeyboardBinding{
					ID: "step", Key: "ArrowRight", Label: "Step", Enabled: "true",
					Action: NewViewAction("noop", "{}"),
				}).Headless()
				return g
			},
			wantSub: "headless games cannot declare Keyboard shortcuts",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			_, err := tc.build().Compile()
			if err == nil {
				t.Fatalf("expected compile error containing %q, got nil", tc.wantSub)
			}
			if !strings.Contains(err.Error(), tc.wantSub) {
				t.Fatalf("expected error containing %q, got:\n%v", tc.wantSub, err)
			}
		})
	}
}

func TestRenderedCanvasAndRepeatBindings(t *testing.T) {
	g := NewGame()
	g.StateInt("column", 0, Min(0), Max(9))
	g.ConstRange("tiles", 4)
	g.Action("step").Guard(`state.column < 9`).PatchResult(map[string]string{"column": "state.column + 1"})
	g.RenderedCanvas(
		SVG("0 0 960 540",
			Image("tile.svg").
				RepeatOver(`constants.tiles`, "tile").
				Prop("x", `tile * 96`).
				Prop("y", `0`).
				Prop("width", `96`).
				Prop("height", `96`),
		),
	)

	if _, err := g.Compile(); err != nil {
		t.Fatalf("expected valid rendered_canvas game, got error: %v", err)
	}
}

func TestCanvasAPIEmptyEffectsSerializesAsEmptyArray(t *testing.T) {
	compiled, err := minimalCounterGame().CanvasAPI().Compile()
	if err != nil {
		t.Fatalf("expected valid game with empty CanvasAPI effects, got error: %v", err)
	}
	if !strings.Contains(string(compiled.JSON), `"effects":[]`) {
		t.Fatalf("expected empty effects array in JSON, got:\n%s", string(compiled.JSON))
	}
}

func TestHeadlessGameCompiles(t *testing.T) {
	g := NewGame()
	g.StateInt("step", 0, Min(0), Max(10))
	g.ModelState(`{"step": state.step}`)
	g.Action("advance").
		Actor("narratron").
		Guard(`state.step < 10`).
		PatchResult(map[string]string{"step": "state.step + 1"})
	g.Headless()

	compiled, err := g.Compile()
	if err != nil {
		t.Fatalf("expected valid headless game, got error: %v", err)
	}
	if !compiled.Definition.Headless {
		t.Fatalf("expected Definition.Headless to be true")
	}
	if compiled.Definition.Panel != nil || compiled.Definition.RenderedCanvas != nil {
		t.Fatalf("expected Panel and RenderedCanvas to be nil for headless game")
	}
	var parsed map[string]any
	if err := json.Unmarshal(compiled.JSON, &parsed); err != nil {
		t.Fatalf("invalid JSON: %v", err)
	}
	if parsed["headless"] != true {
		t.Fatalf("expected headless=true in JSON, got %v", parsed["headless"])
	}
	if _, hasPanel := parsed["panel"]; hasPanel {
		t.Fatalf("expected panel to be omitted in headless JSON")
	}
	if _, hasCanvas := parsed["rendered_canvas"]; hasCanvas {
		t.Fatalf("expected rendered_canvas to be omitted in headless JSON")
	}
}

func TestBootstrapActionCompilesAndValidates(t *testing.T) {
	g := NewGame()
	g.StateBool("ready", false)
	g.Action("init").
		Actor("narratron").
		Available(`!state.ready`).
		Guard(`!state.ready`).
		PatchResult(map[string]string{"ready": "true"})
	g.Action("move").
		Actor("player").
		Available(`state.ready`).
		Guard(`state.ready`).
		PatchResult(map[string]string{"ready": "true"})
	g.BootstrapAction("init")
	g.Headless()

	compiled, err := g.Compile()
	if err != nil {
		t.Fatalf("expected valid bootstrap_action game, got error: %v", err)
	}
	if compiled.Definition.BootstrapAction != "init" {
		t.Fatalf("expected BootstrapAction=init, got %q", compiled.Definition.BootstrapAction)
	}
	if !strings.Contains(string(compiled.JSON), `"bootstrap_action":"init"`) {
		t.Fatalf("expected bootstrap_action in JSON, got:\n%s", string(compiled.JSON))
	}

	// Reject unknown, player-actor, and required-argument targets.
	for _, tc := range []struct {
		name   string
		target string
		setup  func(b *GameBuilder)
	}{
		{name: "unknown", target: "missing"},
		{name: "player_actor", target: "move"},
		{
			name:   "required_arg",
			target: "param_init",
			setup: func(b *GameBuilder) {
				b.Action("param_init").Actor("narratron").ParamString("seed").PatchResult(map[string]string{"ready": "true"})
			},
		},
		{
			name:   "too_long",
			target: strings.Repeat("a", 81),
			setup: func(b *GameBuilder) {
				b.Action(strings.Repeat("a", 81)).Actor("narratron").PatchResult(map[string]string{"ready": "true"})
			},
		},
		{
			name:   "min_properties",
			target: "min_props_init",
			setup: func(b *GameBuilder) {
				b.Action("min_props_init").Actor("narratron").ParametersSchema(map[string]any{
					"type":          "object",
					"minProperties": 1,
				}).PatchResult(map[string]string{"ready": "true"})
			},
		},
	} {
		bad := NewGame()
		bad.StateBool("ready", false)
		bad.Action("init").Actor("narratron").PatchResult(map[string]string{"ready": "true"})
		bad.Action("move").Actor("player").PatchResult(map[string]string{"ready": "true"})
		if tc.setup != nil {
			tc.setup(bad)
		}
		bad.BootstrapAction(tc.target)
		bad.Headless()
		if _, err := bad.Compile(); err == nil {
			t.Fatalf("expected compile error for %s bootstrap_action %q", tc.name, tc.target)
		}
	}
}
