package gamesdk

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"
)

// Lit formats a Go literal (string, int, bool, nil, slice, map) as a valid CEL literal expression.
// This eliminates manual double-quoting such as `'"Add one"'` in view props and actions.
func Lit(v any) string {
	b, err := json.Marshal(v)
	if err != nil {
		panic(fmt.Sprintf("gamesdk.Lit: unsupported value %T: %v", v, err))
	}
	return string(b)
}

// ActionArgs builds a deterministic CEL map literal from argument name -> CEL expression pairs.
// For example: ActionArgs(map[string]string{"index": "0"}) returns `{"index": 0}`.
func ActionArgs(args map[string]string) string {
	if len(args) == 0 {
		return "{}"
	}
	keys := make([]string, 0, len(args))
	for k := range args {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	parts := make([]string, len(keys))
	for i, k := range keys {
		keyJSON, _ := json.Marshal(k)
		parts[i] = fmt.Sprintf("%s: %s", string(keyJSON), args[k])
	}
	return "{" + strings.Join(parts, ", ") + "}"
}

// ViewAction represents a CEL-evaluated action attached to a view button, form, panel, or shortcut.
type ViewAction struct {
	Name         string `json:"name"`
	Arguments    string `json:"arguments,omitempty"`
	Confirmation string `json:"confirmation,omitempty"`
	Permission   string `json:"permission,omitempty"`
}

// ViewActionOpt configures optional fields on a ViewAction.
type ViewActionOpt func(*ViewAction)

// WithConfirmation sets confirmation dialog text on a ViewAction.
func WithConfirmation(text string) ViewActionOpt {
	return func(a *ViewAction) { a.Confirmation = text }
}

// WithActionPermission sets "orator" or "contributor" permission on a ViewAction.
func WithActionPermission(perm string) ViewActionOpt {
	return func(a *ViewAction) { a.Permission = perm }
}

// NewViewAction constructs a ViewAction with a literal action name and CEL arguments expression.
// If argsExpr is empty, the arguments field is omitted (Narratron defaults it to "{}").
func NewViewAction(actionName string, argsExpr string, opts ...ViewActionOpt) ViewAction {
	va := ViewAction{
		Name:      Lit(actionName),
		Arguments: strings.TrimSpace(argsExpr),
	}
	for _, opt := range opts {
		opt(&va)
	}
	return va
}

// ViewNode represents a structured view or rendered_canvas node.
type ViewNode struct {
	Kind     string            `json:"kind"`
	Props    map[string]string `json:"props,omitempty"`
	Repeat   *string           `json:"repeat,omitempty"`
	Binding  string            `json:"binding,omitempty"`
	Children []ViewNode        `json:"children,omitempty"`
	Action   *ViewAction       `json:"action,omitempty"`
}

// Node creates a ViewNode of the given kind.
func Node(kind string, children ...ViewNode) ViewNode {
	return ViewNode{
		Kind:     kind,
		Children: children,
	}
}

// Column creates a "column" layout ViewNode.
func Column(children ...ViewNode) ViewNode { return Node("column", children...) }

// Row creates a "row" layout ViewNode.
func Row(children ...ViewNode) ViewNode { return Node("row", children...) }

// Grid creates a "grid" layout ViewNode with a CEL columns expression.
func Grid(columnsExpr string, children ...ViewNode) ViewNode {
	return Node("grid", children...).Prop("columns", columnsExpr)
}

// Tabs creates a "tabs" ViewNode.
func Tabs(children ...ViewNode) ViewNode { return Node("tabs", children...) }

// Text creates a "text" ViewNode with a CEL text expression.
func Text(textExpr string) ViewNode { return Node("text").Prop("text", textExpr) }

// Button creates a "button" ViewNode with a CEL text expression.
func Button(textExpr string) ViewNode { return Node("button").Prop("text", textExpr) }

// Form creates a "form" ViewNode.
func Form(children ...ViewNode) ViewNode { return Node("form", children...) }

// Input creates an "input" ViewNode with a literal field name.
func Input(name string) ViewNode { return Node("input").Prop("name", Lit(name)) }

// SVG creates an "svg" ViewNode.
func SVG(viewBox string, children ...ViewNode) ViewNode {
	n := Node("svg", children...)
	if viewBox != "" {
		n = n.Prop("viewBox", Lit(viewBox))
	}
	return n
}

// Image creates an "image" SVG ViewNode referencing a relative .svg asset in game/.
func Image(src string) ViewNode { return Node("image").Prop("src", Lit(src)) }

// Prop sets a single CEL-valued prop on the ViewNode and returns the updated node.
func (n ViewNode) Prop(key, expr string) ViewNode {
	if n.Props == nil {
		n.Props = make(map[string]string)
	}
	n.Props[key] = expr
	return n
}

// Props merges multiple CEL-valued props into the ViewNode and returns the updated node.
func (n ViewNode) PropsMap(props map[string]string) ViewNode {
	if n.Props == nil {
		n.Props = make(map[string]string, len(props))
	}
	for k, v := range props {
		n.Props[k] = v
	}
	return n
}

// Repeat sets the CEL repeat expression and optional loop binding name (default "item").
func (n ViewNode) RepeatOver(expr string, binding ...string) ViewNode {
	e := expr
	n.Repeat = &e
	if len(binding) > 0 && binding[0] != "" {
		n.Binding = binding[0]
	}
	return n
}

// OnAction attaches a ViewAction to the ViewNode.
func (n ViewNode) OnAction(action ViewAction) ViewNode {
	a := action
	n.Action = &a
	return n
}

// WithChildren appends child nodes to the ViewNode.
func (n ViewNode) WithChildren(children ...ViewNode) ViewNode {
	n.Children = append(n.Children, children...)
	return n
}

type panelActionFn struct {
	literalName string
	hasNameFn   bool
	nameFn      any
	argsFn      any
	opts        []ViewActionOpt
}

// PanelBuilder configures an authored game/panel.html presentation.
type PanelBuilder struct {
	paramOrder  []string
	parameters  map[string]string
	paramFns    map[string]any
	actionOrder []string
	actions     map[string]ViewAction
	actionFns   map[string]panelActionFn
}

func newPanelBuilder() *PanelBuilder {
	return &PanelBuilder{
		parameters: make(map[string]string),
		paramFns:   make(map[string]any),
		actions:    make(map[string]ViewAction),
		actionFns:  make(map[string]panelActionFn),
	}
}

func (p *PanelBuilder) recordParamOrder(name string) {
	if _, ok := p.parameters[name]; !ok {
		if _, ok2 := p.paramFns[name]; !ok2 {
			p.paramOrder = append(p.paramOrder, name)
		}
	}
}

func (p *PanelBuilder) recordActionOrder(id string) {
	if _, ok := p.actions[id]; !ok {
		if _, ok2 := p.actionFns[id]; !ok2 {
			p.actionOrder = append(p.actionOrder, id)
		}
	}
}

// Param registers a CEL expression exposed to panel.html via data-panel-* bindings.
func (p *PanelBuilder) Param(name, expr string) *PanelBuilder {
	p.recordParamOrder(name)
	p.parameters[name] = expr
	delete(p.paramFns, name)
	return p
}

// ParamFn registers a Go function whose body is transpiled to a CEL expression
// exposed to panel.html via data-panel-* bindings.
func (p *PanelBuilder) ParamFn(name string, fn any) *PanelBuilder {
	p.recordParamOrder(name)
	p.paramFns[name] = fn
	delete(p.parameters, name)
	return p
}

// Action registers a named action exposed to panel.html via data-panel-action="<id>".
func (p *PanelBuilder) Action(id string, actionName string, argsExpr string, opts ...ViewActionOpt) *PanelBuilder {
	p.recordActionOrder(id)
	p.actions[id] = NewViewAction(actionName, argsExpr, opts...)
	delete(p.actionFns, id)
	return p
}

// ActionExpr registers a named panel action with raw CEL expressions for both name and arguments.
func (p *PanelBuilder) ActionExpr(id string, nameExpr string, argsExpr string, opts ...ViewActionOpt) *PanelBuilder {
	p.recordActionOrder(id)
	if strings.TrimSpace(argsExpr) == "" {
		argsExpr = "{}"
	}
	va := ViewAction{Name: nameExpr, Arguments: argsExpr}
	for _, opt := range opts {
		opt(&va)
	}
	p.actions[id] = va
	delete(p.actionFns, id)
	return p
}

// ActionFn registers a named panel action with a literal transition name and a Go function
// transpiled to a CEL map expression for arguments (or nil for no arguments).
func (p *PanelBuilder) ActionFn(id string, actionName string, argsFn any, opts ...ViewActionOpt) *PanelBuilder {
	p.recordActionOrder(id)
	p.actionFns[id] = panelActionFn{
		literalName: actionName,
		argsFn:      argsFn,
		opts:        append([]ViewActionOpt(nil), opts...),
	}
	delete(p.actions, id)
	return p
}

// ActionExprFn registers a named panel action with Go functions transpiled to CEL expressions
// for the transition name (string) and optional arguments (map, or nil for no arguments).
func (p *PanelBuilder) ActionExprFn(id string, nameFn any, argsFn any, opts ...ViewActionOpt) *PanelBuilder {
	p.recordActionOrder(id)
	p.actionFns[id] = panelActionFn{
		hasNameFn: true,
		nameFn:    nameFn,
		argsFn:    argsFn,
		opts:      append([]ViewActionOpt(nil), opts...),
	}
	delete(p.actions, id)
	return p
}

// KeyboardBinding configures a single keyboard shortcut for canvas_api games.
type KeyboardBinding struct {
	ID      string     `json:"id"`
	Key     string     `json:"key"`
	Label   string     `json:"label"`
	Enabled string     `json:"enabled,omitempty"`
	Action  ViewAction `json:"action"`
}

// KeyboardDefinition configures keyboard shortcuts for canvas_api games.
type KeyboardDefinition struct {
	Enabled  string            `json:"enabled,omitempty"`
	Bindings []KeyboardBinding `json:"bindings"`
}
