package gamesdk

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"reflect"
	"sort"
	"strings"
)

// Binding is a named CEL expression used in derived values and transition bindings.
type Binding struct {
	Name string `json:"name"`
	Expr string `json:"expr"`
	fn   any
}

// FunctionDefinition is a reusable, ordered CEL helper function.
type FunctionDefinition struct {
	Name       string   `json:"-"`
	Parameters []string `json:"parameters"`
	Expr       string   `json:"expr"`
	fn         any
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
	Parameters  map[string]string     `json:"parameters,omitempty"`
	Actions     map[string]ViewAction `json:"actions,omitempty"`
	paramOrder  []string
	actionOrder []string
}

// MarshalJSON preserves panel parameter and action declaration order in game.json.
func (p PanelDefinition) MarshalJSON() ([]byte, error) {
	var buf bytes.Buffer
	buf.WriteByte('{')
	wrote := false
	if len(p.Parameters) > 0 {
		buf.WriteString(`"parameters":{`)
		keys := p.paramOrder
		if len(keys) != len(p.Parameters) {
			keys = make([]string, 0, len(p.Parameters))
			for k := range p.Parameters {
				keys = append(keys, k)
			}
			sort.Strings(keys)
		}
		for i, k := range keys {
			if i > 0 {
				buf.WriteByte(',')
			}
			kb, err := json.Marshal(k)
			if err != nil {
				return nil, err
			}
			vb, err := json.Marshal(p.Parameters[k])
			if err != nil {
				return nil, err
			}
			buf.Write(kb)
			buf.WriteByte(':')
			buf.Write(vb)
		}
		buf.WriteByte('}')
		wrote = true
	}
	if len(p.Actions) > 0 {
		if wrote {
			buf.WriteByte(',')
		}
		buf.WriteString(`"actions":{`)
		keys := p.actionOrder
		if len(keys) != len(p.Actions) {
			keys = make([]string, 0, len(p.Actions))
			for k := range p.Actions {
				keys = append(keys, k)
			}
			sort.Strings(keys)
		}
		for i, k := range keys {
			if i > 0 {
				buf.WriteByte(',')
			}
			kb, err := json.Marshal(k)
			if err != nil {
				return nil, err
			}
			vb, err := json.Marshal(p.Actions[k])
			if err != nil {
				return nil, err
			}
			buf.Write(kb)
			buf.WriteByte(':')
			buf.Write(vb)
		}
		buf.WriteByte('}')
	}
	buf.WriteByte('}')
	return buf.Bytes(), nil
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
	Headless       bool                            `json:"headless,omitempty"`
	LocalPreview   bool                            `json:"local_preview,omitempty"`
	CanvasAPI      *CanvasAPIDefinition            `json:"canvas_api,omitempty"`
	Keyboard        *KeyboardDefinition             `json:"keyboard,omitempty"`
	Instructions    string                          `json:"instructions,omitempty"`
	BootstrapAction string                          `json:"bootstrap_action,omitempty"`
	ModelState      *string                         `json:"model_state,omitempty"`
	Initial        map[string]any                  `json:"initial"`
	StateSchema    Schema                          `json:"state_schema"`
	Constants      map[string]any                  `json:"constants,omitempty"`
	Functions      orderedFunctions                `json:"functions,omitempty"`
	Derived        []Binding                       `json:"derived,omitempty"`
	Invariants     []string                        `json:"invariants,omitempty"`
	Transitions    map[string]TransitionDefinition `json:"transitions"`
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

type invariantEntry struct {
	expr string
	fn   any
}

// ActionBuilder configures a single game transition/action on a GameBuilder.
type ActionBuilder struct {
	name            string
	actor           string
	permission      string
	description     string
	available       string
	availableFn     any
	paramsType      reflect.Type
	paramOrder           []string
	paramSchemas         map[string]Schema
	paramRequired        []string
	paramsSchemaOverride Schema
	guard           string
	guardFn         any
	bindings        []Binding
	result          string
	resultFn        any
	patchUpdates    map[string]string
	canvasEffects   *string
	canvasEffectsFn any
	triggering      *bool
	preview         bool
	onError         *GameErrorRecovery
	onErrorGuardFn  any
	onErrorResultFn any
	errs            []error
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
	a.availableFn = nil
	return a
}

// AvailableFn sets a Go function transpiled to the action's `available` CEL expression.
func (a *ActionBuilder) AvailableFn(fn any) *ActionBuilder {
	a.availableFn = fn
	a.available = ""
	return a
}

// ParamsStruct derives this action's parameter JSON Schema from a Go struct type
// and enables deep static type checking & Go-to-CEL transpilation for `action`.
func (a *ActionBuilder) ParamsStruct(sample any) *ActionBuilder {
	t := reflect.TypeOf(sample)
	if t == nil {
		a.errs = append(a.errs, fmt.Errorf("action %q: ParamsStruct sample cannot be nil", a.name))
		return a
	}
	if t.Kind() == reflect.Pointer {
		t = t.Elem()
	}
	if t.Kind() != reflect.Struct {
		a.errs = append(a.errs, fmt.Errorf("action %q: ParamsStruct expects a struct, got %s", a.name, t.Kind()))
		return a
	}
	a.paramsType = t
	for i := 0; i < t.NumField(); i++ {
		f := t.Field(i)
		if !f.IsExported() {
			continue
		}
		jName, inc := jsonFieldName(f)
		if !inc {
			continue
		}
		fSchema, err := schemaFromType(f.Type, f.Tag.Get("schema"), map[reflect.Type]bool{})
		if err != nil {
			a.errs = append(a.errs, fmt.Errorf("action %q: param %s: %w", a.name, f.Name, err))
			continue
		}
		opts := parseTagOptions(f.Tag.Get("schema"))
		a.Param(jName, fSchema, opts["optional"] != "true")
	}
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

// ParametersSchema overrides the emitted JSON `parameters` schema for this action
// while keeping ParamsStruct intact for typed Go transpilation and action.<field> checking.
func (a *ActionBuilder) ParametersSchema(schema Schema) *ActionBuilder {
	a.paramsSchemaOverride = schema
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
	a.guardFn = nil
	return a
}

// GuardFn sets a Go function transpiled to the action's boolean CEL guard expression.
func (a *ActionBuilder) GuardFn(fn any) *ActionBuilder {
	a.guardFn = fn
	a.guard = ""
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
	a.resultFn = nil
	a.patchUpdates = nil
	return a
}

// ResultFn sets a Go function transpiled to the action's transition bindings and result expression.
func (a *ActionBuilder) ResultFn(fn any) *ActionBuilder {
	a.resultFn = fn
	a.result = ""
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
	a.resultFn = nil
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
	a.canvasEffectsFn = nil
	return a
}

// CanvasEffectsFn sets a Go function transpiled to the action's `canvas_effects` CEL expression.
func (a *ActionBuilder) CanvasEffectsFn(fn any) *ActionBuilder {
	a.canvasEffectsFn = fn
	a.canvasEffects = nil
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
	a.onErrorGuardFn = nil
	a.onErrorResultFn = nil
	return a
}

// OnErrorFn configures server-side recovery using Go functions transpiled to CEL.
func (a *ActionBuilder) OnErrorFn(guardFn, resultFn any) *ActionBuilder {
	a.onErrorGuardFn = guardFn
	a.onErrorResultFn = resultFn
	a.onError = nil
	return a
}

// GameBuilder is a fluent builder for defining Narratron v2 games in Go and compiling
// them into validated game.json packages.
type GameBuilder struct {
	headless       bool
	localPreview   bool
	canvasAPI      *CanvasAPIDefinition
	keyboard        *KeyboardDefinition
	instructions    string
	bootstrapAction string
	modelState      *string
	modelStateFn   any
	stateType           reflect.Type
	constantsType       reflect.Type
	derivedType         reflect.Type
	stateVars           []stateVar
	stateIndex          map[string]int
	stateSchemaOverride Schema
	constants      map[string]any
	functions      []FunctionDefinition
	functionIndex  map[string]int
	derived        []Binding
	invariants     []invariantEntry
	actionOrder    []string
	actions        map[string]*ActionBuilder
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

// BootstrapAction designates a zero-argument narratron transition executed
// automatically once at session startup before Turn 1.
func (g *GameBuilder) BootstrapAction(name string) *GameBuilder {
	g.bootstrapAction = name
	return g
}

// ModelState sets the optional CEL projection expression sent to story modules.
func (g *GameBuilder) ModelState(expr string) *GameBuilder {
	e := expr
	g.modelState = &e
	g.modelStateFn = nil
	return g
}

// ModelStateFn sets a Go function transpiled to the `model_state` CEL projection.
func (g *GameBuilder) ModelStateFn(fn any) *GameBuilder {
	g.modelStateFn = fn
	g.modelState = nil
	return g
}

// CanvasAPI enables the version-1 canvas API with the listed effect operations.
func (g *GameBuilder) CanvasAPI(effects ...string) *GameBuilder {
	copied := make([]string, len(effects))
	copy(copied, effects)
	g.canvasAPI = &CanvasAPIDefinition{
		Version: 1,
		Effects: copied,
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

// StateSchema overrides the emitted JSON `state_schema` while keeping StateStruct intact
// for typed Go transpilation and CEL field checking.
func (g *GameBuilder) StateSchema(schema Schema) *GameBuilder {
	g.stateSchemaOverride = schema
	return g
}

// StateStruct defines all state variables (both initial values and state_schema) from a Go struct,
// enabling deep cel-go static type checking via ext.NativeTypes and Go-to-CEL transpilation.
func (g *GameBuilder) StateStruct(initial any) *GameBuilder {
	rv := reflect.ValueOf(initial)
	if !rv.IsValid() {
		g.errs = append(g.errs, fmt.Errorf("StateStruct: initial value cannot be nil"))
		return g
	}
	for rv.Kind() == reflect.Pointer {
		if rv.IsNil() {
			g.errs = append(g.errs, fmt.Errorf("StateStruct: initial pointer cannot be nil"))
			return g
		}
		rv = rv.Elem()
	}
	if rv.Kind() != reflect.Struct {
		g.errs = append(g.errs, fmt.Errorf("StateStruct: expected struct, got %s", rv.Kind()))
		return g
	}
	t := rv.Type()
	g.stateType = t
	for i := 0; i < t.NumField(); i++ {
		f := t.Field(i)
		if !f.IsExported() {
			continue
		}
		jName, inc := jsonFieldName(f)
		if !inc {
			continue
		}
		fSchema, err := schemaFromType(f.Type, f.Tag.Get("schema"), map[reflect.Type]bool{})
		if err != nil {
			g.errs = append(g.errs, fmt.Errorf("StateStruct field %s: %w", f.Name, err))
			continue
		}
		val, err := normalizeGoValue(rv.Field(i))
		if err != nil {
			g.errs = append(g.errs, fmt.Errorf("StateStruct field %s value: %w", f.Name, err))
			continue
		}
		g.StateField(jName, val, fSchema)
	}
	return g
}

// ConstantsStruct defines immutable constants from a Go struct, enabling deep cel-go
// static type checking via ext.NativeTypes and Go-to-CEL transpilation.
func (g *GameBuilder) ConstantsStruct(constants any) *GameBuilder {
	rv := reflect.ValueOf(constants)
	if !rv.IsValid() {
		g.errs = append(g.errs, fmt.Errorf("ConstantsStruct: value cannot be nil"))
		return g
	}
	for rv.Kind() == reflect.Pointer {
		if rv.IsNil() {
			g.errs = append(g.errs, fmt.Errorf("ConstantsStruct: pointer cannot be nil"))
			return g
		}
		rv = rv.Elem()
	}
	if rv.Kind() != reflect.Struct {
		g.errs = append(g.errs, fmt.Errorf("ConstantsStruct: expected struct, got %s", rv.Kind()))
		return g
	}
	t := rv.Type()
	g.constantsType = t
	for i := 0; i < t.NumField(); i++ {
		f := t.Field(i)
		if !f.IsExported() {
			continue
		}
		jName, inc := jsonFieldName(f)
		if !inc {
			continue
		}
		val, err := normalizeGoValue(rv.Field(i))
		if err != nil {
			g.errs = append(g.errs, fmt.Errorf("ConstantsStruct field %s value: %w", f.Name, err))
			continue
		}
		g.Const(jName, val)
	}
	return g
}

// DerivedStruct registers a Go struct type representing derived bindings so transpiled
// Go functions can accept a typed Derived parameter (e.g., d.AvailableCells -> availableCells).
func (g *GameBuilder) DerivedStruct(sample any) *GameBuilder {
	t := reflect.TypeOf(sample)
	if t == nil {
		g.errs = append(g.errs, fmt.Errorf("DerivedStruct: sample cannot be nil"))
		return g
	}
	if t.Kind() == reflect.Pointer {
		t = t.Elem()
	}
	if t.Kind() != reflect.Struct {
		g.errs = append(g.errs, fmt.Errorf("DerivedStruct: expected struct, got %s", t.Kind()))
		return g
	}
	g.derivedType = t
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
	return g.Const(name, Range(n))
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

// FunctionFn registers a Go helper function to be transpiled to an ordered CEL function.
// Parameters of the game's Constants struct type or gamesdk.User are automatically bound
// to CEL's implicit `constants`/`user` variables and stripped from the CEL parameter list.
func (g *GameBuilder) FunctionFn(name string, fn any) *GameBuilder {
	if _, exists := g.functionIndex[name]; exists {
		g.errs = append(g.errs, fmt.Errorf("duplicate function %q", name))
		return g
	}
	g.functionIndex[name] = len(g.functions)
	g.functions = append(g.functions, FunctionDefinition{
		Name: name,
		fn:   fn,
	})
	return g
}

// Derived registers an ordered derived CEL binding evaluated from state, initial, and constants.
func (g *GameBuilder) Derived(name, expr string) *GameBuilder {
	g.derived = append(g.derived, Binding{Name: name, Expr: expr})
	return g
}

// DerivedFn registers an ordered derived binding transpiled from a Go function.
func (g *GameBuilder) DerivedFn(name string, fn any) *GameBuilder {
	g.derived = append(g.derived, Binding{Name: name, fn: fn})
	return g
}

// Invariant registers a CEL boolean invariant checked against every committed state.
func (g *GameBuilder) Invariant(expr string) *GameBuilder {
	g.invariants = append(g.invariants, invariantEntry{expr: expr})
	return g
}

// InvariantFn registers a boolean invariant transpiled from a Go function.
func (g *GameBuilder) InvariantFn(fn any) *GameBuilder {
	g.invariants = append(g.invariants, invariantEntry{fn: fn})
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

// Headless marks the game as a backend-only state machine with no UI panel or canvas scene.
func (g *GameBuilder) Headless() *GameBuilder {
	g.headless = true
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
