package gamesdk

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"strings"
)

// Binding is a named CEL expression used in derived values and transition bindings.
type Binding struct {
	Name string `json:"name"`
	Expr string `json:"expr"`
}

// FunctionDefinition is a reusable, ordered CEL helper function.
type FunctionDefinition struct {
	Name       string   `json:"-"`
	Parameters []string `json:"parameters"`
	Expr       string   `json:"expr"`
}

type orderedFunctions []FunctionDefinition

// MarshalJSON preserves declaration order so Narratron compiles functions sequentially.
func (f orderedFunctions) MarshalJSON() ([]byte, error) {
	var buf bytes.Buffer
	buf.WriteByte('{')
	for i, fn := range f {
		if i > 0 {
			buf.WriteByte(',')
		}
		keyBytes, err := json.Marshal(fn.Name)
		if err != nil {
			return nil, err
		}
		valBytes, err := json.Marshal(struct {
			Parameters []string `json:"parameters"`
			Expr       string   `json:"expr"`
		}{
			Parameters: fn.Parameters,
			Expr:       fn.Expr,
		})
		if err != nil {
			return nil, err
		}
		buf.Write(keyBytes)
		buf.WriteByte(':')
		buf.Write(valBytes)
	}
	buf.WriteByte('}')
	return buf.Bytes(), nil
}

// GameErrorRecovery defines optional on_error recovery for a transition.
type GameErrorRecovery struct {
	Guard  string `json:"guard,omitempty"`
	Result string `json:"result"`
}

// CanvasAPIDefinition declares canvas_api capabilities.
type CanvasAPIDefinition struct {
	Version int      `json:"version"`
	Effects []string `json:"effects"`
}

// PanelDefinition is the JSON representation of an authored panel.html contract.
type PanelDefinition struct {
	Parameters map[string]string     `json:"parameters,omitempty"`
	Actions    map[string]ViewAction `json:"actions,omitempty"`
}

// TransitionDefinition is the JSON representation of a game transition/action.
type TransitionDefinition struct {
	Actor         string             `json:"actor,omitempty"`
	Permission    string             `json:"permission,omitempty"`
	Description   string             `json:"description,omitempty"`
	Available     string             `json:"available,omitempty"`
	Parameters    Schema             `json:"parameters"`
	Guard         string             `json:"guard,omitempty"`
	Bindings      []Binding          `json:"bindings,omitempty"`
	Result        string             `json:"result"`
	CanvasEffects *string            `json:"canvas_effects,omitempty"`
	Triggering    *bool              `json:"triggering,omitempty"`
	Preview       bool               `json:"preview,omitempty"`
	OnError       *GameErrorRecovery `json:"on_error,omitempty"`
}

// GameDefinition is the compiled, validated Narratron v2 game declaration.
type GameDefinition struct {
	Version        int                             `json:"version"`
	LocalPreview   bool                            `json:"local_preview,omitempty"`
	CanvasAPI      *CanvasAPIDefinition            `json:"canvas_api,omitempty"`
	Keyboard       *KeyboardDefinition             `json:"keyboard,omitempty"`
	Instructions   string                          `json:"instructions,omitempty"`
	ModelState     *string                         `json:"model_state,omitempty"`
	Initial        map[string]any                  `json:"initial"`
	StateSchema    Schema                          `json:"state_schema"`
	Constants      map[string]any                  `json:"constants,omitempty"`
	Functions      orderedFunctions                `json:"functions,omitempty"`
	Derived        []Binding                       `json:"derived,omitempty"`
	Invariants     []string                        `json:"invariants,omitempty"`
	Transitions    map[string]TransitionDefinition `json:"transitions"`
	View           *ViewNode                       `json:"view,omitempty"`
	Panel          *PanelDefinition                `json:"panel,omitempty"`
	RenderedCanvas *ViewNode                       `json:"rendered_canvas,omitempty"`
}

// CompiledGame holds a validated GameDefinition and its serialized JSON output.
type CompiledGame struct {
	Definition GameDefinition
	JSON       []byte
}

// PrettyJSON returns an indented JSON representation of the compiled game.
func (c *CompiledGame) PrettyJSON() ([]byte, error) {
	var buf bytes.Buffer
	if err := json.Indent(&buf, c.JSON, "", "  "); err != nil {
		return nil, err
	}
	buf.WriteByte('\n')
	return buf.Bytes(), nil
}

type stateVar struct {
	name    string
	initial any
	schema  Schema
}

// ActionBuilder configures a single game transition/action on a GameBuilder.
type ActionBuilder struct {
	name          string
	actor         string
	permission    string
	description   string
	available     string
	paramOrder    []string
	paramSchemas  map[string]Schema
	paramRequired []string
	guard         string
	bindings      []Binding
	result        string
	patchUpdates  map[string]string
	canvasEffects *string
	triggering    *bool
	preview       bool
	onError       *GameErrorRecovery
	errs          []error
}

// Actor sets the transition actor: "player" (default), "contributor", or "narratron".
func (a *ActionBuilder) Actor(actor string) *ActionBuilder {
	a.actor = actor
	return a
}

// Permission sets the transition permission: "orator" (default) or "contributor".
func (a *ActionBuilder) Permission(perm string) *ActionBuilder {
	a.permission = perm
	return a
}

// Description sets the human/model-facing description for this action.
func (a *ActionBuilder) Description(desc string) *ActionBuilder {
	a.description = desc
	return a
}

// Available sets the state-only CEL expression controlling whether Narratron sees this action.
func (a *ActionBuilder) Available(expr string) *ActionBuilder {
	a.available = expr
	return a
}

// Param adds a typed parameter to this action's JSON Schema.
func (a *ActionBuilder) Param(name string, schema Schema, required bool) *ActionBuilder {
	if _, exists := a.paramSchemas[name]; exists {
		a.errs = append(a.errs, fmt.Errorf("action %q: duplicate parameter %q", a.name, name))
		return a
	}
	a.paramOrder = append(a.paramOrder, name)
	a.paramSchemas[name] = schema
	if required {
		a.paramRequired = append(a.paramRequired, name)
	}
	return a
}

// ParamInt adds a required integer parameter to this action.
func (a *ActionBuilder) ParamInt(name string, opts ...IntOpt) *ActionBuilder {
	return a.Param(name, IntSchema(opts...), true)
}

// ParamString adds a required string parameter to this action.
func (a *ActionBuilder) ParamString(name string, opts ...StringOpt) *ActionBuilder {
	return a.Param(name, StringSchema(opts...), true)
}

// ParamBool adds a required boolean parameter to this action.
func (a *ActionBuilder) ParamBool(name string) *ActionBuilder {
	return a.Param(name, BoolSchema(), true)
}

// Guard sets the CEL boolean guard expression for this action.
func (a *ActionBuilder) Guard(expr string) *ActionBuilder {
	a.guard = expr
	return a
}

// Bind appends an ordered local CEL binding evaluated before the result expression.
func (a *ActionBuilder) Bind(name, expr string) *ActionBuilder {
	a.bindings = append(a.bindings, Binding{Name: name, Expr: expr})
	return a
}

// Result sets the raw CEL expression returning the complete next state map.
func (a *ActionBuilder) Result(expr string) *ActionBuilder {
	a.result = expr
	a.patchUpdates = nil
	return a
}

// PatchResult generates a complete next-state CEL map literal that copies all declared
// state variables (`"field": state.field`) and overrides only the fields in updates.
func (a *ActionBuilder) PatchResult(updates map[string]string) *ActionBuilder {
	copied := make(map[string]string, len(updates))
	for k, v := range updates {
		copied[k] = v
	}
	a.patchUpdates = copied
	a.result = ""
	return a
}

// ResetToInitial sets the transition result to the declared initial state (`initial`).
func (a *ActionBuilder) ResetToInitial() *ActionBuilder {
	return a.Result("initial")
}

// CanvasEffects sets the CEL expression returning canvas effect commands (requires CanvasAPI).
func (a *ActionBuilder) CanvasEffects(expr string) *ActionBuilder {
	e := expr
	a.canvasEffects = &e
	return a
}

// Triggering controls whether a committed player/contributor action notifies Narratron.
func (a *ActionBuilder) Triggering(v bool) *ActionBuilder {
	b := v
	a.triggering = &b
	return a
}

// Preview enables browser preview before submitting this triggering transition.
func (a *ActionBuilder) Preview(v bool) *ActionBuilder {
	a.preview = v
	return a
}

// OnError configures server-side recovery expressions for this action.
func (a *ActionBuilder) OnError(guard, result string) *ActionBuilder {
	a.onError = &GameErrorRecovery{Guard: guard, Result: result}
	return a
}

// GameBuilder is a fluent builder for defining Narratron v2 games in Go and compiling
// them into validated game.json packages.
type GameBuilder struct {
	localPreview   bool
	canvasAPI      *CanvasAPIDefinition
	keyboard       *KeyboardDefinition
	instructions   string
	modelState     *string
	stateVars      []stateVar
	stateIndex     map[string]int
	constants      map[string]any
	functions      []FunctionDefinition
	functionIndex  map[string]int
	derived        []Binding
	invariants     []string
	actionOrder    []string
	actions        map[string]*ActionBuilder
	view           *ViewNode
	panel          *PanelBuilder
	renderedCanvas *ViewNode
	errs           []error
}

// NewGame creates a new Narratron v2 GameBuilder.
func NewGame() *GameBuilder {
	return &GameBuilder{
		stateIndex:    make(map[string]int),
		constants:     make(map[string]any),
		functionIndex: make(map[string]int),
		actions:       make(map[string]*ActionBuilder),
	}
}

// LocalPreview enables or disables browser-side local preview export.
func (g *GameBuilder) LocalPreview(enabled bool) *GameBuilder {
	g.localPreview = enabled
	return g
}

// Instructions sets the Narratron game controller / live-agent instructions.
func (g *GameBuilder) Instructions(text string) *GameBuilder {
	g.instructions = text
	return g
}

// ModelState sets the optional CEL projection expression sent to story modules.
func (g *GameBuilder) ModelState(expr string) *GameBuilder {
	e := expr
	g.modelState = &e
	return g
}

// CanvasAPI enables the version-1 canvas API with the listed effect operations.
func (g *GameBuilder) CanvasAPI(effects ...string) *GameBuilder {
	g.canvasAPI = &CanvasAPIDefinition{
		Version: 1,
		Effects: append([]string(nil), effects...),
	}
	return g
}

// Keyboard configures canvas keyboard shortcuts (requires CanvasAPI).
func (g *GameBuilder) Keyboard(enabled string, bindings ...KeyboardBinding) *GameBuilder {
	g.keyboard = &KeyboardDefinition{
		Enabled:  enabled,
		Bindings: append([]KeyboardBinding(nil), bindings...),
	}
	return g
}

// StateField defines a state variable with its initial value and JSON Schema.
func (g *GameBuilder) StateField(name string, initial any, schema Schema) *GameBuilder {
	if _, exists := g.stateIndex[name]; exists {
		g.errs = append(g.errs, fmt.Errorf("duplicate state variable %q", name))
		return g
	}
	g.stateIndex[name] = len(g.stateVars)
	g.stateVars = append(g.stateVars, stateVar{name: name, initial: initial, schema: schema})
	return g
}

// StateInt defines an integer state variable.
func (g *GameBuilder) StateInt(name string, initial int, opts ...IntOpt) *GameBuilder {
	return g.StateField(name, initial, IntSchema(opts...))
}

// StateBool defines a boolean state variable.
func (g *GameBuilder) StateBool(name string, initial bool) *GameBuilder {
	return g.StateField(name, initial, BoolSchema())
}

// StateString defines a string state variable.
func (g *GameBuilder) StateString(name string, initial string, opts ...StringOpt) *GameBuilder {
	return g.StateField(name, initial, StringSchema(opts...))
}

// StateList defines an array state variable with the given element schema.
func (g *GameBuilder) StateList(name string, initial any, itemSchema Schema, opts ...ListOpt) *GameBuilder {
	return g.StateField(name, initial, ArraySchema(itemSchema, opts...))
}

// StateObject defines an object state variable with an explicit JSON Schema.
func (g *GameBuilder) StateObject(name string, initial any, schema Schema) *GameBuilder {
	return g.StateField(name, initial, schema)
}

// Const defines an immutable constant available as `constants.<name>` in CEL expressions.
func (g *GameBuilder) Const(name string, value any) *GameBuilder {
	if _, exists := g.constants[name]; exists {
		g.errs = append(g.errs, fmt.Errorf("duplicate constant %q", name))
		return g
	}
	g.constants[name] = value
	return g
}

// ConstRange defines a constant list `[0, 1, ..., n-1]` available as `constants.<name>`.
func (g *GameBuilder) ConstRange(name string, n int) *GameBuilder {
	if n < 0 {
		g.errs = append(g.errs, fmt.Errorf("constant range %q: length %d must be non-negative", name, n))
		return g
	}
	vals := make([]int, n)
	for i := 0; i < n; i++ {
		vals[i] = i
	}
	return g.Const(name, vals)
}

// Function registers an ordered reusable CEL helper function.
// Functions may call earlier functions, but not themselves or later functions.
func (g *GameBuilder) Function(name string, params []string, expr string) *GameBuilder {
	if _, exists := g.functionIndex[name]; exists {
		g.errs = append(g.errs, fmt.Errorf("duplicate function %q", name))
		return g
	}
	g.functionIndex[name] = len(g.functions)
	g.functions = append(g.functions, FunctionDefinition{
		Name:       name,
		Parameters: append([]string(nil), params...),
		Expr:       expr,
	})
	return g
}

// Derived registers an ordered derived CEL binding evaluated from state, initial, and constants.
func (g *GameBuilder) Derived(name, expr string) *GameBuilder {
	g.derived = append(g.derived, Binding{Name: name, Expr: expr})
	return g
}

// Invariant registers a CEL boolean invariant checked against every committed state.
func (g *GameBuilder) Invariant(expr string) *GameBuilder {
	g.invariants = append(g.invariants, expr)
	return g
}

// Action registers a new transition/action and returns its ActionBuilder.
func (g *GameBuilder) Action(name string) *ActionBuilder {
	if existing, exists := g.actions[name]; exists {
		g.errs = append(g.errs, fmt.Errorf("duplicate action %q", name))
		return existing
	}
	ab := &ActionBuilder{
		name:         name,
		paramSchemas: make(map[string]Schema),
	}
	g.actionOrder = append(g.actionOrder, name)
	g.actions[name] = ab
	return ab
}

// View sets the structured declarative view presentation.
func (g *GameBuilder) View(root ViewNode) *GameBuilder {
	n := root
	g.view = &n
	return g
}

// Panel initializes and returns the PanelBuilder for an authored game/panel.html presentation.
func (g *GameBuilder) Panel() *PanelBuilder {
	if g.panel == nil {
		g.panel = newPanelBuilder()
	}
	return g.panel
}

// RenderedCanvas sets the game-owned SVG canvas presentation.
func (g *GameBuilder) RenderedCanvas(root ViewNode) *GameBuilder {
	n := root
	g.renderedCanvas = &n
	return g
}

// BuildJSON compiles, validates, and returns compact game.json bytes.
func (g *GameBuilder) BuildJSON() ([]byte, error) {
	compiled, err := g.Compile()
	if err != nil {
		return nil, err
	}
	return compiled.JSON, nil
}

// BuildPrettyJSON compiles, validates, and returns indented game.json bytes.
func (g *GameBuilder) BuildPrettyJSON() ([]byte, error) {
	compiled, err := g.Compile()
	if err != nil {
		return nil, err
	}
	return compiled.PrettyJSON()
}

// WriteJSON compiles, validates, and writes compact game.json to path.
func (g *GameBuilder) WriteJSON(path string) error {
	data, err := g.BuildJSON()
	if err != nil {
		return err
	}
	return os.WriteFile(path, data, 0o644)
}

// WritePrettyJSON compiles, validates, and writes indented game.json to path.
func (g *GameBuilder) WritePrettyJSON(path string) error {
	data, err := g.BuildPrettyJSON()
	if err != nil {
		return err
	}
	return os.WriteFile(path, data, 0o644)
}

func (g *GameBuilder) buildPatchExpr(actionName string, updates map[string]string) (string, error) {
	for k := range updates {
		if _, ok := g.stateIndex[k]; !ok {
			return "", fmt.Errorf("action %q: PatchResult references unknown state variable %q", actionName, k)
		}
	}
	parts := make([]string, len(g.stateVars))
	for i, sv := range g.stateVars {
		keyJSON, _ := json.Marshal(sv.name)
		valExpr, updated := updates[sv.name]
		if !updated {
			valExpr = "state." + sv.name
		}
		parts[i] = fmt.Sprintf("%s: %s", string(keyJSON), valExpr)
	}
	return "{" + strings.Join(parts, ", ") + "}", nil
}

func (a *ActionBuilder) buildParamSchema() Schema {
	if len(a.paramOrder) == 0 {
		return EmptyObjectSchema()
	}
	props := make(map[string]any, len(a.paramOrder))
	for _, name := range a.paramOrder {
		props[name] = a.paramSchemas[name]
	}
	s := Schema{
		"type":                 "object",
		"properties":           props,
		"additionalProperties": false,
	}
	if len(a.paramRequired) > 0 {
		req := append([]string(nil), a.paramRequired...)
		sort.Strings(req)
		s["required"] = req
	}
	return s
}
