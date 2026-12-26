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
	g.Panel().Param("phase", `state.phase`)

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
	g.Panel().Param("phase", `state.phase`)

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
	g.Panel().Param("phase", `state.phase`)

	_, err := g.Compile()
	if err == nil {
		t.Fatal("expected error for for-loop in transpiled function, got nil")
	}
	if !strings.Contains(err.Error(), "for loops cannot be transpiled") {
		t.Fatalf("expected helpful for-loop error, got:\n%v", err)
	}
}

type optionalTrait struct {
	Name  string `json:"name"`
	Stars *int   `json:"stars,omitempty" schema:"min=0,max=3,optional"`
}

type optionalState struct {
	Trait optionalTrait `json:"trait"`
}

func TestOmitemptyAndHasField(t *testing.T) {
	if HasField(optionalTrait{Name: "a"}, "stars") {
		t.Fatal("expected HasField to return false for nil omitempty pointer")
	}
	stars := 2
	if !HasField(optionalTrait{Name: "a", Stars: &stars}, "stars") {
		t.Fatal("expected HasField to return true for non-nil omitempty pointer")
	}
	g := NewGame().
		StateStruct(optionalState{Trait: optionalTrait{Name: "none"}})
	g.Action("check").
		GuardFn(func(s optionalState) bool { return HasField(s.Trait, "stars") && *s.Trait.Stars > 0 }).
		ResetToInitial()
	g.Panel().Param("trait_name", `state.trait.name`)

	compiled, err := g.Compile()
	if err != nil {
		t.Fatalf("expected compile with HasField to succeed, got: %v", err)
	}
	jsonStr := string(compiled.JSON)
	if strings.Contains(jsonStr, `"stars":null`) {
		t.Fatalf("expected nil omitempty pointer to be omitted from initial JSON, got:\n%s", jsonStr)
	}
	if !strings.Contains(compiled.Definition.Transitions["check"].Guard, `"stars" in state.trait`) {
		t.Fatalf("expected HasField to transpile to '\"stars\" in state.trait', got: %s", compiled.Definition.Transitions["check"].Guard)
	}
}

type nativeListState struct {
	Items []optionalTrait `json:"items"`
}

func TestNativeStructAndMapLiteralInteroperate(t *testing.T) {
	g := NewGame().
		StateStruct(nativeListState{Items: []optionalTrait{{Name: "a"}}})
	g.Action("update").
		ResultFn(func(s nativeListState) nativeListState {
			s.Items = Map(s.Items, func(it optionalTrait) optionalTrait {
				if it.Name == "a" {
					return optionalTrait{Name: "b"}
				}
				return it
			})
			s.Items = append(s.Items, optionalTrait{Name: "c"})
			return s
		})
	g.Panel().Param("ok", `"ok"`)

	if _, err := g.Compile(); err != nil {
		t.Fatalf("expected native struct + map literal ternary and list concat to compile, got: %v", err)
	}
}

func TestStripRedundantTernaryParens(t *testing.T) {
	cases := []struct {
		in   string
		want string
	}{
		{`(k == "def") ? v : pl.defense`, `k == "def" ? v : pl.defense`},
		{`viewer_seated ? ("Secret Ledger (" + viewer_player.username + ")") : ""`, `viewer_seated ? "Secret Ledger (" + viewer_player.username + ")" : ""`},
		{`(a || b) ? (c + d) : (e * f)`, `a || b ? c + d : e * f`},
		{`a + (b ? c : d)`, `a + (b ? c : d)`},
		{`a ? (b ? c : d) : e`, `a ? (b ? c : d) : e`},
		{`(a == 1) ? true : false`, `a == 1 ? true : false`},
	}
	for _, tc := range cases {
		got, err := CanonicalizeCEL(tc.in)
		if err != nil {
			t.Fatalf("CanonicalizeCEL(%q) error: %v", tc.in, err)
		}
		if got != tc.want {
			t.Fatalf("CanonicalizeCEL(%q):\n got: %s\nwant: %s", tc.in, got, tc.want)
		}
	}
}

type unionPayload struct {
	Square *int    `json:"square,omitempty"`
	Label  *string `json:"label,omitempty"`
}

type unionState struct {
	Payload unionPayload `json:"payload"`
}

type unionParams struct {
	Op string `json:"op"`
}

func clearUnionPayload(s unionState, a unionParams) unionState {
	s.Payload = unionPayload{}
	return s
}

func setUnionPayload(s unionState, a unionParams) unionState {
	sq := 4
	s.Payload = unionPayload{Square: &sq}
	return s
}

func TestSchemaOverridesAndCompositeLitOmitempty(t *testing.T) {
	customState := Schema{
		"type":                 "object",
		"title":                "CustomState",
		"properties":           map[string]any{"payload": map[string]any{"type": "object"}},
		"required":             []string{"payload"},
		"additionalProperties": false,
	}
	customParams := Schema{
		"oneOf": []any{
			map[string]any{"type": "object", "properties": map[string]any{"op": map[string]any{"const": "a"}}, "required": []string{"op"}, "additionalProperties": false},
			map[string]any{"type": "object", "properties": map[string]any{"op": map[string]any{"const": "b"}}, "required": []string{"op"}, "additionalProperties": false},
		},
	}

	g := NewGame().
		StateStruct(unionState{Payload: unionPayload{}}).
		StateSchema(customState)
	g.Action("clear").
		ParamsStruct(unionParams{}).
		ParametersSchema(customParams).
		ResultFn(clearUnionPayload)
	g.Action("set").
		ParamsStruct(unionParams{}).
		ResultFn(setUnionPayload)
	g.Action("has_square").
		GuardFn(func(s unionState) bool { return s.Payload.Square != nil }).
		ResetToInitial()
	g.Panel().Param("ok", `"ok"`)

	compiled, err := g.Compile()
	if err != nil {
		t.Fatalf("expected compile with schema overrides + omitempty struct literals to succeed, got: %v", err)
	}
	if compiled.Definition.StateSchema["title"] != "CustomState" {
		t.Fatalf("expected custom state_schema title, got: %v", compiled.Definition.StateSchema)
	}
	if _, ok := compiled.Definition.Transitions["clear"].Parameters["oneOf"]; !ok {
		t.Fatalf("expected custom oneOf parameters schema, got: %v", compiled.Definition.Transitions["clear"].Parameters)
	}
	if got := compiled.Definition.Transitions["clear"].Result; got != `{"payload": {}}` {
		t.Fatalf("expected empty omitempty struct literal, got: %s", got)
	}
	if got := compiled.Definition.Transitions["set"].Result; got != `{"payload": {"square": 4}}` {
		t.Fatalf("expected partial omitempty struct literal, got: %s", got)
	}
}

type panelActionTestState struct {
	Selected int  `json:"selected"`
	Ready    bool `json:"ready"`
}

type panelActionPickParams struct {
	Index int `json:"index"`
}

func panelPickResult(s panelActionTestState, a panelActionPickParams) panelActionTestState {
	s.Selected = a.Index
	return s
}

func panelGoResult(s panelActionTestState) panelActionTestState {
	s.Ready = !s.Ready
	return s
}

func panelPickCurArgs(s panelActionTestState) map[string]any {
	return map[string]any{"index": s.Selected}
}

func panelToggleName(s panelActionTestState) string {
	if s.Ready {
		return "go"
	}
	return "pick"
}

func panelToggleArgs(s panelActionTestState) map[string]any {
	if s.Ready {
		return map[string]any{}
	}
	return map[string]any{"index": s.Selected}
}

func panelBadInt(s panelActionTestState) int {
	return s.Selected
}

func TestPanelActionFnAndActionExprFn(t *testing.T) {
	g := NewGame().StateStruct(panelActionTestState{Selected: 2, Ready: true})
	g.Action("pick").ParamsStruct(panelActionPickParams{}).ResultFn(panelPickResult)
	g.Action("go").ResultFn(panelGoResult)
	g.Panel().
		ParamFn("selected", panelBadInt).
		ActionFn("pick_cur", "pick", panelPickCurArgs, WithActionPermission("contributor")).
		ActionExprFn("toggle_or_pick", panelToggleName, panelToggleArgs, WithConfirmation("Confirm?")).
		ActionFn("noop", "go", nil)

	compiled, err := g.Compile()
	if err != nil {
		t.Fatalf("expected panel ActionFn/ActionExprFn to compile, got: %v", err)
	}
	pickCur := compiled.Definition.Panel.Actions["pick_cur"]
	if pickCur.Name != `"pick"` || pickCur.Permission != "contributor" || pickCur.Arguments != `{"index": state.selected}` {
		t.Fatalf("unexpected pick_cur action: %+v", pickCur)
	}
	toggle := compiled.Definition.Panel.Actions["toggle_or_pick"]
	if toggle.Confirmation != "Confirm?" || toggle.Name != `state.ready ? "go" : "pick"` {
		t.Fatalf("unexpected toggle_or_pick action: %+v", toggle)
	}
	noop := compiled.Definition.Panel.Actions["noop"]
	if noop.Name != `"go"` || noop.Arguments != "" {
		t.Fatalf("unexpected noop action: %+v", noop)
	}

	// Wrong return types must fail compilation.
	bad := NewGame().StateStruct(panelActionTestState{Selected: 0, Ready: true})
	bad.Action("go").ResetToInitial()
	bad.Panel().ActionFn("bad_args", "go", panelBadInt)
	if _, err := bad.Compile(); err == nil {
		t.Fatalf("expected error when ActionFn argsFn returns non-map")
	}

	badName := NewGame().StateStruct(panelActionTestState{Selected: 0, Ready: true})
	badName.Action("go").ResetToInitial()
	badName.Panel().ActionExprFn("bad_name", panelBadInt, nil)
	if _, err := badName.Compile(); err == nil {
		t.Fatalf("expected error when ActionExprFn nameFn returns non-string")
	}

	nilName := NewGame().StateStruct(panelActionTestState{Selected: 0, Ready: true})
	nilName.Action("go").ResetToInitial()
	nilName.Panel().ActionExprFn("nil_name", nil, nil)
	if _, err := nilName.Compile(); err == nil {
		t.Fatalf("expected error when ActionExprFn nameFn is nil")
	}
}
