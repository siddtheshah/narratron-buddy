package gamesdk

import (
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"regexp"
	"strings"

	"cel.dev/cel-go/cel"
	"cel.dev/cel-go/common/ast"
	"cel.dev/cel-go/common/operators"
	"cel.dev/cel-go/common/types"
	"cel.dev/cel-go/common/types/ref"
	"cel.dev/cel-go/ext"
)

const (
	MaxGameBytes        = 131_072
	MaxExprChars        = 4_000
	MaxASTNodes         = 1_000
	MaxFunctions        = 24
	MaxFunctionParams   = 12
	MaxDerived          = 24
	MaxInvariants       = 16
	MaxTransitions      = 32
	MaxBindings         = 32
	MaxKeyboardBindings = 64
	MaxViewDepth        = 12
	MaxViewProps        = 24
	MaxViewChildren     = 64
	MaxPanelParams      = 24
	MaxPanelActions     = 64
)

var (
	identRE = regexp.MustCompile(`^[a-zA-Z][a-zA-Z0-9_]{0,39}$`)

	builtinFunctions = map[string]bool{
		"size":       true,
		"string":     true,
		"int":        true,
		"bool":       true,
		"random_int": true,
	}

	allowedMethods = map[string]bool{
		"map":    true,
		"filter": true,
		"exists": true,
		"all":    true,
		"size":   true,
	}

	allowedOperators = map[string]bool{
		operators.Conditional:   true,
		operators.LogicalAnd:    true,
		operators.LogicalOr:     true,
		operators.LogicalNot:    true,
		operators.Equals:        true,
		operators.NotEquals:     true,
		operators.Less:          true,
		operators.LessEquals:    true,
		operators.Greater:       true,
		operators.GreaterEquals: true,
		operators.Add:           true,
		operators.Subtract:      true,
		operators.Multiply:      true,
		operators.Divide:        true,
		operators.Modulo:        true,
		operators.Negate:        true,
		operators.Index:         true,
		operators.In:            true,
		operators.OldIn:         true,
		"@not_strictly_false":   true,
	}

	allowedCanvasEffects = map[string]bool{
		"show_scene":     true,
		"show_animation": true,
		"put_stamp":      true,
		"remove_stamp":   true,
		"set_stamp_tray": true,
		"set_overlay":    true,
	}

	allowedCanvasSceneKinds = map[string]bool{
		"svg": true, "g": true, "path": true, "rect": true,
		"circle": true, "ellipse": true, "line": true, "polyline": true,
		"polygon": true, "svg_text": true, "image": true,
		"tspan": true, "defs": true, "linearGradient": true,
		"radialGradient": true, "stop": true, "clipPath": true,
		"mask": true, "symbol": true,
	}
)

type expectedType int

const (
	expectAny expectedType = iota
	expectBool
	expectMap
	expectList
	expectString
)

type compileScope struct {
	vars           map[string]*cel.Type
	nativeTypes    []reflect.Type
	allowedFuncs   map[string]int // func name -> arity (-1 for builtin)
	stateFields    map[string]bool
	constantFields map[string]bool
	actionParams   map[string]bool // non-nil only when `action` is in scope
}

func (g *GameBuilder) celTypeFor(rt reflect.Type) *cel.Type {
	if rt == nil {
		return cel.MapType(cel.StringType, cel.DynType)
	}
	return cel.ObjectType(nativeObjectTypeName(rt))
}

func collectAllNativeTypes(roots ...reflect.Type) []reflect.Type {
	seen := map[reflect.Type]bool{}
	for _, r := range roots {
		collectNativeTypes(r, seen)
	}
	out := make([]reflect.Type, 0, len(seen))
	for t := range seen {
		out = append(out, t)
	}
	return out
}

// Compile transpiles any registered Go functions to CEL, validates all schemas,
// structural limits, and CEL expressions with cel-go, and returns a CompiledGame.
func (g *GameBuilder) Compile() (*CompiledGame, error) {
	var allErrs []error
	allErrs = append(allErrs, g.errs...)

	if len(g.stateVars) == 0 {
		allErrs = append(allErrs, errors.New("game must define at least one state variable"))
	}
	if len(g.actionOrder) == 0 {
		allErrs = append(allErrs, errors.New("game must define at least one action"))
	}
	if len(g.functions) > MaxFunctions {
		allErrs = append(allErrs, fmt.Errorf("too many functions: %d (max %d)", len(g.functions), MaxFunctions))
	}
	if len(g.derived) > MaxDerived {
		allErrs = append(allErrs, fmt.Errorf("too many derived bindings: %d (max %d)", len(g.derived), MaxDerived))
	}
	if len(g.invariants) > MaxInvariants {
		allErrs = append(allErrs, fmt.Errorf("too many invariants: %d (max %d)", len(g.invariants), MaxInvariants))
	}
	if len(g.actionOrder) > MaxTransitions {
		allErrs = append(allErrs, fmt.Errorf("too many actions: %d (max %d)", len(g.actionOrder), MaxTransitions))
	}
	if len(g.instructions) > MaxExprChars {
		allErrs = append(allErrs, fmt.Errorf("instructions exceed %d characters", MaxExprChars))
	}

	presentations := 0
	if g.panel != nil {
		presentations++
	}
	if g.renderedCanvas != nil {
		presentations++
	}
	if g.headless {
		presentations++
	}
	if presentations != 1 {
		allErrs = append(allErrs, errors.New("specify exactly one of Panel, RenderedCanvas, or Headless"))
	}
	if g.headless {
		if g.keyboard != nil {
			allErrs = append(allErrs, errors.New("headless games cannot declare Keyboard shortcuts"))
		}
		if g.localPreview {
			allErrs = append(allErrs, errors.New("headless games cannot enable LocalPreview"))
		}
	}

	// Validate canvas_api if set.
	if g.canvasAPI != nil {
		if len(g.canvasAPI.Effects) > 6 {
			allErrs = append(allErrs, fmt.Errorf("canvas_api: too many effects (%d, max 6)", len(g.canvasAPI.Effects)))
		}
		seen := map[string]bool{}
		for _, eff := range g.canvasAPI.Effects {
			if !allowedCanvasEffects[eff] {
				allErrs = append(allErrs, fmt.Errorf("canvas_api: unsupported effect %q", eff))
			}
			if seen[eff] {
				allErrs = append(allErrs, fmt.Errorf("canvas_api: duplicate effect %q", eff))
			}
			seen[eff] = true
		}
	}

	// Build initial state + state_schema.
	initial := make(map[string]any, len(g.stateVars))
	stateProps := make(map[string]any, len(g.stateVars))
	required := make([]string, 0, len(g.stateVars))
	stateFields := make(map[string]bool, len(g.stateVars))
	for _, sv := range g.stateVars {
		if sv.name == "" {
			allErrs = append(allErrs, errors.New("state variable name cannot be empty"))
			continue
		}
		if err := checkJSONValue("initial."+sv.name, sv.initial); err != nil {
			allErrs = append(allErrs, err)
		}
		if err := validateSchemaNode("state_schema."+sv.name, sv.schema); err != nil {
			allErrs = append(allErrs, err)
		}
		initial[sv.name] = sv.initial
		stateProps[sv.name] = sv.schema
		required = append(required, sv.name)
		stateFields[sv.name] = true
	}
	stateSchema := Schema{
		"type":                 "object",
		"properties":           stateProps,
		"required":             required,
		"additionalProperties": false,
	}
	if g.stateSchemaOverride != nil {
		stateSchema = g.stateSchemaOverride
		if err := validateSchemaNode("state_schema", stateSchema); err != nil {
			allErrs = append(allErrs, err)
		}
	}

	// Validate constants.
	constantFields := make(map[string]bool, len(g.constants))
	for k, v := range g.constants {
		if err := checkJSONValue("constants."+k, v); err != nil {
			allErrs = append(allErrs, err)
		}
		constantFields[k] = true
	}

	hasCanvas := g.canvasAPI != nil
	baseNativeTypes := collectAllNativeTypes(g.stateType, g.constantsType)

	// Prepare transpiler context.
	tctx := transpileContext{
		stateType:     g.stateType,
		constantsType: g.constantsType,
		derivedType:   g.derivedType,
		derivedNames:  map[string]bool{},
		authorFuncs:   map[string]authorFuncMeta{},
	}

	allowedFuncs := map[string]int{
		"size":       -1,
		"string":     -1,
		"int":        -1,
		"bool":       -1,
		"random_int": 2,
	}

	// Resolve and compile author functions in declaration order.
	resolvedFunctions := make([]FunctionDefinition, 0, len(g.functions))
	for _, fn := range g.functions {
		if !identRE.MatchString(fn.Name) || builtinFunctions[fn.Name] {
			allErrs = append(allErrs, fmt.Errorf("function %q: invalid or reserved name", fn.Name))
			continue
		}
		resolved := FunctionDefinition{
			Name:       fn.Name,
			Parameters: append([]string(nil), fn.Parameters...),
			Expr:       fn.Expr,
		}
		if fn.fn != nil {
			loc, err := locateFunc(fn.fn)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("function %q: %w", fn.Name, err))
				continue
			}
			tr, err := (&transpiler{pkg: loc.pkg, ctx: tctx, mode: modeHelperFunc}).transpileLocated(loc)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("function %q: %w", fn.Name, err))
				continue
			}
			resolved.Parameters = tr.params
			resolved.Expr = tr.expr
			meta := authorFuncMeta{celName: fn.Name, stripParams: tr.stripIndex}
			tctx.authorFuncs[loc.name] = meta
			if loc.pkg.Types != nil {
				tctx.authorFuncs[strings.TrimSuffix(loc.pkg.Types.Path(), "_test")+"."+loc.name] = meta
			}
		}
		if len(resolved.Parameters) > MaxFunctionParams {
			allErrs = append(allErrs, fmt.Errorf("function %q: too many parameters (%d, max %d)", fn.Name, len(resolved.Parameters), MaxFunctionParams))
		}
		paramSet := map[string]bool{}
		vars := map[string]*cel.Type{
			"constants": g.celTypeFor(g.constantsType),
			"user":      cel.MapType(cel.StringType, cel.DynType),
		}
		for _, p := range resolved.Parameters {
			if !identRE.MatchString(p) {
				allErrs = append(allErrs, fmt.Errorf("function %q: invalid parameter name %q", fn.Name, p))
			}
			if paramSet[p] {
				allErrs = append(allErrs, fmt.Errorf("function %q: duplicate parameter %q", fn.Name, p))
			}
			paramSet[p] = true
			vars[p] = cel.DynType
		}
		scope := compileScope{
			vars:           vars,
			nativeTypes:    baseNativeTypes,
			allowedFuncs:   allowedFuncs,
			stateFields:    stateFields,
			constantFields: constantFields,
		}
		if err := checkCELExpr("function "+fn.Name, resolved.Expr, scope, expectAny); err != nil {
			allErrs = append(allErrs, err)
		}
		allowedFuncs[fn.Name] = len(resolved.Parameters)
		resolvedFunctions = append(resolvedFunctions, resolved)
	}

	// Base scope for derived, invariants, model_state, transitions, and views.
	baseVars := map[string]*cel.Type{
		"state":     g.celTypeFor(g.stateType),
		"initial":   g.celTypeFor(g.stateType),
		"constants": g.celTypeFor(g.constantsType),
		"user":      cel.MapType(cel.StringType, cel.DynType),
	}

	// Resolve and compile derived bindings in order.
	derivedScopeVars := cloneVarMap(baseVars)
	resolvedDerived := make([]Binding, 0, len(g.derived))
	for _, d := range g.derived {
		if !identRE.MatchString(d.Name) {
			allErrs = append(allErrs, fmt.Errorf("derived %q: invalid binding name", d.Name))
		}
		if hasCanvas && (d.Name == "canvas" || d.Name == "next_state") {
			allErrs = append(allErrs, fmt.Errorf("derived %q: cannot shadow reserved name %q", d.Name, d.Name))
		}
		if _, exists := derivedScopeVars[d.Name]; exists {
			allErrs = append(allErrs, fmt.Errorf("derived %q: shadows an existing name in scope", d.Name))
		}
		expr := d.Expr
		if d.fn != nil {
			tr, err := transpileGoFunc(d.fn, tctx, modeExpr)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("derived %q: %w", d.Name, err))
				continue
			}
			expr = tr.expr
		}
		scope := compileScope{
			vars:           derivedScopeVars,
			nativeTypes:    baseNativeTypes,
			allowedFuncs:   allowedFuncs,
			stateFields:    stateFields,
			constantFields: constantFields,
		}
		if err := checkCELExpr("derived "+d.Name, expr, scope, expectAny); err != nil {
			allErrs = append(allErrs, err)
		}
		derivedScopeVars[d.Name] = cel.DynType
		tctx.derivedNames[d.Name] = true
		resolvedDerived = append(resolvedDerived, Binding{Name: d.Name, Expr: expr})
	}

	// Resolve and compile invariants.
	invScope := compileScope{
		vars:           derivedScopeVars,
		nativeTypes:    baseNativeTypes,
		allowedFuncs:   allowedFuncs,
		stateFields:    stateFields,
		constantFields: constantFields,
	}
	resolvedInvariants := make([]string, 0, len(g.invariants))
	for i, inv := range g.invariants {
		expr := inv.expr
		if inv.fn != nil {
			tr, err := transpileGoFunc(inv.fn, tctx, modeExpr)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("invariant[%d]: %w", i, err))
				continue
			}
			expr = tr.expr
		}
		if err := checkCELExpr(fmt.Sprintf("invariant[%d]", i), expr, invScope, expectBool); err != nil {
			allErrs = append(allErrs, err)
		}
		resolvedInvariants = append(resolvedInvariants, expr)
	}

	// Resolve and compile model_state.
	var resolvedModelState *string
	if g.modelState != nil {
		ms := *g.modelState
		resolvedModelState = &ms
	} else if g.modelStateFn != nil {
		tr, err := transpileGoFunc(g.modelStateFn, tctx, modeExpr)
		if err != nil {
			allErrs = append(allErrs, fmt.Errorf("model_state: %w", err))
		} else {
			ms := tr.expr
			resolvedModelState = &ms
		}
	}
	if resolvedModelState != nil {
		if err := checkCELExpr("model_state", *resolvedModelState, invScope, expectAny); err != nil {
			allErrs = append(allErrs, err)
		}
	}

	// Build, transpile, and compile transitions.
	transitions := make(map[string]TransitionDefinition, len(g.actionOrder))
	for _, name := range g.actionOrder {
		ab := g.actions[name]
		allErrs = append(allErrs, ab.errs...)

		actor := ab.actor
		if actor == "" {
			actor = "player"
		}
		if actor != "player" && actor != "contributor" && actor != "narratron" {
			allErrs = append(allErrs, fmt.Errorf("action %q: invalid actor %q", name, actor))
		}
		perm := ab.permission
		if perm == "" {
			perm = "orator"
		}
		if perm != "orator" && perm != "contributor" {
			allErrs = append(allErrs, fmt.Errorf("action %q: invalid permission %q", name, perm))
		}
		if actor == "narratron" && perm != "orator" {
			allErrs = append(allErrs, fmt.Errorf("action %q: narratron actions cannot declare contributor permission", name))
		}
		if len(ab.description) > 500 {
			allErrs = append(allErrs, fmt.Errorf("action %q: description exceeds 500 characters", name))
		}

		paramSchema := ab.buildParamSchema()
		if ab.paramsSchemaOverride != nil {
			paramSchema = ab.paramsSchemaOverride
		}
		if err := validateSchemaNode("action "+name+".parameters", paramSchema); err != nil {
			allErrs = append(allErrs, err)
		}
		paramFields := make(map[string]bool, len(ab.paramOrder))
		for _, p := range ab.paramOrder {
			paramFields[p] = true
		}

		actionTctx := tctx
		actionTctx.paramsType = ab.paramsType
		actionNativeTypes := collectAllNativeTypes(g.stateType, g.constantsType, ab.paramsType)

		availableExpr := ab.available
		if ab.availableFn != nil {
			tr, err := transpileGoFunc(ab.availableFn, actionTctx, modeExpr)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("action %q.available: %w", name, err))
			} else {
				availableExpr = tr.expr
			}
		}

		guardExpr := ab.guard
		if ab.guardFn != nil {
			tr, err := transpileGoFunc(ab.guardFn, actionTctx, modeExpr)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("action %q.guard: %w", name, err))
			} else {
				guardExpr = tr.expr
			}
		}

		resolvedBindings := append([]Binding(nil), ab.bindings...)
		resultExpr := ab.result
		if ab.resultFn != nil {
			tr, err := transpileGoFunc(ab.resultFn, actionTctx, modeTransitionResult)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("action %q.result: %w", name, err))
			} else {
				resolvedBindings = append(resolvedBindings, tr.bindings...)
				resultExpr = tr.expr
			}
		} else if ab.patchUpdates != nil {
			built, err := g.buildPatchExpr(name, ab.patchUpdates)
			if err != nil {
				allErrs = append(allErrs, err)
			} else {
				resultExpr = built
			}
		}

		if len(resolvedBindings) > MaxBindings {
			allErrs = append(allErrs, fmt.Errorf("action %q: too many bindings (%d, max %d)", name, len(resolvedBindings), MaxBindings))
		}
		if strings.TrimSpace(resultExpr) == "" && ab.resultFn == nil {
			allErrs = append(allErrs, fmt.Errorf("action %q: must specify Result, ResultFn, PatchResult, or ResetToInitial", name))
		}

		var canvasEffectsExpr *string
		if ab.canvasEffects != nil {
			ce := *ab.canvasEffects
			canvasEffectsExpr = &ce
		} else if ab.canvasEffectsFn != nil {
			tr, err := transpileGoFunc(ab.canvasEffectsFn, actionTctx, modeCanvasEffects)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("action %q.canvas_effects: %w", name, err))
			} else {
				ce := tr.expr
				canvasEffectsExpr = &ce
			}
		}

		var resolvedOnError *GameErrorRecovery
		if ab.onError != nil {
			cp := *ab.onError
			resolvedOnError = &cp
		} else if ab.onErrorGuardFn != nil || ab.onErrorResultFn != nil {
			rec := &GameErrorRecovery{}
			if ab.onErrorGuardFn != nil {
				tr, err := transpileGoFunc(ab.onErrorGuardFn, actionTctx, modeExpr)
				if err != nil {
					allErrs = append(allErrs, fmt.Errorf("action %q.on_error.guard: %w", name, err))
				} else {
					rec.Guard = tr.expr
				}
			}
			if ab.onErrorResultFn != nil {
				tr, err := transpileGoFunc(ab.onErrorResultFn, actionTctx, modeExpr)
				if err != nil {
					allErrs = append(allErrs, fmt.Errorf("action %q.on_error.result: %w", name, err))
				} else {
					rec.Result = tr.expr
				}
			}
			resolvedOnError = rec
		}

		// Transition scopes.
		availVars := cloneVarMap(derivedScopeVars)
		if hasCanvas {
			availVars["canvas"] = cel.MapType(cel.StringType, cel.DynType)
		}
		if availableExpr != "" {
			availScope := compileScope{
				vars:           availVars,
				nativeTypes:    baseNativeTypes,
				allowedFuncs:   allowedFuncs,
				stateFields:    stateFields,
				constantFields: constantFields,
			}
			if err := checkCELExpr("action "+name+".available", availableExpr, availScope, expectBool); err != nil {
				allErrs = append(allErrs, err)
			}
		}

		transVars := cloneVarMap(availVars)
		transVars["action"] = g.celTypeFor(ab.paramsType)
		guardScope := compileScope{
			vars:           transVars,
			nativeTypes:    actionNativeTypes,
			allowedFuncs:   allowedFuncs,
			stateFields:    stateFields,
			constantFields: constantFields,
			actionParams:   paramFields,
		}
		if guardExpr != "" {
			if err := checkCELExpr("action "+name+".guard", guardExpr, guardScope, expectBool); err != nil {
				allErrs = append(allErrs, err)
			}
		}

		bindVars := cloneVarMap(transVars)
		for _, b := range resolvedBindings {
			if !identRE.MatchString(b.Name) {
				allErrs = append(allErrs, fmt.Errorf("action %q: invalid binding name %q", name, b.Name))
			}
			if hasCanvas && (b.Name == "canvas" || b.Name == "next_state") {
				allErrs = append(allErrs, fmt.Errorf("action %q: binding %q cannot shadow reserved name", name, b.Name))
			}
			if _, exists := bindVars[b.Name]; exists {
				allErrs = append(allErrs, fmt.Errorf("action %q: binding %q shadows an existing name in scope", name, b.Name))
			}
			bScope := compileScope{
				vars:           bindVars,
				nativeTypes:    actionNativeTypes,
				allowedFuncs:   allowedFuncs,
				stateFields:    stateFields,
				constantFields: constantFields,
				actionParams:   paramFields,
			}
			if err := checkCELExpr("action "+name+".binding."+b.Name, b.Expr, bScope, expectAny); err != nil {
				allErrs = append(allErrs, err)
			}
			bindVars[b.Name] = cel.DynType
		}

		if strings.TrimSpace(resultExpr) != "" {
			resScope := compileScope{
				vars:           bindVars,
				nativeTypes:    actionNativeTypes,
				allowedFuncs:   allowedFuncs,
				stateFields:    stateFields,
				constantFields: constantFields,
				actionParams:   paramFields,
			}
			if err := checkCELExpr("action "+name+".result", resultExpr, resScope, expectMap); err != nil {
				allErrs = append(allErrs, err)
			}
		}

		if canvasEffectsExpr != nil {
			if !hasCanvas {
				allErrs = append(allErrs, fmt.Errorf("action %q: canvas_effects requires CanvasAPI", name))
			} else {
				ceVars := cloneVarMap(bindVars)
				ceVars["next_state"] = g.celTypeFor(g.stateType)
				ceScope := compileScope{
					vars:           ceVars,
					nativeTypes:    actionNativeTypes,
					allowedFuncs:   allowedFuncs,
					stateFields:    stateFields,
					constantFields: constantFields,
					actionParams:   paramFields,
				}
				if err := checkCELExpr("action "+name+".canvas_effects", *canvasEffectsExpr, ceScope, expectList); err != nil {
					allErrs = append(allErrs, err)
				}
			}
		}

		if resolvedOnError != nil {
			recVars := map[string]*cel.Type{
				"state":     g.celTypeFor(g.stateType),
				"initial":   g.celTypeFor(g.stateType),
				"constants": g.celTypeFor(g.constantsType),
			}
			recScope := compileScope{
				vars:           recVars,
				nativeTypes:    baseNativeTypes,
				allowedFuncs:   allowedFuncs,
				stateFields:    stateFields,
				constantFields: constantFields,
			}
			if resolvedOnError.Guard != "" {
				if err := checkCELExpr("action "+name+".on_error.guard", resolvedOnError.Guard, recScope, expectBool); err != nil {
					allErrs = append(allErrs, err)
				}
			}
			if err := checkCELExpr("action "+name+".on_error.result", resolvedOnError.Result, recScope, expectMap); err != nil {
				allErrs = append(allErrs, err)
			}
		}

		td := TransitionDefinition{
			Description:   ab.description,
			Available:     availableExpr,
			Parameters:    paramSchema,
			Guard:         guardExpr,
			Bindings:      resolvedBindings,
			Result:        resultExpr,
			CanvasEffects: canvasEffectsExpr,
			Triggering:    ab.triggering,
			Preview:       ab.preview,
			OnError:       resolvedOnError,
		}
		if ab.actor != "" && ab.actor != "player" {
			td.Actor = ab.actor
		}
		if ab.permission != "" && ab.permission != "orator" {
			td.Permission = ab.permission
		}
		transitions[name] = td
	}

	if g.bootstrapAction != "" {
		if len(g.bootstrapAction) > 80 {
			allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q exceeds maximum length of 80 characters", g.bootstrapAction))
		}
		td, exists := transitions[g.bootstrapAction]
		if !exists {
			allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q references an unknown action", g.bootstrapAction))
		} else {
			if td.Actor != "narratron" {
				allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q must have actor \"narratron\"", g.bootstrapAction))
			}
			if schemaType, ok := td.Parameters["type"]; ok && schemaType != "object" {
				allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q must accept an object parameters schema ({})", g.bootstrapAction))
			}
			if minProps, ok := td.Parameters["minProperties"]; ok {
				switch v := minProps.(type) {
				case int:
					if v > 0 {
						allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q must accept empty arguments ({})", g.bootstrapAction))
					}
				case int64:
					if v > 0 {
						allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q must accept empty arguments ({})", g.bootstrapAction))
					}
				case float64:
					if v > 0 {
						allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q must accept empty arguments ({})", g.bootstrapAction))
					}
				}
			}
			if req, ok := td.Parameters["required"]; ok {
				switch reqSlice := req.(type) {
				case []string:
					if len(reqSlice) > 0 {
						allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q must accept empty arguments ({})", g.bootstrapAction))
					}
				case []any:
					if len(reqSlice) > 0 {
						allErrs = append(allErrs, fmt.Errorf("bootstrap_action %q must accept empty arguments ({})", g.bootstrapAction))
					}
				}
			}
		}
	}

	// View / Panel / RenderedCanvas scope.
	viewVars := cloneVarMap(derivedScopeVars)
	if hasCanvas {
		viewVars["canvas"] = cel.MapType(cel.StringType, cel.DynType)
	}

	// Compile keyboard shortcuts.
	if g.keyboard != nil {
		if !hasCanvas {
			allErrs = append(allErrs, errors.New("Keyboard requires CanvasAPI"))
		}
		if len(g.keyboard.Bindings) > MaxKeyboardBindings {
			allErrs = append(allErrs, fmt.Errorf("keyboard: too many bindings (%d, max %d)", len(g.keyboard.Bindings), MaxKeyboardBindings))
		}
		kbScope := compileScope{
			vars:           viewVars,
			nativeTypes:    baseNativeTypes,
			allowedFuncs:   allowedFuncs,
			stateFields:    stateFields,
			constantFields: constantFields,
		}
		if g.keyboard.Enabled != "" {
			if err := checkCELExpr("keyboard.enabled", g.keyboard.Enabled, kbScope, expectBool); err != nil {
				allErrs = append(allErrs, err)
			}
		}
		seenIDs := map[string]bool{}
		seenKeys := map[string]bool{}
		for _, kb := range g.keyboard.Bindings {
			if kb.ID == "" || seenIDs[kb.ID] {
				allErrs = append(allErrs, fmt.Errorf("keyboard: duplicate or empty binding id %q", kb.ID))
			}
			seenIDs[kb.ID] = true
			normKey, err := normalizeKey(kb.Key)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("keyboard binding %q: %w", kb.ID, err))
			} else if seenKeys[normKey] {
				allErrs = append(allErrs, fmt.Errorf("keyboard binding %q: duplicate key %q", kb.ID, normKey))
			} else {
				seenKeys[normKey] = true
			}
			if kb.Enabled != "" {
				if err := checkCELExpr("keyboard."+kb.ID+".enabled", kb.Enabled, kbScope, expectBool); err != nil {
					allErrs = append(allErrs, err)
				}
			}
			allErrs = append(allErrs, checkViewAction("keyboard."+kb.ID+".action", kb.Action, kbScope)...)
		}
	}

	// Compile presentation.
	var panelDef *PanelDefinition
	if g.renderedCanvas != nil {
		if g.renderedCanvas.Kind != "svg" || g.renderedCanvas.Repeat != nil {
			allErrs = append(allErrs, errors.New("rendered_canvas requires a single, non-repeating svg root"))
		}
		allErrs = append(allErrs, checkViewNode("rendered_canvas", *g.renderedCanvas, viewVars, baseNativeTypes, allowedFuncs, stateFields, constantFields, hasCanvas, 0)...)
	}
	if g.panel != nil {
		resolvedParams := make(map[string]string, len(g.panel.parameters)+len(g.panel.paramFns))
		for k, expr := range g.panel.parameters {
			resolvedParams[k] = expr
		}
		for k, fn := range g.panel.paramFns {
			tr, err := transpileGoFunc(fn, tctx, modeExpr)
			if err != nil {
				allErrs = append(allErrs, fmt.Errorf("panel.parameters.%s: %w", k, err))
				continue
			}
			resolvedParams[k] = tr.expr
		}
		resolvedActions := make(map[string]ViewAction, len(g.panel.actions)+len(g.panel.actionFns))
		for id, act := range g.panel.actions {
			resolvedActions[id] = act
		}
		for id, af := range g.panel.actionFns {
			var va ViewAction
			if af.hasNameFn {
				if af.nameFn == nil {
					allErrs = append(allErrs, fmt.Errorf("panel.actions.%s.name: nameFn cannot be nil", id))
					continue
				}
				tr, err := transpileGoFunc(af.nameFn, tctx, modeExpr)
				if err != nil {
					allErrs = append(allErrs, fmt.Errorf("panel.actions.%s.name: %w", id, err))
					continue
				}
				va.Name = tr.expr
			} else {
				va.Name = Lit(af.literalName)
			}
			if af.argsFn != nil {
				tr, err := transpileGoFunc(af.argsFn, tctx, modeExpr)
				if err != nil {
					allErrs = append(allErrs, fmt.Errorf("panel.actions.%s.arguments: %w", id, err))
					continue
				}
				va.Arguments = tr.expr
			}
			for _, opt := range af.opts {
				opt(&va)
			}
			resolvedActions[id] = va
		}
		if len(resolvedParams) > MaxPanelParams {
			allErrs = append(allErrs, fmt.Errorf("panel: too many parameters (%d, max %d)", len(resolvedParams), MaxPanelParams))
		}
		if len(resolvedActions) > MaxPanelActions {
			allErrs = append(allErrs, fmt.Errorf("panel: too many actions (%d, max %d)", len(resolvedActions), MaxPanelActions))
		}
		pScope := compileScope{
			vars:           viewVars,
			nativeTypes:    baseNativeTypes,
			allowedFuncs:   allowedFuncs,
			stateFields:    stateFields,
			constantFields: constantFields,
		}
		for k, expr := range resolvedParams {
			if err := checkCELExpr("panel.parameters."+k, expr, pScope, expectAny); err != nil {
				allErrs = append(allErrs, err)
			}
		}
		for id, act := range resolvedActions {
			allErrs = append(allErrs, checkViewAction("panel.actions."+id, act, pScope)...)
		}
		panelDef = &PanelDefinition{
			Parameters:  resolvedParams,
			Actions:     resolvedActions,
			paramOrder:  append([]string(nil), g.panel.paramOrder...),
			actionOrder: append([]string(nil), g.panel.actionOrder...),
		}
	}

	if len(allErrs) > 0 {
		return nil, errors.Join(allErrs...)
	}

	def := GameDefinition{
		Version:         2,
		Headless:        g.headless,
		LocalPreview:    g.localPreview,
		CanvasAPI:       g.canvasAPI,
		Keyboard:        g.keyboard,
		Instructions:    g.instructions,
		BootstrapAction: g.bootstrapAction,
		ModelState:      resolvedModelState,
		Initial:        initial,
		StateSchema:    stateSchema,
		Constants:      g.constants,
		Functions:      orderedFunctions(resolvedFunctions),
		Derived:        resolvedDerived,
		Invariants:     resolvedInvariants,
		Transitions:    transitions,
		Panel:          panelDef,
		RenderedCanvas: g.renderedCanvas,
	}

	jsonBytes, err := json.Marshal(def)
	if err != nil {
		return nil, fmt.Errorf("marshal game.json: %w", err)
	}
	if len(jsonBytes) > MaxGameBytes {
		return nil, fmt.Errorf("compiled game.json is %d bytes, exceeding Narratron's %d-byte limit", len(jsonBytes), MaxGameBytes)
	}

	return &CompiledGame{
		Definition: def,
		JSON:       jsonBytes,
	}, nil
}

func checkViewAction(path string, act ViewAction, scope compileScope) []error {
	var errs []error
	if err := checkCELExpr(path+".name", act.Name, scope, expectString); err != nil {
		errs = append(errs, err)
	}
	argsExpr := act.Arguments
	if argsExpr == "" {
		argsExpr = "{}"
	}
	if err := checkCELExpr(path+".arguments", argsExpr, scope, expectMap); err != nil {
		errs = append(errs, err)
	}
	if len(act.Confirmation) > 200 {
		errs = append(errs, fmt.Errorf("%s: confirmation exceeds 200 characters", path))
	}
	if act.Permission != "" && act.Permission != "orator" && act.Permission != "contributor" {
		errs = append(errs, fmt.Errorf("%s: invalid permission %q", path, act.Permission))
	}
	return errs
}

func checkViewNode(
	path string,
	node ViewNode,
	vars map[string]*cel.Type,
	nativeTypes []reflect.Type,
	allowedFuncs map[string]int,
	stateFields map[string]bool,
	constantFields map[string]bool,
	hasCanvas bool,
	depth int,
) []error {
	var errs []error
	if depth > MaxViewDepth {
		return []error{fmt.Errorf("%s: view nesting depth exceeds %d", path, MaxViewDepth)}
	}
	if !allowedCanvasSceneKinds[node.Kind] {
		errs = append(errs, fmt.Errorf("%s: unsupported rendered_canvas node kind %q", path, node.Kind))
	}
	if len(node.Props) > MaxViewProps {
		errs = append(errs, fmt.Errorf("%s: too many props (%d, max %d)", path, len(node.Props), MaxViewProps))
	}
	if len(node.Children) > MaxViewChildren {
		errs = append(errs, fmt.Errorf("%s: too many children (%d, max %d)", path, len(node.Children), MaxViewChildren))
	}

	nodeVars := vars
	if node.Repeat != nil {
		scope := compileScope{
			vars:           vars,
			nativeTypes:    nativeTypes,
			allowedFuncs:   allowedFuncs,
			stateFields:    stateFields,
			constantFields: constantFields,
		}
		if err := checkCELExpr(path+".repeat", *node.Repeat, scope, expectList); err != nil {
			errs = append(errs, err)
		}
		binding := node.Binding
		if binding == "" {
			binding = "item"
		}
		if !identRE.MatchString(binding) {
			errs = append(errs, fmt.Errorf("%s: invalid repeat binding %q", path, binding))
		}
		if hasCanvas && (binding == "canvas" || binding == "next_state") {
			errs = append(errs, fmt.Errorf("%s: repeat binding %q cannot shadow reserved name", path, binding))
		}
		nodeVars = cloneVarMap(vars)
		nodeVars[binding] = cel.DynType
	}

	nodeScope := compileScope{
		vars:           nodeVars,
		nativeTypes:    nativeTypes,
		allowedFuncs:   allowedFuncs,
		stateFields:    stateFields,
		constantFields: constantFields,
	}
	for k, expr := range node.Props {
		if err := checkCELExpr(path+".props."+k, expr, nodeScope, expectAny); err != nil {
			errs = append(errs, err)
		}
	}
	for i, child := range node.Children {
		childPath := fmt.Sprintf("%s.children[%d]", path, i)
		errs = append(errs, checkViewNode(childPath, child, nodeVars, nativeTypes, allowedFuncs, stateFields, constantFields, hasCanvas, depth+1)...)
	}
	return errs
}

func checkCELExpr(location string, source string, scope compileScope, expected expectedType) error {
	if strings.TrimSpace(source) == "" {
		return fmt.Errorf("%s: CEL expression cannot be empty", location)
	}
	if len(source) > MaxExprChars {
		return fmt.Errorf("%s: CEL expression is %d chars (max %d)", location, len(source), MaxExprChars)
	}

	opts := []cel.EnvOption{
		cel.ParserExpressionSizeLimit(MaxExprChars),
		cel.ExpressionNodeLimit(MaxASTNodes),
		cel.Function("int", cel.Overload("bool_to_int", []*cel.Type{cel.BoolType}, cel.IntType,
			cel.UnaryBinding(func(v ref.Val) ref.Val { return types.Int(0) }))),
		cel.Function("random_int", cel.Overload("game_random_int", []*cel.Type{cel.IntType, cel.IntType}, cel.IntType,
			cel.BinaryBinding(func(a, b ref.Val) ref.Val { return types.Int(0) }))),
	}
	if len(scope.nativeTypes) > 0 {
		ntArgs := make([]any, 0, len(scope.nativeTypes)+1)
		ntArgs = append(ntArgs, ext.ParseStructTag("json"))
		inOverloads := make([]cel.FunctionOpt, 0, len(scope.nativeTypes))
		for _, rt := range scope.nativeTypes {
			ntArgs = append(ntArgs, rt)
			typeName := nativeObjectTypeName(rt)
			safeName := strings.ReplaceAll(typeName, ".", "_")
			inOverloads = append(inOverloads, cel.Overload(
				"in_native_"+safeName,
				[]*cel.Type{cel.StringType, cel.ObjectType(typeName)},
				cel.BoolType,
				cel.BinaryBinding(func(a, b ref.Val) ref.Val { return types.False }),
			))
		}
		opts = append(opts, ext.NativeTypes(ntArgs...))
		opts = append(opts, cel.Function(operators.In, inOverloads...))
	}
	for name, t := range scope.vars {
		opts = append(opts, cel.Variable(name, t))
	}
	for fnName, arity := range scope.allowedFuncs {
		if builtinFunctions[fnName] {
			continue
		}
		args := make([]*cel.Type, arity)
		for i := range args {
			args[i] = cel.DynType
		}
		opts = append(opts, cel.Function(fnName, cel.Overload("game_"+fnName, args, cel.DynType)))
	}

	env, err := cel.NewEnv(opts...)
	if err != nil {
		return fmt.Errorf("%s: internal CEL env error: %w", location, err)
	}

	checkedAST, issues := env.Compile(source)
	var navAST ast.Expr
	if issues != nil && issues.Err() != nil {
		if !allIssuesAreNativeMapInterop(issues, scope.nativeTypes) {
			return fmt.Errorf("%s: CEL compile error: %w\n  expr: %s", location, issues.Err(), source)
		}
		parsedAST, parseIssues := env.Parse(source)
		if parseIssues != nil && parseIssues.Err() != nil {
			return fmt.Errorf("%s: CEL parse error: %w\n  expr: %s", location, parseIssues.Err(), source)
		}
		navAST = parsedAST.NativeRep().Expr()
	} else {
		navAST = checkedAST.NativeRep().Expr()
	}

	// Check return type when constrained.
	if checkedAST != nil {
		outType := checkedAST.OutputType()
		if outType != cel.DynType {
			switch expected {
			case expectBool:
				if outType != cel.BoolType {
					return fmt.Errorf("%s: expected bool expression, got %s", location, outType)
				}
			case expectMap:
				if outType.Kind() != cel.MapKind && outType.Kind() != cel.StructKind {
					return fmt.Errorf("%s: expected map expression, got %s", location, outType)
				}
			case expectList:
				if outType.Kind() != cel.ListKind {
					return fmt.Errorf("%s: expected list expression, got %s", location, outType)
				}
			case expectString:
				if outType != cel.StringType {
					return fmt.Errorf("%s: expected string expression, got %s", location, outType)
				}
			}
		}
	}

	// Walk AST to enforce Narratron's function/method/struct allowlist and field-name checks.
	var astErrs []error
	visitor := ast.NewExprVisitor(func(e ast.Expr) {
		switch e.Kind() {
		case ast.StructKind:
			astErrs = append(astErrs, fmt.Errorf("%s: CEL object construction is not supported", location))
		case ast.CallKind:
			call := e.AsCall()
			fn := call.FunctionName()
			if call.IsMemberFunction() {
				if !allowedMethods[fn] {
					astErrs = append(astErrs, fmt.Errorf("%s: unsupported CEL method %q", location, fn))
				}
			} else if !allowedOperators[fn] {
				if _, ok := scope.allowedFuncs[fn]; !ok {
					astErrs = append(astErrs, fmt.Errorf("%s: unsupported CEL function %q", location, fn))
				}
			}
		case ast.SelectKind:
			sel := e.AsSelect()
			if sel.Operand().Kind() == ast.IdentKind {
				root := sel.Operand().AsIdent()
				field := sel.FieldName()
				switch root {
				case "state", "initial", "next_state":
					if !scope.stateFields[field] {
						astErrs = append(astErrs, fmt.Errorf("%s: unknown state variable %s.%s", location, root, field))
					}
				case "constants":
					if !scope.constantFields[field] {
						astErrs = append(astErrs, fmt.Errorf("%s: unknown constant constants.%s", location, field))
					}
				case "action":
					if scope.actionParams != nil && !scope.actionParams[field] {
						astErrs = append(astErrs, fmt.Errorf("%s: unknown action parameter action.%s", location, field))
					}
				case "user":
					if field != "username" {
						astErrs = append(astErrs, fmt.Errorf("%s: user only exposes user.username, not user.%s", location, field))
					}
				}
			}
		}
	})
	ast.PostOrderVisit(navAST, visitor)

	if len(astErrs) > 0 {
		return errors.Join(astErrs...)
	}
	return nil
}

// allIssuesAreNativeMapInterop reports whether every CEL compile error is strictly a
// mismatch between a registered ext.NativeTypes Go struct and a CEL map(string, ...)
// literal in a ternary (_?_:_) or list concatenation (_+_), or a null equality check
// against a scalar kind for which a registered struct exposes a nullable pointer field
// (*int, *string, *bool). In Narratron's runtime, structs are CEL maps and pointer
// fields may be null, so those expressions execute cleanly at runtime.
func allIssuesAreNativeMapInterop(issues *cel.Issues, nativeTypes []reflect.Type) bool {
	if issues == nil || len(nativeTypes) == 0 {
		return false
	}
	errs := issues.Errors()
	if len(errs) == 0 {
		return false
	}
	known := make([]string, 0, len(nativeTypes))
	for _, rt := range nativeTypes {
		known = append(known, nativeObjectTypeName(rt))
	}
	nullableScalars := collectNullableScalarKinds(nativeTypes)
	for _, e := range errs {
		msg := e.Message
		isEq := strings.HasPrefix(msg, "found no matching overload for '_==_' applied to ") ||
			strings.HasPrefix(msg, "found no matching overload for '_!=_' applied to ")
		if isEq && strings.Contains(msg, "null") {
			matchedScalar := false
			for kind := range nullableScalars {
				if strings.Contains(msg, "("+kind+", null)") || strings.Contains(msg, "(null, "+kind+")") {
					matchedScalar = true
					break
				}
			}
			if matchedScalar {
				continue
			}
		}
		isCond := strings.HasPrefix(msg, "found no matching overload for '_?_:_' applied to ")
		isAdd := strings.HasPrefix(msg, "found no matching overload for '_+_' applied to ")
		if !isCond && !isAdd {
			return false
		}
		if isCond && (strings.Contains(msg, ", null)") || strings.Contains(msg, ", null, ")) {
			if strings.Contains(msg, "map(string, ") {
				continue
			}
			matchedNullBranch := false
			for kind := range nullableScalars {
				if strings.Contains(msg, ", "+kind+", null)") || strings.Contains(msg, ", null, "+kind+")") {
					matchedNullBranch = true
					break
				}
			}
			if !matchedNullBranch {
				for _, name := range known {
					if strings.Contains(msg, name) {
						matchedNullBranch = true
						break
					}
				}
			}
			if matchedNullBranch {
				continue
			}
		}
		if !strings.Contains(msg, "map(string, ") {
			return false
		}
		if isAdd && !strings.Contains(msg, "list(map(string, ") {
			return false
		}
		matchedNative := false
		for _, name := range known {
			if isCond && strings.Contains(msg, name) {
				matchedNative = true
				break
			}
			if isAdd && strings.Contains(msg, "list("+name+")") {
				matchedNative = true
				break
			}
		}
		if !matchedNative {
			return false
		}
	}
	return true
}

func collectNullableScalarKinds(nativeTypes []reflect.Type) map[string]bool {
	out := map[string]bool{}
	for _, rt := range nativeTypes {
		if rt.Kind() == reflect.Pointer {
			rt = rt.Elem()
		}
		if rt.Kind() != reflect.Struct {
			continue
		}
		for i := 0; i < rt.NumField(); i++ {
			f := rt.Field(i)
			if !f.IsExported() || f.Type.Kind() != reflect.Pointer {
				continue
			}
			switch f.Type.Elem().Kind() {
			case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64,
				reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
				out["int"] = true
			case reflect.String:
				out["string"] = true
			case reflect.Bool:
				out["bool"] = true
			}
		}
	}
	return out
}

func cloneVarMap(src map[string]*cel.Type) map[string]*cel.Type {
	out := make(map[string]*cel.Type, len(src))
	for k, v := range src {
		out[k] = v
	}
	return out
}

func normalizeKey(key string) (string, error) {
	switch key {
	case "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Enter", " ":
		return key, nil
	}
	if len(key) == 1 {
		c := key[0]
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') {
			return strings.ToLower(key), nil
		}
	}
	return "", fmt.Errorf("unsupported game shortcut key %q", key)
}
