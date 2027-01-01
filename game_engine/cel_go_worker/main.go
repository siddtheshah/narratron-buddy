// CEL-Go game worker. Single request at a time; bounded package cache.
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"math"
	"math/big"
	"os"
	"runtime"
	"runtime/debug"
	"strconv"
	"strings"
	"time"

	"cel.dev/cel-go/cel"
	"cel.dev/cel-go/common/cost"
	"cel.dev/cel-go/common/operators"
	"cel.dev/cel-go/common/types"
	"cel.dev/cel-go/common/types/ref"
	"cel.dev/cel-go/common/types/traits"
)

const maxFrame = 4 * 1024 * 1024
const maxValue = 131072
const defaultCostLimit uint64 = 1_000_000
const maxCostLimit uint64 = 100_000_000
const goMemoryTarget = 64 * 1024 * 1024
const maxCachedPackages = 32

type binding struct{ Name, Expr string }
type function struct {
	Parameters []string
	Expr       string
}
type transition struct {
	Actor, Permission, Description, Available, Guard, Result string
	Parameters                                               map[string]interface{}
	Bindings                                                 []binding
	Triggering                                               bool
	OnError                                                  json.RawMessage `json:"on_error"`
	CanvasEffects                                            *string         `json:"canvas_effects"`
}

type canvasAPI struct {
	Version int
	Effects []string
}
type keyboardBinding struct {
	ID, Key, Label, Enabled string
	Action                  viewAction
}
type keyboard struct {
	Enabled  string
	Bindings []keyboardBinding
}
type viewAction struct {
	Name, Arguments, Confirmation string
	Permission                    *string
}
type view struct {
	Kind     string
	Props    map[string]string
	Repeat   *string
	Binding  string
	Children []view
	Action   *viewAction
}
type definition struct {
	Headless           bool `json:"headless"`
	Initial, Constants map[string]interface{}
	Functions          map[string]function
	Derived            []binding
	Invariants         []string
	ModelState         *string `json:"model_state"`
	Transitions        map[string]transition
	View               *view
	CanvasAPI          *canvasAPI `json:"canvas_api"`
	Keyboard           *keyboard
}
type rendered struct {
	Kind     string                 `json:"kind"`
	Props    map[string]interface{} `json:"props"`
	Children []rendered             `json:"children"`
	Action   interface{}            `json:"action"`
}
type step struct {
	Name      string
	Arguments map[string]interface{}
}
type request struct {
	Op, Source, Guard, Actor, Package, Username string
	Definition                                  definition
	Sources                                     map[string][]string
	Random                                      []string
	Assets                                      map[string]rendered
	State                                       map[string]interface{}
	Canvas                                      map[string]interface{}
	Steps                                       []step
	Context                                     map[string]interface{}
	TimeoutMS                                   int    `json:"timeout_ms"`
	CostLimit                                   uint64 `json:"cost_limit"`
}
type prepared struct {
	State            map[string]interface{}   `json:"state"`
	View             []rendered               `json:"view"`
	ModelState       interface{}              `json:"model_state"`
	Actions          map[string]interface{}   `json:"actions"`
	PlayerActions    map[string]interface{}   `json:"player_actions"`
	Candidates       []map[string]interface{} `json:"candidates"`
	SVGExpandedBytes int                      `json:"svg_expanded_bytes"`
	CanvasEffects    []interface{}            `json:"canvas_effects,omitempty"`
	Shortcuts        []map[string]interface{} `json:"shortcuts,omitempty"`
}
type metrics struct {
	OperationNS  int64  `json:"operation_ns"`
	ConversionNS int64  `json:"conversion_ns"`
	Evaluations  int    `json:"evaluations"`
	HelperCalls  int    `json:"helper_calls"`
	CacheHits    int    `json:"cache_hits"`
	Cost         uint64 `json:"cost"`
}
type response struct {
	Result  interface{} `json:"result"`
	Error   string      `json:"error"`
	Metrics metrics     `json:"metrics"`
}
type scope struct {
	values map[string]interface{}
	ids    map[string]int
}
type execution struct {
	ctx                     context.Context
	pkg                     *compiled
	cache                   map[string]ref.Val
	nextID, nodes, svgBytes int
	convertedBytes          int
	costLimit               uint64
	callCost                uint64
	exhausted               error
	stats                   metrics
	canvas                  map[string]interface{}
	username                string
}
type compiled struct {
	def          definition
	programs     map[string]cel.Program
	dependencies map[string][]string
	random       map[string]bool
	assets       map[string]rendered
	assetBytes   map[string]int
	active       *execution
}

type runtimeCostEstimator struct {
	pkg *compiled
}

func (r runtimeCostEstimator) CallCost(function, overloadID string, args []ref.Val, result ref.Val) *uint64 {
	var custom *uint64
	var c uint64 = 1
	switch function {
	case operators.Add:
		switch v := result.(type) {
		case types.String:
			c = cost.SafeAdd(1, uint64(len(v)+9)/10)
			custom = &c
		case types.Bytes:
			c = cost.SafeAdd(1, uint64(len(v)+9)/10)
			custom = &c
		case traits.Lister:
			if sz, ok := v.Size().(types.Int); ok && sz > 0 {
				if len(args) == 2 {
					if _, isMutable := args[0].(traits.MutableLister); !isMutable {
						c = cost.SafeAdd(1, uint64(sz))
						custom = &c
					}
				}
			}
		}
	case operators.In, operators.OldIn:
		if len(args) == 2 {
			if l, ok := args[1].(traits.Lister); ok {
				if sz, ok := l.Size().(types.Int); ok && sz > 0 {
					c = uint64(sz)
					custom = &c
				}
			}
		}
	case operators.Less, operators.LessEquals, operators.Greater, operators.GreaterEquals:
		if len(args) == 2 {
			if a, ok := args[0].(types.String); ok {
				if b, ok := args[1].(types.String); ok {
					n := len(a)
					if len(b) < n {
						n = len(b)
					}
					c = cost.SafeAdd(1, uint64(n+9)/10)
					custom = &c
				}
			}
		}
	}
	if e := r.pkg.active; e != nil {
		// Account for the call plus operand attribute resolutions in the running estimate.
		stepCost := cost.SafeAdd(c, uint64(len(args)))
		e.callCost = cost.SafeAdd(e.callCost, stepCost)
		if cost.SafeAdd(e.stats.Cost, e.callCost) > e.costLimit {
			overflow := uint64(math.MaxUint64)
			return &overflow
		}
	}
	return custom
}

// Preserve JSON integers (including int64 boundaries) instead of decoding them
// as float64. This also applies recursively to package constants and actions.
func normalize(value interface{}) (interface{}, error) {
	switch v := value.(type) {
	case json.Number:
		if !strings.ContainsAny(string(v), ".eE") {
			return v.Int64()
		}
		return v.Float64()
	case []interface{}:
		for i := range v {
			n, err := normalize(v[i])
			if err != nil {
				return nil, err
			}
			v[i] = n
		}
	case map[string]interface{}:
		for k := range v {
			n, err := normalize(v[k])
			if err != nil {
				return nil, err
			}
			v[k] = n
		}
	}
	return value, nil
}

func compile(req request) (*compiled, error) {
	p := &compiled{
		def:          req.Definition,
		programs:     map[string]cel.Program{},
		dependencies: req.Sources,
		random:       map[string]bool{},
		assets:       req.Assets,
		assetBytes:   map[string]int{},
	}
	for src, asset := range req.Assets {
		if data, err := json.Marshal(asset.Children); err == nil {
			p.assetBytes[src] = len(data)
		}
	}
	for _, s := range req.Random {
		p.random[s] = true
	}
	opts := []cel.EnvOption{
		cel.ParserExpressionSizeLimit(4000),
		cel.ExpressionNodeLimit(1000),
		cel.Function("int", cel.Overload("bool_to_int", []*cel.Type{cel.BoolType}, cel.IntType,
			cel.UnaryBinding(func(v ref.Val) ref.Val {
				if v == types.True {
					return types.Int(1)
				}
				return types.Int(0)
			}))),
	}
	for name, f := range p.def.Functions {
		name, f := name, f
		args := make([]*cel.Type, len(f.Parameters))
		for i := range args {
			args[i] = cel.DynType
		}
		opts = append(opts, cel.Function(name, cel.Overload("game_"+name, args, cel.DynType, cel.FunctionBinding(func(values ...ref.Val) ref.Val {
			e := p.active
			if e == nil {
				return types.NewErr("no active operation")
			}
			e.stats.HelperCalls++
			vars := map[string]interface{}{}
			for i, value := range values {
				v, err := e.helperValue(value)
				if err != nil {
					return types.NewErr("%s", err)
				}
				vars[f.Parameters[i]] = v
			}
			vars["constants"] = p.def.Constants
			if _, exists := vars["user"]; !exists {
				vars["user"] = map[string]interface{}{"username": e.username}
			}
			v, err := e.eval(f.Expr, e.newScope(vars))
			if err != nil {
				return types.NewErr("%s", err)
			}
			plain, err := e.helperValue(v)
			if err != nil {
				return types.NewErr("%s", err)
			}
			return types.DefaultTypeAdapter.NativeToValue(plain)
		}))))
	}
	opts = append(opts, cel.Function("random_int", cel.Overload("game_random_int", []*cel.Type{cel.IntType, cel.IntType}, cel.IntType,
		cel.BinaryBinding(func(a, b ref.Val) ref.Val {
			lo, ok := a.(types.Int)
			if !ok {
				return types.NewErr("random_int requires integer bounds")
			}
			hi, ok := b.(types.Int)
			if !ok || lo > hi {
				return types.NewErr("random_int invalid bounds")
			}
			span := new(big.Int).Sub(big.NewInt(int64(hi)), big.NewInt(int64(lo)))
			span.Add(span, big.NewInt(1))
			n, err := rand.Int(rand.Reader, span)
			if err != nil {
				return types.NewErr("%s", err)
			}
			n.Add(n, big.NewInt(int64(lo)))
			return types.Int(n.Int64())
		}))))
	env, err := cel.NewEnv(opts...)
	if err != nil {
		return nil, err
	}
	programCostLimit := req.CostLimit
	if programCostLimit == 0 {
		programCostLimit = defaultCostLimit
	}
	estimator := runtimeCostEstimator{pkg: p}
	for source := range req.Sources {
		// The parent performs the application's syntax/function restrictions.
		// Parse-only retains the package's dynamically scoped JSON variables.
		ast, issues := env.Parse(source)
		if issues != nil && issues.Err() != nil {
			return nil, issues.Err()
		}
		program, err := env.Program(
			ast,
			cel.InterruptCheckFrequency(100),
			cel.CostTracking(estimator),
			cel.CostLimit(programCostLimit),
		)
		if err != nil {
			return nil, err
		}
		p.programs[source] = program
	}
	return p, nil
}

func (e *execution) newScope(values map[string]interface{}) scope {
	s := scope{values: values, ids: map[string]int{}}
	for name := range values {
		e.nextID++
		s.ids[name] = e.nextID
	}
	return s
}
func (e *execution) extend(s scope, name string, value interface{}) scope {
	values, ids := map[string]interface{}{}, map[string]int{}
	for k, v := range s.values {
		values[k] = v
		ids[k] = s.ids[k]
	}
	e.nextID++
	values[name] = value
	ids[name] = e.nextID
	return scope{values: values, ids: ids}
}
func (e *execution) eval(source string, s scope) (ref.Val, error) {
	if e.exhausted != nil {
		return nil, e.exhausted
	}
	if err := e.ctx.Err(); err != nil {
		return nil, err
	}
	program, exists := e.pkg.programs[source]
	if !exists {
		return nil, fmt.Errorf("uncompiled expression")
	}
	key := source
	for _, dep := range e.pkg.dependencies[source] {
		key += "\x00" + dep + "=" + strconv.Itoa(s.ids[dep])
	}
	if !e.pkg.random[source] {
		if v, ok := e.cache[key]; ok {
			e.stats.CacheHits++
			return v, nil
		}
	}
	e.stats.Evaluations++
	savedCallCost := e.callCost
	e.callCost = 0
	v, details, err := program.ContextEval(e.ctx, s.values)
	e.callCost = savedCallCost
	if details != nil {
		if actualCost := details.ActualCost(); actualCost != nil {
			e.stats.Cost = cost.SafeAdd(e.stats.Cost, *actualCost)
		}
	}
	if e.stats.Cost > e.costLimit || (err != nil && strings.Contains(err.Error(), "actual cost limit exceeded")) {
		e.exhausted = fmt.Errorf("operation cancelled: actual cost limit exceeded")
	}
	// Check shared exhaustion and deadline even when a CEL boolean masks a helper error.
	if e.exhausted != nil {
		return nil, e.exhausted
	}
	if deadline := e.ctx.Err(); deadline != nil {
		return nil, deadline
	}
	if err != nil {
		return nil, err
	}
	if types.IsError(v) {
		return nil, fmt.Errorf("%s", v)
	}
	plain, err := e.convert(v)
	if err != nil {
		return nil, err
	}
	v = types.DefaultTypeAdapter.NativeToValue(plain)
	if !e.pkg.random[source] {
		e.cache[key] = v
	}
	return v, nil
}

func plainValue(value ref.Val, remaining *int, depth int) (interface{}, error) {
	*remaining--
	if *remaining < 0 || depth > 64 {
		return nil, fmt.Errorf("value size or nesting budget exceeded")
	}
	var result interface{}
	switch v := value.(type) {
	case types.Null:
		result = nil
	case types.Bool:
		result = bool(v)
	case types.String:
		if len(v) > *remaining {
			return nil, fmt.Errorf("value size budget exceeded")
		}
		result = string(v)
	case types.Int:
		result = int64(v)
	case types.Uint:
		// The application's JSON boundary erases uint into a Python integer.
		// Keep large uint results representable on the wire as well.
		if uint64(v) <= math.MaxInt64 {
			result = int64(v)
		} else {
			result = uint64(v)
		}
	case types.Double:
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return nil, fmt.Errorf("non-finite result")
		}
		result = float64(v)
	case traits.Lister:
		n := int(v.Size().(types.Int))
		*remaining -= n + 2
		if *remaining < 0 {
			return nil, fmt.Errorf("value size budget exceeded")
		}
		items := make([]interface{}, n)
		for i := range items {
			item, err := plainValue(v.Get(types.Int(i)), remaining, depth+1)
			if err != nil {
				return nil, err
			}
			items[i] = item
		}
		return items, nil
	case traits.Mapper:
		*remaining -= int(v.Size().(types.Int))*2 + 2
		if *remaining < 0 {
			return nil, fmt.Errorf("value size budget exceeded")
		}
		items := map[string]interface{}{}
		it := v.Iterator()
		for it.HasNext() == types.True {
			key := it.Next()
			name, ok := key.(types.String)
			if !ok {
				return nil, fmt.Errorf("map keys must be strings")
			}
			_, err := plainValue(name, remaining, depth+1)
			if err != nil {
				return nil, err
			}
			item, err := plainValue(v.Get(key), remaining, depth+1)
			if err != nil {
				return nil, err
			}
			items[string(name)] = item
		}
		return items, nil
	default:
		return nil, fmt.Errorf("non-JSON CEL value: %v", value)
	}
	data, err := json.Marshal(result)
	if err != nil {
		return nil, err
	}
	*remaining -= len(data)
	if *remaining < 0 {
		return nil, fmt.Errorf("value size budget exceeded")
	}
	return result, nil
}
func (e *execution) convert(v ref.Val) (interface{}, error) {
	start := clockNS()
	defer func() { e.stats.ConversionNS += clockNS() - start }()
	budget := maxValue
	value, err := plainValue(v, &budget, 0)
	e.convertedBytes += maxValue - budget
	if limitErr := e.checkOutputBudget(); limitErr != nil {
		return nil, limitErr
	}
	return value, err
}

// This operation-wide budget includes repeated conversions and authorization
// renders. Do not reset it between candidates or before preparing the final state.
func (e *execution) checkOutputBudget() error {
	if e.convertedBytes+e.svgBytes >= maxFrame {
		e.exhausted = fmt.Errorf("aggregate output size budget exceeded")
	}
	return e.exhausted
}

// Package helpers cross the same JSON-to-signed-int boundary as Python
// callbacks. A direct uint argument to random_int still stays a CEL uint and
// fails its typed overload before any JSON conversion.
func helperNative(value interface{}) (interface{}, error) {
	switch v := value.(type) {
	case uint64:
		if v > math.MaxInt64 {
			return nil, fmt.Errorf("integer overflow at helper boundary")
		}
		return int64(v), nil
	case []interface{}:
		for i := range v {
			item, err := helperNative(v[i])
			if err != nil {
				return nil, err
			}
			v[i] = item
		}
	case map[string]interface{}:
		for k := range v {
			item, err := helperNative(v[k])
			if err != nil {
				return nil, err
			}
			v[k] = item
		}
	}
	return value, nil
}
func (e *execution) helperValue(v ref.Val) (interface{}, error) {
	value, err := e.convert(v)
	if err != nil {
		return nil, err
	}
	return helperNative(value)
}
func (e *execution) value(source string, s scope) (interface{}, error) {
	v, err := e.eval(source, s)
	if err != nil {
		return nil, err
	}
	return e.convert(v)
}
func (e *execution) bindings(bindings []binding, s scope) (scope, error) {
	for _, b := range bindings {
		if _, exists := s.values[b.Name]; exists {
			return s, fmt.Errorf("binding shadows %s", b.Name)
		}
		v, err := e.eval(b.Expr, s)
		if err != nil {
			return s, err
		}
		s = e.extend(s, b.Name, v)
	}
	return s, nil
}
func (e *execution) stateScope(state map[string]interface{}) (scope, error) {
	return e.bindings(e.pkg.def.Derived, e.newScope(map[string]interface{}{
		"state":     state,
		"constants": e.pkg.def.Constants,
		"initial":   e.pkg.def.Initial,
		"user":      map[string]interface{}{"username": e.username},
	}))
}
func (e *execution) canvasScope(s scope, event bool) (scope, error) {
	if e.pkg.def.CanvasAPI == nil {
		return s, nil
	}
	if e.canvas == nil {
		return s, fmt.Errorf("canvas-enabled evaluation requires a captured observation")
	}
	observed := make(map[string]interface{}, len(e.canvas))
	for key, value := range e.canvas {
		observed[key] = value
	}
	if !event {
		observed["event"] = nil
	}
	return e.extend(s, "canvas", observed), nil
}

func (e *execution) shortcuts(s scope) ([]map[string]interface{}, error) {
	resolved := []map[string]interface{}{}
	k := e.pkg.def.Keyboard
	if k == nil {
		return resolved, nil
	}
	enabled, err := e.eval(k.Enabled, s)
	if err != nil {
		return nil, err
	}
	if enabled == types.False {
		return resolved, nil
	}
	if enabled != types.True {
		return nil, fmt.Errorf("keyboard enabled must be boolean")
	}
	for _, binding := range k.Bindings {
		enabled, err := e.eval(binding.Enabled, s)
		if err != nil {
			return nil, err
		}
		if enabled == types.False {
			continue
		}
		if enabled != types.True {
			return nil, fmt.Errorf("keyboard binding enabled must be boolean")
		}
		name, err := e.value(binding.Action.Name, s)
		if err != nil {
			return nil, err
		}
		n, ok := name.(string)
		if !ok {
			return nil, fmt.Errorf("keyboard action name must be string")
		}
		t, exists := e.pkg.def.Transitions[n]
		if !exists || t.Actor == "narratron" {
			return nil, fmt.Errorf("keyboard shortcuts must resolve to player/contributor transitions")
		}
		args, err := e.value(binding.Action.Arguments, s)
		if err != nil {
			return nil, err
		}
		if _, ok := args.(map[string]interface{}); !ok {
			return nil, fmt.Errorf("keyboard action arguments must be map")
		}
		permission := "orator"
		if t.Permission == "contributor" || t.Actor == "contributor" {
			permission = "contributor"
		}
		if binding.Action.Permission != nil {
			permission = *binding.Action.Permission
		}
		action := map[string]interface{}{"name": name, "arguments": args, "confirmation": binding.Action.Confirmation, "permission": permission}
		data, err := json.Marshal(action)
		if err != nil || len(data) > 4096 {
			return nil, fmt.Errorf("keyboard action exceeds its 4 KiB size limit")
		}
		resolved = append(resolved, map[string]interface{}{"id": binding.ID, "key": binding.Key, "label": binding.Label, "action": action})
	}
	return resolved, nil
}
func (e *execution) validate(s scope) error {
	for _, source := range e.pkg.def.Invariants {
		v, err := e.eval(source, s)
		if err != nil {
			return err
		}
		if v != types.True {
			return fmt.Errorf("game state invariant failed")
		}
	}
	return nil
}
func (e *execution) render(node view, s scope) ([]rendered, error) {
	scopes := []scope{s}
	if node.Repeat != nil {
		v, err := e.eval(*node.Repeat, s)
		if err != nil {
			return nil, err
		}
		list, ok := v.(traits.Lister)
		if !ok || list.Size().(types.Int) > 256 {
			return nil, fmt.Errorf("invalid view repetition")
		}
		if _, exists := s.values[node.Binding]; exists {
			return nil, fmt.Errorf("repeat binding shadows scope")
		}
		scopes = []scope{}
		for i := types.Int(0); i < list.Size().(types.Int); i++ {
			scopes = append(scopes, e.extend(s, node.Binding, list.Get(i)))
		}
	}
	out := []rendered{}
	for _, current := range scopes {
		if err := e.ctx.Err(); err != nil {
			return nil, err
		}
		e.nodes++
		e.convertedBytes += len(node.Kind) + 64 // node envelope and separators
		if err := e.checkOutputBudget(); err != nil {
			return nil, err
		}
		if e.nodes > 1024 {
			return nil, fmt.Errorf("view node budget exceeded")
		}
		r := rendered{Kind: node.Kind, Props: map[string]interface{}{}, Children: []rendered{}}
		for name, source := range node.Props {
			v, err := e.value(source, current)
			if err != nil {
				return nil, err
			}
			r.Props[name] = v
		}
		if node.Action != nil {
			name, err := e.value(node.Action.Name, current)
			if err != nil {
				return nil, err
			}
			n, ok := name.(string)
			if !ok {
				return nil, fmt.Errorf("action name must be string")
			}
			t, exists := e.pkg.def.Transitions[n]
			if !exists || t.Actor == "narratron" {
				return nil, fmt.Errorf("invalid view action")
			}
			args, err := e.value(node.Action.Arguments, current)
			if err != nil {
				return nil, err
			}
			if _, ok := args.(map[string]interface{}); !ok {
				return nil, fmt.Errorf("action arguments must be map")
			}
			permission := "orator"
			if t.Permission == "contributor" || t.Actor == "contributor" {
				permission = "contributor"
			}
			if node.Action.Permission != nil {
				permission = *node.Action.Permission
			}
			r.Action = map[string]interface{}{"name": name, "arguments": args, "confirmation": node.Action.Confirmation, "permission": permission}
		}
		for _, child := range node.Children {
			children, err := e.render(child, current)
			if err != nil {
				return nil, err
			}
			r.Children = append(r.Children, children...)
		}
		if r.Kind == "image" {
			r.Kind = "svg"
		}
		if r.Kind == "svg" {
			for _, key := range []string{"src", "href", "asset"} {
				raw, exists := r.Props[key]
				if !exists {
					continue
				}
				delete(r.Props, key)
				if raw != nil && raw != "" {
					src, ok := raw.(string)
					if !ok {
						return nil, fmt.Errorf("asset path must be string")
					}
					src = strings.TrimPrefix(strings.TrimSpace(src), "game/")
					asset, ok := e.pkg.assets[src]
					if !ok {
						return nil, fmt.Errorf("unknown SVG asset %s", src)
					}
					props := map[string]interface{}{}
					for k, v := range asset.Props {
						props[k] = v
					}
					for k, v := range r.Props {
						props[k] = v
					}
					props["src"] = src
					data, err := json.Marshal(asset.Props)
					if err != nil {
						return nil, err
					}
					e.convertedBytes += len(data) + len(src)
					r.Props = props
					r.Children = append(append([]rendered{}, asset.Children...), r.Children...)
					e.svgBytes += e.pkg.assetBytes[src]
					if err := e.checkOutputBudget(); err != nil {
						return nil, err
					}
				}
				break
			}
		}
		out = append(out, r)
	}
	return out, nil
}

func jsonEqual(a, b map[string]interface{}) bool {
	if len(a) == 0 && len(b) == 0 {
		return true
	}
	da, errA := json.Marshal(a)
	db, errB := json.Marshal(b)
	return errA == nil && errB == nil && bytes.Equal(da, db)
}

func viewNodesAllowContributor(nodes []rendered, actionName string, actionArgs map[string]interface{}) bool {
	for _, node := range nodes {
		if act, ok := node.Action.(map[string]interface{}); ok {
			name, _ := act["name"].(string)
			perm, _ := act["permission"].(string)
			args, _ := act["arguments"].(map[string]interface{})
			if name == actionName && perm == "contributor" && jsonEqual(args, actionArgs) {
				return true
			}
		}
		if viewNodesAllowContributor(node.Children, actionName, actionArgs) {
			return true
		}
	}
	return false
}

func (e *execution) prepare(state map[string]interface{}) (prepared, error) {
	out := prepared{
		State:         state,
		Actions:       map[string]interface{}{},
		PlayerActions: map[string]interface{}{},
		Candidates:    []map[string]interface{}{},
	}
	s, err := e.stateScope(state)
	if err != nil {
		return out, err
	}
	if err := e.validate(s); err != nil {
		return out, err
	}
	modelScope := s
	s, err = e.canvasScope(s, false)
	if err != nil {
		return out, err
	}
	e.nodes = 0
	svgStart := e.svgBytes
	if e.pkg.def.View != nil && !e.pkg.def.Headless {
		out.View, err = e.render(*e.pkg.def.View, s)
		if err != nil {
			return out, err
		}
	} else {
		out.View = []rendered{}
	}
	out.SVGExpandedBytes = e.svgBytes - svgStart
	out.ModelState = state
	if e.pkg.def.ModelState != nil {
		out.ModelState, err = e.value(*e.pkg.def.ModelState, modelScope)
		if err != nil {
			return out, err
		}
	}
	for name, t := range e.pkg.def.Transitions {
		var v ref.Val = types.True
		if t.Available != "" {
			v, err = e.eval(t.Available, s)
			if err != nil {
				return out, err
			}
		}
		if v == types.True {
			entry := map[string]interface{}{"description": t.Description, "parameters": t.Parameters}
			if t.Actor == "narratron" {
				out.Actions[name] = entry
			} else {
				out.PlayerActions[name] = entry
			}
		} else if v != types.False {
			return out, fmt.Errorf("availability must be boolean")
		}
	}
	out.Shortcuts, err = e.shortcuts(s)
	if err != nil {
		return out, err
	}
	if e.pkg.def.CanvasAPI != nil {
		viewData, viewErr := json.Marshal(out.View)
		shortcutData, shortcutErr := json.Marshal(out.Shortcuts)
		if viewErr != nil || shortcutErr != nil || len(viewData)-out.SVGExpandedBytes+len(shortcutData) > maxValue {
			return out, fmt.Errorf("rendered view and keyboard shortcuts exceed their size budget")
		}
	}
	return out, nil
}
func (e *execution) operate(req request) (interface{}, error) {
	e.canvas = req.Canvas
	if req.Op == "eval" {
		return e.value(req.Source, e.newScope(req.Context))
	}
	if req.Op == "recover" {
		s := e.newScope(map[string]interface{}{
			"state":     req.State,
			"initial":   e.pkg.def.Initial,
			"constants": e.pkg.def.Constants,
			"user":      map[string]interface{}{"username": e.username},
		})
		guard, err := e.eval(req.Guard, s)
		if err != nil {
			return nil, err
		}
		if guard != types.True {
			return nil, fmt.Errorf("recovery guard not satisfied")
		}
		value, err := e.value(req.Source, s)
		if err != nil {
			return nil, err
		}
		candidate, ok := value.(map[string]interface{})
		if !ok {
			return nil, fmt.Errorf("recovery must return state map")
		}
		out, err := e.prepare(candidate)
		out.Candidates = []map[string]interface{}{candidate}
		return out, err
	}
	state := req.State
	if req.Op == "load" {
		state = e.pkg.def.Initial
	}
	candidates := []map[string]interface{}{}
	effects := []interface{}{}
	if e.pkg.def.CanvasAPI != nil && len(req.Steps) > 1 {
		return nil, fmt.Errorf("canvas-enabled games cannot submit local drafts")
	}
	for _, action := range req.Steps {
		t, exists := e.pkg.def.Transitions[action.Name]
		if !exists {
			return nil, fmt.Errorf("unknown transition")
		}
		s, err := e.stateScope(state)
		if err != nil {
			return nil, err
		}
		if req.Actor == "contributor" && t.Actor != "contributor" && t.Permission != "contributor" {
			e.nodes = 0
			viewScope, err := e.canvasScope(s, false)
			if err != nil {
				return nil, err
			}
			var viewNodes []rendered
			if e.pkg.def.View != nil && !e.pkg.def.Headless {
				viewNodes, err = e.render(*e.pkg.def.View, viewScope)
				if err != nil {
					return nil, err
				}
			}
			allowed := viewNodesAllowContributor(viewNodes, action.Name, action.Arguments)
			shortcuts, err := e.shortcuts(viewScope)
			if err != nil {
				return nil, err
			}
			for _, shortcut := range shortcuts {
				if viewNodesAllowContributor([]rendered{{Action: shortcut["action"]}}, action.Name, action.Arguments) {
					allowed = true
				}
			}
			if !allowed {
				return nil, fmt.Errorf("Only the active orator can take this game action.")
			}
		}
		s, err = e.canvasScope(s, true)
		if err != nil {
			return nil, err
		}
		s = e.extend(s, "action", action.Arguments)
		guard, err := e.eval(t.Guard, s)
		if err != nil {
			return nil, err
		}
		if guard != types.True {
			return nil, fmt.Errorf("This action is not permitted in the current game state.")
		}
		s, err = e.bindings(t.Bindings, s)
		if err != nil {
			return nil, err
		}
		value, err := e.value(t.Result, s)
		if err != nil {
			return nil, err
		}
		state, exists = value.(map[string]interface{})
		if !exists {
			return nil, fmt.Errorf("transition must return state map")
		}
		candidateScope, err := e.stateScope(state)
		if err != nil {
			return nil, err
		}
		if err := e.validate(candidateScope); err != nil {
			return nil, err
		}
		if t.CanvasEffects != nil {
			if e.pkg.def.CanvasAPI == nil {
				return nil, fmt.Errorf("canvas_effects requires a canvas_api declaration")
			}
			value, err := e.value(*t.CanvasEffects, e.extend(s, "next_state", state))
			if err != nil {
				return nil, err
			}
			var ok bool
			effects, ok = value.([]interface{})
			if !ok {
				return nil, fmt.Errorf("canvas_effects must return a command list")
			}
		}
		candidates = append(candidates, state)
	}
	out, err := e.prepare(state)
	out.Candidates = candidates
	out.CanvasEffects = effects
	return out, err
}

func main() {
	debug.SetMemoryLimit(goMemoryTarget)
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 4096), maxFrame)
	writer := bufio.NewWriter(os.Stdout)
	var currentPkg *compiled
	packages := map[string]*compiled{}
	for scanner.Scan() {
		start := clockNS()
		resp := response{}
		req := request{}
		// UseNumber preserves integer boundaries AND integral double inputs.
		decoder := json.NewDecoder(bytes.NewReader(scanner.Bytes()))
		decoder.UseNumber()
		err := decoder.Decode(&req)
		if err == nil {
			for _, value := range []interface{}{req.Definition.Initial, req.Definition.Constants, req.State, req.Context, req.Canvas} {
				_, err = normalize(value)
				if err != nil {
					break
				}
			}
			for _, s := range req.Steps {
				if err == nil {
					_, err = normalize(s.Arguments)
				}
			}
			for _, t := range req.Definition.Transitions {
				if err == nil {
					_, err = normalize(t.Parameters)
				}
			}
		}
		if err == nil && req.Op == "ping" {
			version := "unknown"
			if info, ok := debug.ReadBuildInfo(); ok {
				for _, dependency := range info.Deps {
					if dependency.Path == "cel.dev/cel-go" {
						version = dependency.Version
					}
				}
			}
			resp.Result = map[string]string{"go_version": runtime.Version(), "cel_go_version": version, "metrics_clock": metricsClock}
		} else if err == nil {
			var pkg *compiled
			if req.Op == "load" {
				pkg, err = compile(req)
				if err == nil {
					currentPkg = pkg
					if req.Package != "" {
						if len(packages) >= maxCachedPackages {
							packages = map[string]*compiled{}
						}
						packages[req.Package] = pkg
					}
				}
			} else if req.Package != "" {
				pkg = packages[req.Package]
			} else {
				pkg = currentPkg
			}
			if err == nil && pkg == nil {
				err = fmt.Errorf("no package loaded")
			}
			if err == nil {
				costLimit := req.CostLimit
				if costLimit == 0 {
					costLimit = defaultCostLimit
				}
				if req.TimeoutMS < 1 || req.TimeoutMS > 30000 {
					err = fmt.Errorf("invalid operation timeout")
				} else if costLimit > maxCostLimit {
					err = fmt.Errorf("invalid operation cost limit")
				} else {
					ctx, cancel := context.WithTimeout(context.Background(), time.Duration(req.TimeoutMS)*time.Millisecond)
					e := &execution{ctx: ctx, pkg: pkg, cache: map[string]ref.Val{}, costLimit: costLimit, username: req.Username}
					pkg.active = e
					resp.Result, err = e.operate(req)
					resp.Metrics = e.stats
					pkg.active = nil
					cancel()
				}
			}
		}
		if err != nil {
			resp.Result = nil
			resp.Error = err.Error()
		}
		resp.Metrics.OperationNS = clockNS() - start
		data, err := json.Marshal(resp)
		if err != nil || len(data) >= maxFrame {
			data = []byte(`{"error":"response size budget exceeded","result":null,"metrics":{}}`)
		}
		if _, err := writer.Write(append(data, '\n')); err != nil {
			return
		}
		if err := writer.Flush(); err != nil {
			return
		}
	}
}
