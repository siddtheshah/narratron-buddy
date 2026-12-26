package gamesdk

import (
	"encoding/json"
	"fmt"
	"go/ast"
	"go/constant"
	"go/token"
	"go/types"
	"path/filepath"
	"reflect"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"

	"cel.dev/cel-go/cel"
	"cel.dev/cel-go/parser"
	"golang.org/x/tools/go/packages"
)

const gamesdkPkgPath = "narratron/game_engine/gamesdk"

var (
	pkgCacheMu sync.Mutex
	pkgCache   = map[string][]*packages.Package{}
)

func loadPackagesForDir(dir string) ([]*packages.Package, error) {
	absDir, err := filepath.Abs(dir)
	if err != nil {
		return nil, err
	}
	pkgCacheMu.Lock()
	if cached, ok := pkgCache[absDir]; ok {
		pkgCacheMu.Unlock()
		return cached, nil
	}
	pkgCacheMu.Unlock()

	cfg := &packages.Config{
		Mode:  packages.NeedName | packages.NeedFiles | packages.NeedSyntax | packages.NeedTypes | packages.NeedTypesInfo,
		Dir:   absDir,
		Tests: true,
	}
	pkgs, err := packages.Load(cfg, ".")
	if err != nil {
		return nil, fmt.Errorf("load Go package in %s: %w", absDir, err)
	}
	var errs []string
	for _, p := range pkgs {
		for _, e := range p.Errors {
			errs = append(errs, e.Error())
		}
	}
	if len(errs) > 0 {
		return nil, fmt.Errorf("Go package errors in %s:\n%s", absDir, strings.Join(errs, "\n"))
	}

	pkgCacheMu.Lock()
	pkgCache[absDir] = pkgs
	pkgCacheMu.Unlock()
	return pkgs, nil
}

type locatedFunc struct {
	pkg      *packages.Package
	funcType *ast.FuncType
	body     *ast.BlockStmt
	name     string
	file     string
	line     int
}

func locateFunc(fn any) (*locatedFunc, error) {
	rv := reflect.ValueOf(fn)
	if !rv.IsValid() || rv.Kind() != reflect.Func {
		return nil, fmt.Errorf("expected a Go function, got %T", fn)
	}
	pc := rv.Pointer()
	rf := runtime.FuncForPC(pc)
	if rf == nil {
		return nil, fmt.Errorf("could not resolve Go function metadata for %T", fn)
	}
	file, line := rf.FileLine(pc)
	if file == "" {
		return nil, fmt.Errorf("could not determine source file for function %s", rf.Name())
	}
	cleanFile := filepath.Clean(file)
	pkgs, err := loadPackagesForDir(filepath.Dir(cleanFile))
	if err != nil {
		return nil, err
	}

	// Choose the package containing cleanFile (preferring the test variant if it includes the file).
	var chosenPkg *packages.Package
	var chosenFile *ast.File
	for _, p := range pkgs {
		for _, f := range p.Syntax {
			pos := p.Fset.Position(f.Pos())
			if filepath.Clean(pos.Filename) == cleanFile {
				if chosenPkg == nil || len(p.Syntax) > len(chosenPkg.Syntax) {
					chosenPkg = p
					chosenFile = f
				}
			}
		}
	}
	if chosenPkg == nil || chosenFile == nil {
		return nil, fmt.Errorf("could not find AST for %s (%s:%d)", rf.Name(), cleanFile, line)
	}

	// Determine whether fn is a closure (".funcN") or a named declaration.
	fullName := rf.Name()
	shortName := fullName
	if idx := strings.LastIndex(shortName, "/"); idx >= 0 {
		shortName = shortName[idx+1:]
	}
	isClosure := strings.Contains(shortName, ".func")

	if isClosure {
		var matches []*ast.FuncLit
		ast.Inspect(chosenFile, func(n ast.Node) bool {
			lit, ok := n.(*ast.FuncLit)
			if !ok {
				return true
			}
			startLine := chosenPkg.Fset.Position(lit.Pos()).Line
			if startLine == line {
				matches = append(matches, lit)
			}
			return true
		})
		if len(matches) == 1 {
			return &locatedFunc{
				pkg:      chosenPkg,
				funcType: matches[0].Type,
				body:     matches[0].Body,
				name:     shortName,
				file:     cleanFile,
				line:     line,
			}, nil
		}
		if len(matches) > 1 {
			return nil, fmt.Errorf("%s:%d: multiple function literals on the same line; put each closure on its own line or use a named function", cleanFile, line)
		}
	}

	// Match a FuncDecl whose line range covers `line` (and prefer exact start line or name match).
	var candidate *ast.FuncDecl
	for _, decl := range chosenFile.Decls {
		fd, ok := decl.(*ast.FuncDecl)
		if !ok || fd.Body == nil {
			continue
		}
		startLine := chosenPkg.Fset.Position(fd.Pos()).Line
		endLine := chosenPkg.Fset.Position(fd.End()).Line
		if line >= startLine && line <= endLine {
			candidate = fd
			if startLine == line {
				break
			}
		}
	}
	if candidate == nil {
		return nil, fmt.Errorf("could not locate function declaration for %s at %s:%d", fullName, cleanFile, line)
	}
	return &locatedFunc{
		pkg:      chosenPkg,
		funcType: candidate.Type,
		body:     candidate.Body,
		name:     candidate.Name.Name,
		file:     cleanFile,
		line:     line,
	}, nil
}

type authorFuncMeta struct {
	celName     string
	stripParams map[int]bool // parameter indices supplied implicitly by CEL (constants / user)
}

type transpileContext struct {
	stateType     reflect.Type
	constantsType reflect.Type
	derivedType   reflect.Type
	paramsType    reflect.Type
	derivedNames  map[string]bool
	authorFuncs   map[string]authorFuncMeta // key: "<pkgPath>.<funcName>" or funcName
}

type transpileMode int

const (
	modeHelperFunc transpileMode = iota
	modeExpr
	modeTransitionResult
	modeCanvasEffects
)

type transpileResult struct {
	expr       string
	params     []string  // populated for modeHelperFunc
	bindings   []Binding // populated for modeTransitionResult
	stripIndex map[int]bool
}

type symEnv struct {
	vars          map[string]string
	structPatch   map[string]map[string]string
	structOrder   map[string][]string
	structTypes   map[string]*types.Struct
	structMutated map[string]bool
	derivedIdent  string
	emitBindings  bool
	reassigned    map[string]bool
	bindings      *[]Binding
	usedNames     map[string]bool
}

func (e *symEnv) cloneForBranch() *symEnv {
	vars := make(map[string]string, len(e.vars))
	for k, v := range e.vars {
		vars[k] = v
	}
	patches := make(map[string]map[string]string, len(e.structPatch))
	for k, m := range e.structPatch {
		cm := make(map[string]string, len(m))
		for fk, fv := range m {
			cm[fk] = fv
		}
		patches[k] = cm
	}
	orders := make(map[string][]string, len(e.structOrder))
	for k, o := range e.structOrder {
		orders[k] = append([]string(nil), o...)
	}
	stypes := make(map[string]*types.Struct, len(e.structTypes))
	for k, st := range e.structTypes {
		stypes[k] = st
	}
	mutated := make(map[string]bool, len(e.structMutated))
	for k, v := range e.structMutated {
		mutated[k] = v
	}
	return &symEnv{
		vars:          vars,
		structPatch:   patches,
		structOrder:   orders,
		structTypes:   stypes,
		structMutated: mutated,
		derivedIdent:  e.derivedIdent,
		emitBindings:  false, // Never emit transition bindings inside conditional branches.
		reassigned:    e.reassigned,
		bindings:      e.bindings,
		usedNames:     e.usedNames,
	}
}

func (e *symEnv) allocBindingName(base string) string {
	clean := base
	if !identRE.MatchString(clean) {
		clean = "v_" + clean
	}
	name := clean
	for i := 2; e.usedNames[name]; i++ {
		name = fmt.Sprintf("%s_%d", clean, i)
	}
	e.usedNames[name] = true
	return name
}

type transpiler struct {
	pkg  *packages.Package
	ctx  transpileContext
	mode transpileMode
}

func transpileGoFunc(fn any, ctx transpileContext, mode transpileMode) (*transpileResult, error) {
	loc, err := locateFunc(fn)
	if err != nil {
		return nil, err
	}
	t := &transpiler{
		pkg:  loc.pkg,
		ctx:  ctx,
		mode: mode,
	}
	return t.transpileLocated(loc)
}

func (t *transpiler) transpileLocated(loc *locatedFunc) (*transpileResult, error) {
	bindings := []Binding{}
	usedNames := map[string]bool{
		"state": true, "initial": true, "constants": true, "action": true,
		"canvas": true, "next_state": true, "user": true,
	}
	for d := range t.ctx.derivedNames {
		usedNames[d] = true
	}

	env := &symEnv{
		vars:          map[string]string{},
		structPatch:   map[string]map[string]string{},
		structOrder:   map[string][]string{},
		structTypes:   map[string]*types.Struct{},
		structMutated: map[string]bool{},
		emitBindings:  t.mode == modeTransitionResult,
		reassigned:    findReassignedVars(loc.body),
		bindings:      &bindings,
		usedNames:     usedNames,
	}

	var celParams []string
	stripIdx := map[int]bool{}
	paramPos := 0
	stateParamCount := 0

	if loc.funcType.Params != nil {
		for _, field := range loc.funcType.Params.List {
			paramType := t.pkg.TypesInfo.TypeOf(field.Type)
			names := field.Names
			if len(names) == 0 {
				paramPos++
				continue
			}
			for _, ident := range names {
				idx := paramPos
				paramPos++
				pName := ident.Name
				if pName == "_" {
					continue
				}

				if t.mode == modeHelperFunc {
					if sameGoType(paramType, t.ctx.constantsType) {
						env.vars[pName] = "constants"
						stripIdx[idx] = true
						continue
					}
					if isGamesdkType(paramType, "User") {
						env.vars[pName] = "user"
						stripIdx[idx] = true
						continue
					}
					env.vars[pName] = pName
					celParams = append(celParams, pName)
					usedNames[pName] = true
					continue
				}

				// Expression / Transition / CanvasEffects parameter binding by type.
				switch {
				case sameGoType(paramType, t.ctx.stateType):
					stateParamCount++
					root := "state"
					if pName == "initial" {
						root = "initial"
					} else if pName == "next" || pName == "nextState" || pName == "next_state" || (t.mode == modeCanvasEffects && stateParamCount == 2) {
						root = "next_state"
					}
					env.vars[pName] = root
					if st := underlyingStruct(paramType); st != nil {
						t.initStructPatch(env, pName, root, st)
					}
				case sameGoType(paramType, t.ctx.constantsType):
					env.vars[pName] = "constants"
				case sameGoType(paramType, t.ctx.paramsType):
					env.vars[pName] = "action"
				case sameGoType(paramType, t.ctx.derivedType):
					env.derivedIdent = pName
					env.vars[pName] = "__derived__"
				case isGamesdkType(paramType, "Canvas"):
					env.vars[pName] = "canvas"
				case isGamesdkType(paramType, "User"):
					env.vars[pName] = "user"
				case t.ctx.derivedNames[pName]:
					env.vars[pName] = pName
				default:
					return nil, t.errAt(ident.Pos(), "cannot map parameter %q of type %s to a Narratron CEL variable (register StateStruct/ConstantsStruct/ParamsStruct/DerivedStruct or use gamesdk.Canvas/gamesdk.User)", pName, paramType)
				}
			}
		}
	}

	expr, returned, err := t.transpileStmts(loc.body.List, env)
	if err != nil {
		return nil, err
	}
	if !returned {
		return nil, t.errAt(loc.body.End(), "function %s must return a value along all paths", loc.name)
	}

	for i := range bindings {
		bindings[i].Expr = canonicalizeCEL(bindings[i].Expr)
	}
	return &transpileResult{
		expr:       canonicalizeCEL(expr),
		params:     celParams,
		bindings:   bindings,
		stripIndex: stripIdx,
	}, nil
}

func (t *transpiler) initStructPatch(env *symEnv, varName, celRoot string, st *types.Struct) {
	fields := map[string]string{}
	order := make([]string, 0, st.NumFields())
	for i := 0; i < st.NumFields(); i++ {
		f := st.Field(i)
		if !f.Exported() {
			continue
		}
		jName, ok := jsonFieldNameFromTag(f.Name(), st.Tag(i))
		if !ok {
			continue
		}
		fields[jName] = celRoot + "." + jName
		order = append(order, jName)
	}
	env.structPatch[varName] = fields
	env.structOrder[varName] = order
	env.structTypes[varName] = st
}

func (t *transpiler) errAt(pos token.Pos, format string, args ...any) error {
	p := t.pkg.Fset.Position(pos)
	return fmt.Errorf("%s:%d: %s", filepath.Base(p.Filename), p.Line, fmt.Sprintf(format, args...))
}

func (t *transpiler) transpileStmts(stmts []ast.Stmt, env *symEnv) (string, bool, error) {
	for i, stmt := range stmts {
		switch s := stmt.(type) {
		case *ast.ReturnStmt:
			if len(s.Results) != 1 {
				return "", false, t.errAt(s.Pos(), "return statement must return exactly 1 value (got %d)", len(s.Results))
			}
			expr, err := t.transpileExpr(s.Results[0], env)
			if err != nil {
				return "", false, err
			}
			return expr, true, nil

		case *ast.AssignStmt:
			if err := t.handleAssign(s, env); err != nil {
				return "", false, err
			}

		case *ast.DeclStmt:
			if err := t.handleVarDecl(s, env); err != nil {
				return "", false, err
			}

		case *ast.IncDecStmt:
			if err := t.handleIncDec(s, env); err != nil {
				return "", false, err
			}

		case *ast.IfStmt:
			if s.Init != nil {
				if err := t.handleSimpleInit(s.Init, env); err != nil {
					return "", false, err
				}
			}
			condCEL, err := t.transpileExpr(s.Cond, env)
			if err != nil {
				return "", false, err
			}
			thenEnv := env.cloneForBranch()
			thenExpr, thenRet, err := t.transpileStmts(s.Body.List, thenEnv)
			if err != nil {
				return "", false, err
			}

			elseEnv := env.cloneForBranch()
			var elseExpr string
			var elseRet bool
			if s.Else != nil {
				switch eb := s.Else.(type) {
				case *ast.BlockStmt:
					elseExpr, elseRet, err = t.transpileStmts(eb.List, elseEnv)
				case *ast.IfStmt:
					elseExpr, elseRet, err = t.transpileStmts([]ast.Stmt{eb}, elseEnv)
				default:
					return "", false, t.errAt(s.Else.Pos(), "unsupported else branch %T", s.Else)
				}
				if err != nil {
					return "", false, err
				}
			}

			rest := stmts[i+1:]
			switch {
			case thenRet && elseRet:
				return fmt.Sprintf("(%s ? %s : %s)", condCEL, thenExpr, elseExpr), true, nil
			case thenRet && !elseRet:
				restExpr, restRet, err := t.transpileStmts(rest, elseEnv)
				if err != nil {
					return "", false, err
				}
				if !restRet {
					return "", false, t.errAt(s.Pos(), "missing return after if branch")
				}
				return fmt.Sprintf("(%s ? %s : %s)", condCEL, thenExpr, restExpr), true, nil
			case !thenRet && elseRet:
				restExpr, restRet, err := t.transpileStmts(rest, thenEnv)
				if err != nil {
					return "", false, err
				}
				if !restRet {
					return "", false, t.errAt(s.Pos(), "missing return after else branch")
				}
				return fmt.Sprintf("(%s ? %s : %s)", condCEL, restExpr, elseExpr), true, nil
			default:
				mergeBranchEnvs(env, condCEL, thenEnv, elseEnv)
			}

		case *ast.SwitchStmt:
			if s.Init != nil {
				if err := t.handleSimpleInit(s.Init, env); err != nil {
					return "", false, err
				}
			}
			var tagCEL string
			if s.Tag != nil {
				var err error
				tagCEL, err = t.transpileExpr(s.Tag, env)
				if err != nil {
					return "", false, err
				}
			}
			ifStmt, err := t.lowerSwitchToIf(s, tagCEL, env)
			if err != nil {
				return "", false, err
			}
			if ifStmt != nil {
				remaining := append([]ast.Stmt{ifStmt}, stmts[i+1:]...)
				return t.transpileStmts(remaining, env)
			}

		case *ast.BlockStmt:
			expr, ret, err := t.transpileStmts(s.List, env)
			if err != nil {
				return "", false, err
			}
			if ret {
				return expr, true, nil
			}

		case *ast.ForStmt, *ast.RangeStmt:
			return "", false, t.errAt(s.Pos(), "for loops cannot be transpiled directly to CEL; use gamesdk.Map, gamesdk.Filter, gamesdk.Exists, or gamesdk.All")

		default:
			return "", false, t.errAt(stmt.Pos(), "unsupported Go statement %T in CEL-transpiled function", stmt)
		}
	}
	return "", false, nil
}

func (t *transpiler) lowerSwitchToIf(s *ast.SwitchStmt, tagCEL string, env *symEnv) (*ast.IfStmt, error) {
	var cases []*ast.CaseClause
	var defCase *ast.CaseClause
	for _, stmt := range s.Body.List {
		cc, ok := stmt.(*ast.CaseClause)
		if !ok {
			continue
		}
		if len(cc.List) == 0 {
			defCase = cc
		} else {
			cases = append(cases, cc)
		}
	}
	if len(cases) == 0 {
		if defCase == nil {
			return nil, nil
		}
		return &ast.IfStmt{
			Cond: ast.NewIdent("true"),
			Body: &ast.BlockStmt{List: defCase.Body},
		}, nil
	}

	var tail ast.Stmt
	if defCase != nil {
		tail = &ast.BlockStmt{List: defCase.Body}
	}
	for i := len(cases) - 1; i >= 0; i-- {
		cc := cases[i]
		var cond ast.Expr
		for _, item := range cc.List {
			var part ast.Expr
			if s.Tag != nil {
				part = &ast.BinaryExpr{X: s.Tag, Op: token.EQL, Y: item}
			} else {
				part = item
			}
			if cond == nil {
				cond = part
			} else {
				cond = &ast.BinaryExpr{X: cond, Op: token.LOR, Y: part}
			}
		}
		tail = &ast.IfStmt{
			Cond: cond,
			Body: &ast.BlockStmt{List: cc.Body},
			Else: tail,
		}
	}
	_ = tagCEL
	_ = env
	return tail.(*ast.IfStmt), nil
}

func (t *transpiler) handleSimpleInit(stmt ast.Stmt, env *symEnv) error {
	switch s := stmt.(type) {
	case *ast.AssignStmt:
		return t.handleAssign(s, env)
	default:
		return t.errAt(stmt.Pos(), "unsupported init statement %T", stmt)
	}
}

func (t *transpiler) handleVarDecl(decl *ast.DeclStmt, env *symEnv) error {
	gd, ok := decl.Decl.(*ast.GenDecl)
	if !ok || gd.Tok != token.VAR {
		return t.errAt(decl.Pos(), "only var declarations are supported inside transpiled functions")
	}
	for _, spec := range gd.Specs {
		vs, ok := spec.(*ast.ValueSpec)
		if !ok {
			continue
		}
		for i, name := range vs.Names {
			if name.Name == "_" {
				continue
			}
			var valCEL string
			if i < len(vs.Values) {
				var err error
				valCEL, err = t.transpileExpr(vs.Values[i], env)
				if err != nil {
					return err
				}
			} else {
				varType := t.pkg.TypesInfo.TypeOf(name)
				var err error
				valCEL, err = zeroValueCEL(varType)
				if err != nil {
					return t.errAt(name.Pos(), "%v", err)
				}
			}
			env.vars[name.Name] = valCEL
		}
	}
	return nil
}

func (t *transpiler) handleIncDec(stmt *ast.IncDecStmt, env *symEnv) error {
	op := token.ADD_ASSIGN
	if stmt.Tok == token.DEC {
		op = token.SUB_ASSIGN
	}
	return t.handleAssign(&ast.AssignStmt{
		Lhs: []ast.Expr{stmt.X},
		Tok: op,
		Rhs: []ast.Expr{&ast.BasicLit{Kind: token.INT, Value: "1"}},
	}, env)
}

func (t *transpiler) handleAssign(stmt *ast.AssignStmt, env *symEnv) error {
	if len(stmt.Lhs) != len(stmt.Rhs) {
		return t.errAt(stmt.Pos(), "multi-value assignments are not supported in CEL transpilation")
	}
	for i := range stmt.Lhs {
		lhs := stmt.Lhs[i]
		rhs := stmt.Rhs[i]
		rhsCEL, err := t.transpileExpr(rhs, env)
		if err != nil {
			return err
		}

		if compoundOp, ok := compoundAssignOp(stmt.Tok); ok {
			lhsCEL, err := t.transpileExpr(lhs, env)
			if err != nil {
				return err
			}
			rhsCEL = fmt.Sprintf("(%s %s %s)", lhsCEL, compoundOp, rhsCEL)
		}

		switch target := lhs.(type) {
		case *ast.Ident:
			if target.Name == "_" {
				continue
			}
			// If copying a tracked struct (e.g. next := s), copy its patch table.
			if rhsIdent, ok := rhs.(*ast.Ident); ok && stmt.Tok == token.DEFINE {
				if patch, tracked := env.structPatch[rhsIdent.Name]; tracked {
					cp := make(map[string]string, len(patch))
					for k, v := range patch {
						cp[k] = v
					}
					env.structPatch[target.Name] = cp
					env.structOrder[target.Name] = append([]string(nil), env.structOrder[rhsIdent.Name]...)
					env.structTypes[target.Name] = env.structTypes[rhsIdent.Name]
					env.vars[target.Name] = env.vars[rhsIdent.Name]
					continue
				}
			}
			// Emit a transition binding for non-reassigned, non-trivial local variables in ResultFn.
			if env.emitBindings && stmt.Tok == token.DEFINE && !env.reassigned[target.Name] && !isTrivialCEL(rhsCEL) && len(*env.bindings) < MaxBindings {
				bindName := env.allocBindingName(target.Name)
				*env.bindings = append(*env.bindings, Binding{Name: bindName, Expr: rhsCEL})
				env.vars[target.Name] = bindName
			} else {
				env.vars[target.Name] = rhsCEL
				delete(env.structPatch, target.Name)
			}

		case *ast.SelectorExpr:
			rootIdent, ok := target.X.(*ast.Ident)
			if !ok {
				return t.errAt(target.Pos(), "only direct struct field assignment (e.g., s.Field = ...) is supported")
			}
			patch, tracked := env.structPatch[rootIdent.Name]
			if !tracked {
				return t.errAt(target.Pos(), "cannot mutate field on %q; only value copies of State or struct variables can be mutated", rootIdent.Name)
			}
			jName, err := structJSONField(env.structTypes[rootIdent.Name], target.Sel.Name)
			if err != nil {
				return t.errAt(target.Pos(), "%v", err)
			}
			patch[jName] = rhsCEL
			env.structMutated[rootIdent.Name] = true

		default:
			return t.errAt(lhs.Pos(), "unsupported assignment target %T (slices/maps are immutable in CEL; use gamesdk.Map to construct updated slices)", lhs)
		}
	}
	return nil
}

func mergeBranchEnvs(base *symEnv, condCEL string, thenEnv, elseEnv *symEnv) {
	for k, baseVal := range base.vars {
		tv, tok := thenEnv.vars[k]
		ev, eok := elseEnv.vars[k]
		if !tok {
			tv = baseVal
		}
		if !eok {
			ev = baseVal
		}
		if tv != ev {
			base.vars[k] = fmt.Sprintf("(%s ? %s : %s)", condCEL, tv, ev)
		}
	}
	for varName, basePatch := range base.structPatch {
		tp := thenEnv.structPatch[varName]
		ep := elseEnv.structPatch[varName]
		for field, baseVal := range basePatch {
			tv := baseVal
			if tp != nil {
				tv = tp[field]
			}
			ev := baseVal
			if ep != nil {
				ev = ep[field]
			}
			if tv != ev {
				basePatch[field] = fmt.Sprintf("(%s ? %s : %s)", condCEL, tv, ev)
				base.structMutated[varName] = true
			}
		}
		if thenEnv.structMutated[varName] || elseEnv.structMutated[varName] {
			base.structMutated[varName] = true
		}
	}
}

func (t *transpiler) transpileExpr(expr ast.Expr, env *symEnv) (string, error) {
	switch e := expr.(type) {
	case *ast.ParenExpr:
		inner, err := t.transpileExpr(e.X, env)
		if err != nil {
			return "", err
		}
		return "(" + inner + ")", nil

	case *ast.BasicLit:
		switch e.Kind {
		case token.INT, token.FLOAT:
			return e.Value, nil
		case token.STRING:
			unq, err := strconv.Unquote(e.Value)
			if err != nil {
				return "", t.errAt(e.Pos(), "invalid string literal: %v", err)
			}
			encoded, _ := json.Marshal(unq)
			return string(encoded), nil
		default:
			return "", t.errAt(e.Pos(), "unsupported literal kind %s", e.Kind)
		}

	case *ast.Ident:
		if patch, ok := env.structPatch[e.Name]; ok {
			if !env.structMutated[e.Name] {
				return env.vars[e.Name], nil
			}
			return formatStructMap(env.structOrder[e.Name], patch), nil
		}
		if v, ok := env.vars[e.Name]; ok {
			return v, nil
		}
		switch e.Name {
		case "true", "false":
			return e.Name, nil
		case "nil":
			return "null", nil
		}
		if obj := t.pkg.TypesInfo.Uses[e]; obj != nil {
			if c, ok := obj.(*types.Const); ok {
				return constantToCEL(c.Val())
			}
		}
		return "", t.errAt(e.Pos(), "unresolved identifier %q in CEL-transpiled function", e.Name)

	case *ast.UnaryExpr:
		switch e.Op {
		case token.NOT:
			x, err := t.transpileExpr(e.X, env)
			if err != nil {
				return "", err
			}
			return "!" + wrapUnary(x), nil
		case token.SUB:
			x, err := t.transpileExpr(e.X, env)
			if err != nil {
				return "", err
			}
			return "-" + wrapUnary(x), nil
		case token.ADD:
			return t.transpileExpr(e.X, env)
		case token.AND:
			// Treat &StructLit{...} as the struct map literal itself.
			return t.transpileExpr(e.X, env)
		default:
			return "", t.errAt(e.Pos(), "unsupported unary operator %s", e.Op)
		}

	case *ast.BinaryExpr:
		left, err := t.transpileExpr(e.X, env)
		if err != nil {
			return "", err
		}
		right, err := t.transpileExpr(e.Y, env)
		if err != nil {
			return "", err
		}
		op, ok := binaryOpToCEL(e.Op)
		if !ok {
			return "", t.errAt(e.Pos(), "unsupported binary operator %s", e.Op)
		}
		return fmt.Sprintf("(%s %s %s)", left, op, right), nil

	case *ast.IndexExpr:
		x, err := t.transpileExpr(e.X, env)
		if err != nil {
			return "", err
		}
		idx, err := t.transpileExpr(e.Index, env)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf("%s[%s]", x, idx), nil

	case *ast.SelectorExpr:
		// Package-level constant (e.g. pkg.MyConst).
		if obj := t.pkg.TypesInfo.Uses[e.Sel]; obj != nil {
			if c, ok := obj.(*types.Const); ok {
				return constantToCEL(c.Val())
			}
		}
		// Derived struct field access: d.AvailableCells -> availableCells.
		if xIdent, ok := e.X.(*ast.Ident); ok && xIdent.Name == env.derivedIdent {
			xType := t.pkg.TypesInfo.TypeOf(e.X)
			st := underlyingStruct(xType)
			if st == nil {
				return "", t.errAt(e.Pos(), "derived parameter %q must be a struct", xIdent.Name)
			}
			jName, err := structJSONField(st, e.Sel.Name)
			if err != nil {
				return "", t.errAt(e.Pos(), "%v", err)
			}
			return jName, nil
		}
		// Reading a field on a patched struct variable (sees latest mutations!).
		if xIdent, ok := e.X.(*ast.Ident); ok {
			if patch, tracked := env.structPatch[xIdent.Name]; tracked {
				jName, err := structJSONField(env.structTypes[xIdent.Name], e.Sel.Name)
				if err != nil {
					return "", t.errAt(e.Pos(), "%v", err)
				}
				return patch[jName], nil
			}
		}
		xCEL, err := t.transpileExpr(e.X, env)
		if err != nil {
			return "", err
		}
		xType := t.pkg.TypesInfo.TypeOf(e.X)
		st := underlyingStruct(xType)
		if st == nil {
			return "", t.errAt(e.Pos(), "selector %s on non-struct type %s", e.Sel.Name, xType)
		}
		jName, err := structJSONField(st, e.Sel.Name)
		if err != nil {
			return "", t.errAt(e.Pos(), "%v", err)
		}
		return xCEL + "." + jName, nil

	case *ast.CompositeLit:
		return t.transpileCompositeLit(e, env)

	case *ast.StarExpr:
		// Treat pointer dereference *x transparently (CEL has no pointers).
		return t.transpileExpr(e.X, env)

	case *ast.CallExpr:
		return t.transpileCall(e, env)

	default:
		return "", t.errAt(expr.Pos(), "unsupported Go expression %T in CEL transpilation", expr)
	}
}

func (t *transpiler) transpileCompositeLit(lit *ast.CompositeLit, env *symEnv) (string, error) {
	litType := t.pkg.TypesInfo.TypeOf(lit)
	if litType == nil {
		return "", t.errAt(lit.Pos(), "could not determine type of composite literal")
	}
	u := litType.Underlying()

	switch ut := u.(type) {
	case *types.Slice, *types.Array:
		elems := make([]string, len(lit.Elts))
		for i, elt := range lit.Elts {
			c, err := t.transpileExpr(elt, env)
			if err != nil {
				return "", err
			}
			elems[i] = c
		}
		return "[" + strings.Join(elems, ", ") + "]", nil

	case *types.Map:
		type kv struct{ k, v string }
		entries := make([]kv, 0, len(lit.Elts))
		for _, elt := range lit.Elts {
			kve, ok := elt.(*ast.KeyValueExpr)
			if !ok {
				return "", t.errAt(elt.Pos(), "map literal must use key: value entries")
			}
			kCEL, err := t.transpileExpr(kve.Key, env)
			if err != nil {
				return "", err
			}
			vCEL, err := t.transpileExpr(kve.Value, env)
			if err != nil {
				return "", err
			}
			entries = append(entries, kv{k: kCEL, v: vCEL})
		}
		parts := make([]string, len(entries))
		for i, e := range entries {
			parts[i] = e.k + ": " + e.v
		}
		return "{" + strings.Join(parts, ", ") + "}", nil

	case *types.Struct:
		// Populate exported non-omitempty fields with zero values first, then apply explicit fields.
		// Fields tagged json:",omitempty" are emitted only when explicitly provided in the literal.
		values := map[string]string{}
		order := make([]string, 0, ut.NumFields())
		goToJSON := map[string]string{}
		for i := 0; i < ut.NumFields(); i++ {
			f := ut.Field(i)
			if !f.Exported() {
				continue
			}
			jName, ok := jsonFieldNameFromTag(f.Name(), ut.Tag(i))
			if !ok {
				continue
			}
			order = append(order, jName)
			goToJSON[f.Name()] = jName
			if jsonOmitemptyFromTag(ut.Tag(i)) {
				continue
			}
			zv, err := zeroValueCEL(f.Type())
			if err != nil {
				return "", t.errAt(lit.Pos(), "field %s: %v", f.Name(), err)
			}
			values[jName] = zv
		}
		for i, elt := range lit.Elts {
			if kve, ok := elt.(*ast.KeyValueExpr); ok {
				keyIdent, ok := kve.Key.(*ast.Ident)
				if !ok {
					return "", t.errAt(kve.Key.Pos(), "struct literal key must be a field identifier")
				}
				jName, ok := goToJSON[keyIdent.Name]
				if !ok {
					return "", t.errAt(keyIdent.Pos(), "unknown exported field %q", keyIdent.Name)
				}
				vCEL, err := t.transpileExpr(kve.Value, env)
				if err != nil {
					return "", err
				}
				values[jName] = vCEL
			} else {
				if i >= len(order) {
					return "", t.errAt(elt.Pos(), "too many positional fields in struct literal")
				}
				vCEL, err := t.transpileExpr(elt, env)
				if err != nil {
					return "", err
				}
				values[order[i]] = vCEL
			}
		}
		presentOrder := make([]string, 0, len(values))
		for _, k := range order {
			if _, ok := values[k]; ok {
				presentOrder = append(presentOrder, k)
			}
		}
		return formatStructMap(presentOrder, values), nil

	default:
		return "", t.errAt(lit.Pos(), "unsupported composite literal type %s", litType)
	}
}

func (t *transpiler) transpileCall(call *ast.CallExpr, env *symEnv) (string, error) {
	// Unwrap generic instantiation (e.g., gamesdk.Map[int, int] -> gamesdk.Map).
	fun := call.Fun
	switch f := fun.(type) {
	case *ast.IndexExpr:
		fun = f.X
	case *ast.IndexListExpr:
		fun = f.X
	}

	// Check type conversions (e.g., int(x), bool(x)).
	if tv, ok := t.pkg.TypesInfo.Types[call.Fun]; ok && tv.IsType() {
		if len(call.Args) != 1 {
			return "", t.errAt(call.Pos(), "type conversion expects 1 argument")
		}
		argCEL, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		switch tv.Type.Underlying().String() {
		case "int", "int64":
			return fmt.Sprintf("int(%s)", argCEL), nil
		case "bool":
			return fmt.Sprintf("bool(%s)", argCEL), nil
		case "string":
			return "", t.errAt(call.Pos(), "use gamesdk.String(x) instead of string(x) to convert values to CEL strings")
		default:
			return argCEL, nil
		}
	}

	// Builtins: len, append.
	if ident, ok := fun.(*ast.Ident); ok {
		if b, isBuiltin := t.pkg.TypesInfo.Uses[ident].(*types.Builtin); isBuiltin {
			switch b.Name() {
			case "len":
				if len(call.Args) != 1 {
					return "", t.errAt(call.Pos(), "len() requires 1 argument")
				}
				argCEL, err := t.transpileExpr(call.Args[0], env)
				if err != nil {
					return "", err
				}
				return fmt.Sprintf("size(%s)", argCEL), nil
			case "append":
				if len(call.Args) < 2 {
					return "", t.errAt(call.Pos(), "append() requires at least 2 arguments")
				}
				baseCEL, err := t.transpileExpr(call.Args[0], env)
				if err != nil {
					return "", err
				}
				if call.Ellipsis.IsValid() {
					otherCEL, err := t.transpileExpr(call.Args[1], env)
					if err != nil {
						return "", err
					}
					return fmt.Sprintf("(%s + %s)", baseCEL, otherCEL), nil
				}
				added := make([]string, len(call.Args)-1)
				for i, a := range call.Args[1:] {
					c, err := t.transpileExpr(a, env)
					if err != nil {
						return "", err
					}
					added[i] = c
				}
				return fmt.Sprintf("(%s + [%s])", baseCEL, strings.Join(added, ", ")), nil
			default:
				return "", t.errAt(call.Pos(), "unsupported Go builtin %q in CEL transpilation", b.Name())
			}
		}
	}

	// Resolve called *types.Func.
	var calledFunc *types.Func
	switch f := fun.(type) {
	case *ast.Ident:
		calledFunc, _ = t.pkg.TypesInfo.Uses[f].(*types.Func)
	case *ast.SelectorExpr:
		calledFunc, _ = t.pkg.TypesInfo.Uses[f.Sel].(*types.Func)
	}
	if calledFunc == nil {
		return "", t.errAt(call.Pos(), "unsupported call expression; only gamesdk helpers, len/append, and registered FunctionFn calls are supported")
	}

	// Registered author helper function calls (checked before gamesdk helpers so tests in package gamesdk work).
	if calledFunc.Pkg() != nil {
		pkgKey := strings.TrimSuffix(calledFunc.Pkg().Path(), "_test") + "." + calledFunc.Name()
		if meta, ok := t.ctx.authorFuncs[pkgKey]; ok {
			return t.transpileAuthorCall(meta, call, env)
		}
	}
	if meta, ok := t.ctx.authorFuncs[calledFunc.Name()]; ok {
		return t.transpileAuthorCall(meta, call, env)
	}

	// gamesdk.* helper calls.
	if calledFunc.Pkg() != nil && calledFunc.Pkg().Path() == gamesdkPkgPath {
		return t.transpileGamesdkCall(calledFunc.Name(), call, env)
	}
	return "", t.errAt(call.Pos(), "function %q is not registered; register helper functions with g.FunctionFn(...) before referencing them", calledFunc.Name())
}

func (t *transpiler) transpileAuthorCall(meta authorFuncMeta, call *ast.CallExpr, env *symEnv) (string, error) {
	var args []string
	for i, arg := range call.Args {
		if meta.stripParams[i] {
			continue
		}
		c, err := t.transpileExpr(arg, env)
		if err != nil {
			return "", err
		}
		args = append(args, c)
	}
	return fmt.Sprintf("%s(%s)", meta.celName, strings.Join(args, ", ")), nil
}

func (t *transpiler) transpileGamesdkCall(name string, call *ast.CallExpr, env *symEnv) (string, error) {
	switch name {
	case "Map", "Filter", "Exists", "All":
		if len(call.Args) != 2 {
			return "", t.errAt(call.Pos(), "gamesdk.%s requires 2 arguments (slice, func)", name)
		}
		xsCEL, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		fnLit, ok := call.Args[1].(*ast.FuncLit)
		if !ok {
			return "", t.errAt(call.Args[1].Pos(), "gamesdk.%s second argument must be an inline func literal", name)
		}
		if fnLit.Type.Params == nil || len(fnLit.Type.Params.List) != 1 || len(fnLit.Type.Params.List[0].Names) != 1 {
			return "", t.errAt(fnLit.Pos(), "gamesdk.%s callback must take exactly 1 named parameter", name)
		}
		iterVar := fnLit.Type.Params.List[0].Names[0].Name
		subEnv := env.cloneForBranch()
		subEnv.vars[iterVar] = iterVar
		delete(subEnv.structPatch, iterVar)
		bodyCEL, returned, err := t.transpileStmts(fnLit.Body.List, subEnv)
		if err != nil {
			return "", err
		}
		if !returned {
			return "", t.errAt(fnLit.Pos(), "gamesdk.%s callback must return a value", name)
		}
		method := strings.ToLower(name)
		return fmt.Sprintf("%s.%s(%s, %s)", xsCEL, method, iterVar, bodyCEL), nil

	case "String", "Int", "Bool":
		if len(call.Args) != 1 {
			return "", t.errAt(call.Pos(), "gamesdk.%s requires 1 argument", name)
		}
		argCEL, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf("%s(%s)", strings.ToLower(name), argCEL), nil

	case "RandomInt":
		if len(call.Args) != 2 {
			return "", t.errAt(call.Pos(), "gamesdk.RandomInt requires 2 arguments")
		}
		lo, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		hi, err := t.transpileExpr(call.Args[1], env)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf("random_int(%s, %s)", lo, hi), nil

	case "In", "InMap":
		if len(call.Args) != 2 {
			return "", t.errAt(call.Pos(), "gamesdk.%s requires 2 arguments", name)
		}
		elem, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		col, err := t.transpileExpr(call.Args[1], env)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf("(%s in %s)", elem, col), nil

	case "HasField":
		if len(call.Args) != 2 {
			return "", t.errAt(call.Pos(), "gamesdk.HasField requires 2 arguments (obj, field)")
		}
		obj, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		field, err := t.transpileExpr(call.Args[1], env)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf("(%s in %s)", field, obj), nil

	case "Append":
		if len(call.Args) != 2 {
			return "", t.errAt(call.Pos(), "gamesdk.Append requires 2 arguments")
		}
		list, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		elem, err := t.transpileExpr(call.Args[1], env)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf("(%s + [%s])", list, elem), nil

	case "Concat":
		if len(call.Args) != 2 {
			return "", t.errAt(call.Pos(), "gamesdk.Concat requires 2 arguments")
		}
		a, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		b, err := t.transpileExpr(call.Args[1], env)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf("(%s + %s)", a, b), nil

	case "If":
		if len(call.Args) != 3 {
			return "", t.errAt(call.Pos(), "gamesdk.If requires 3 arguments (cond, thenVal, elseVal)")
		}
		cond, err := t.transpileExpr(call.Args[0], env)
		if err != nil {
			return "", err
		}
		a, err := t.transpileExpr(call.Args[1], env)
		if err != nil {
			return "", err
		}
		b, err := t.transpileExpr(call.Args[2], env)
		if err != nil {
			return "", err
		}
		return fmt.Sprintf("(%s ? %s : %s)", cond, a, b), nil

	default:
		return "", t.errAt(call.Pos(), "unsupported gamesdk helper %q in CEL transpilation", name)
	}
}

func findReassignedVars(body *ast.BlockStmt) map[string]bool {
	reassigned := map[string]bool{}
	ast.Inspect(body, func(n ast.Node) bool {
		switch s := n.(type) {
		case *ast.AssignStmt:
			if s.Tok == token.DEFINE {
				return true
			}
			for _, lhs := range s.Lhs {
				if id, ok := lhs.(*ast.Ident); ok {
					reassigned[id.Name] = true
				}
			}
		case *ast.IncDecStmt:
			if id, ok := s.X.(*ast.Ident); ok {
				reassigned[id.Name] = true
			}
		}
		return true
	})
	return reassigned
}

func isTrivialCEL(expr string) bool {
	s := strings.TrimSpace(expr)
	if s == "" || s == "true" || s == "false" || s == "null" {
		return true
	}
	if _, err := strconv.Atoi(s); err == nil {
		return true
	}
	if strings.HasPrefix(s, `"`) && strings.HasSuffix(s, `"`) && len(s) <= 24 {
		return true
	}
	return identRE.MatchString(s)
}

func wrapUnary(expr string) string {
	if strings.HasPrefix(expr, "(") && strings.HasSuffix(expr, ")") {
		return expr
	}
	if strings.ContainsAny(expr, " ?:") {
		return "(" + expr + ")"
	}
	return expr
}

func binaryOpToCEL(op token.Token) (string, bool) {
	switch op {
	case token.ADD:
		return "+", true
	case token.SUB:
		return "-", true
	case token.MUL:
		return "*", true
	case token.QUO:
		return "/", true
	case token.REM:
		return "%", true
	case token.EQL:
		return "==", true
	case token.NEQ:
		return "!=", true
	case token.LSS:
		return "<", true
	case token.LEQ:
		return "<=", true
	case token.GTR:
		return ">", true
	case token.GEQ:
		return ">=", true
	case token.LAND:
		return "&&", true
	case token.LOR:
		return "||", true
	default:
		return "", false
	}
}

func compoundAssignOp(tok token.Token) (string, bool) {
	switch tok {
	case token.ADD_ASSIGN:
		return "+", true
	case token.SUB_ASSIGN:
		return "-", true
	case token.MUL_ASSIGN:
		return "*", true
	case token.QUO_ASSIGN:
		return "/", true
	case token.REM_ASSIGN:
		return "%", true
	default:
		return "", false
	}
}

func constantToCEL(val constant.Value) (string, error) {
	switch val.Kind() {
	case constant.Bool:
		if constant.BoolVal(val) {
			return "true", nil
		}
		return "false", nil
	case constant.Int:
		i, ok := constant.Int64Val(val)
		if !ok {
			return "", fmt.Errorf("integer constant %s overflows int64", val.ExactString())
		}
		return strconv.FormatInt(i, 10), nil
	case constant.Float:
		f, _ := constant.Float64Val(val)
		return strconv.FormatFloat(f, 'g', -1, 64), nil
	case constant.String:
		encoded, _ := json.Marshal(constant.StringVal(val))
		return string(encoded), nil
	default:
		return "", fmt.Errorf("unsupported constant kind %v", val.Kind())
	}
}

func zeroValueCEL(t types.Type) (string, error) {
	switch u := t.Underlying().(type) {
	case *types.Basic:
		switch {
		case u.Info()&types.IsBoolean != 0:
			return "false", nil
		case u.Info()&types.IsInteger != 0:
			return "0", nil
		case u.Info()&types.IsFloat != 0:
			return "0.0", nil
		case u.Info()&types.IsString != 0:
			return `""`, nil
		}
	case *types.Slice, *types.Array:
		return "[]", nil
	case *types.Map:
		return "{}", nil
	case *types.Pointer:
		return "null", nil
	case *types.Struct:
		vals := map[string]string{}
		order := make([]string, 0, u.NumFields())
		for i := 0; i < u.NumFields(); i++ {
			f := u.Field(i)
			if !f.Exported() {
				continue
			}
			jName, ok := jsonFieldNameFromTag(f.Name(), u.Tag(i))
			if !ok {
				continue
			}
			zv, err := zeroValueCEL(f.Type())
			if err != nil {
				return "", err
			}
			vals[jName] = zv
			order = append(order, jName)
		}
		return formatStructMap(order, vals), nil
	}
	return "", fmt.Errorf("cannot determine CEL zero value for type %s", t)
}

func formatStructMap(order []string, values map[string]string) string {
	keys := order
	if len(keys) == 0 {
		keys = make([]string, 0, len(values))
		for k := range values {
			keys = append(keys, k)
		}
		sort.Strings(keys)
	}
	parts := make([]string, len(keys))
	for i, k := range keys {
		keyJSON, _ := json.Marshal(k)
		parts[i] = fmt.Sprintf("%s: %s", string(keyJSON), values[k])
	}
	return "{" + strings.Join(parts, ", ") + "}"
}

func jsonFieldNameFromTag(goName, rawTag string) (string, bool) {
	tag := reflect.StructTag(rawTag).Get("json")
	if tag == "-" {
		return "", false
	}
	if tag == "" {
		return goName, true
	}
	name, _, _ := strings.Cut(tag, ",")
	if name == "" {
		return goName, true
	}
	return name, true
}

func jsonOmitemptyFromTag(rawTag string) bool {
	tag := reflect.StructTag(rawTag).Get("json")
	if tag == "" || tag == "-" {
		return false
	}
	_, rest, ok := strings.Cut(tag, ",")
	if !ok {
		return false
	}
	for _, opt := range strings.Split(rest, ",") {
		if strings.TrimSpace(opt) == "omitempty" {
			return true
		}
	}
	return false
}

func structJSONField(st *types.Struct, goFieldName string) (string, error) {
	if st == nil {
		return "", fmt.Errorf("cannot resolve field %q on nil struct", goFieldName)
	}
	for i := 0; i < st.NumFields(); i++ {
		f := st.Field(i)
		if f.Name() == goFieldName {
			jName, ok := jsonFieldNameFromTag(f.Name(), st.Tag(i))
			if !ok {
				return "", fmt.Errorf("field %q is hidden by json:\"-\"", goFieldName)
			}
			return jName, nil
		}
	}
	return "", fmt.Errorf("struct has no field %q", goFieldName)
}

func underlyingStruct(t types.Type) *types.Struct {
	if t == nil {
		return nil
	}
	if p, ok := t.(*types.Pointer); ok {
		t = p.Elem()
	}
	st, _ := t.Underlying().(*types.Struct)
	return st
}

func sameGoType(goType types.Type, rt reflect.Type) bool {
	if goType == nil || rt == nil {
		return false
	}
	for rt.Kind() == reflect.Pointer {
		rt = rt.Elem()
	}
	if p, ok := goType.(*types.Pointer); ok {
		goType = p.Elem()
	}
	named, ok := goType.(*types.Named)
	if !ok {
		return false
	}
	obj := named.Obj()
	if obj.Name() != rt.Name() {
		return false
	}
	rtPkg := strings.TrimSuffix(rt.PkgPath(), "_test")
	if obj.Pkg() == nil {
		return rtPkg == ""
	}
	goPkg := strings.TrimSuffix(obj.Pkg().Path(), "_test")
	if (rtPkg == "" || rtPkg == "main") && obj.Pkg().Name() == "main" {
		return true
	}
	return goPkg == rtPkg
}

func isGamesdkType(goType types.Type, name string) bool {
	if goType == nil {
		return false
	}
	if p, ok := goType.(*types.Pointer); ok {
		goType = p.Elem()
	}
	named, ok := goType.(*types.Named)
	if !ok {
		return false
	}
	obj := named.Obj()
	return obj.Name() == name && obj.Pkg() != nil && strings.TrimSuffix(obj.Pkg().Path(), "_test") == gamesdkPkgPath
}

var (
	unparseEnvOnce sync.Once
	unparseEnv     *cel.Env
)

// CanonicalizeCEL parses a CEL expression with macro call tracking and unparses it
// into canonical form with minimal precedence-preserving parentheses.
func CanonicalizeCEL(expr string) (string, error) {
	unparseEnvOnce.Do(func() {
		unparseEnv, _ = cel.NewEnv(cel.EnableMacroCallTracking())
	})
	if unparseEnv == nil {
		return expr, nil
	}
	parsed, issues := unparseEnv.Parse(expr)
	if issues != nil && issues.Err() != nil {
		return "", issues.Err()
	}
	out, err := parser.Unparse(parsed.NativeRep().Expr(), parsed.NativeRep().SourceInfo(), parser.WrapOnColumn(10000))
	if err != nil {
		return "", err
	}
	return stripRedundantTernaryParens(out), nil
}

// stripRedundantTernaryParens removes parentheses emitted by cel-go's Unparse that
// wrap a non-ternary expression in a standalone delimiter context (e.g., ternary
// condition/branches like `(k == "def") ? v : x` or `c ? ("a" + b) : ""`), reducing
// Lark subtree counts in Narratron's Python CEL runtime without altering precedence.
func stripRedundantTernaryParens(src string) string {
	// Loop to a fixed point in case stripping an outer pair exposes an inner one.
	cur := src
	for {
		next := stripRedundantParensPass(cur)
		if next == cur {
			return cur
		}
		cur = next
	}
}

func stripRedundantParensPass(src string) string {
	// Compute matching parens while skipping string literals.
	n := len(src)
	match := make([]int, n)
	for i := range match {
		match[i] = -1
	}
	var stack []int
	inStr := byte(0)
	for i := 0; i < n; i++ {
		c := src[i]
		if inStr != 0 {
			if c == '\\' {
				i++
				continue
			}
			if c == inStr {
				inStr = 0
			}
			continue
		}
		if c == '"' || c == '\'' {
			inStr = c
			continue
		}
		if c == '(' {
			stack = append(stack, i)
		} else if c == ')' && len(stack) > 0 {
			open := stack[len(stack)-1]
			stack = stack[:len(stack)-1]
			match[open] = i
		}
	}

	drop := make([]bool, n)
	for open := 0; open < n; open++ {
		closeIdx := match[open]
		if closeIdx < 0 {
			continue
		}
		if !isSafeStripBoundary(src, open, closeIdx) {
			continue
		}
		if hasTopLevelTernaryOrSep(src[open+1 : closeIdx]) {
			continue
		}
		drop[open] = true
		drop[closeIdx] = true
	}

	var b strings.Builder
	b.Grow(n)
	for i := 0; i < n; i++ {
		if !drop[i] {
			b.WriteByte(src[i])
		}
	}
	return b.String()
}

func isSafeStripBoundary(src string, open, closeIdx int) bool {
	// Check non-whitespace char immediately before `(`.
	prev := open - 1
	for prev >= 0 && (src[prev] == ' ' || src[prev] == '\t' || src[prev] == '\n') {
		prev--
	}
	prevOK := prev < 0 || strings.ContainsRune("([{,?:", rune(src[prev]))
	// Check non-whitespace char immediately after `)`.
	next := closeIdx + 1
	for next < len(src) && (src[next] == ' ' || src[next] == '\t' || src[next] == '\n') {
		next++
	}
	nextOK := next >= len(src) || strings.ContainsRune(")]},?:", rune(src[next]))
	if !prevOK || !nextOK {
		return false
	}
	// Require at least one side to be a ternary delimiter (`?` or `:`) or start/end/comma/brace.
	if prev >= 0 && src[prev] == '(' && next < len(src) && src[next] == ')' {
		return true
	}
	return prev < 0 || next >= len(src) ||
		strings.ContainsRune("?,:[]{}", rune(src[prev])) ||
		strings.ContainsRune("?,:[]{}", rune(src[next]))
}

func hasTopLevelTernaryOrSep(inner string) bool {
	depth := 0
	inStr := byte(0)
	for i := 0; i < len(inner); i++ {
		c := inner[i]
		if inStr != 0 {
			if c == '\\' {
				i++
				continue
			}
			if c == inStr {
				inStr = 0
			}
			continue
		}
		if c == '"' || c == '\'' {
			inStr = c
			continue
		}
		switch c {
		case '(', '[', '{':
			depth++
		case ')', ']', '}':
			if depth > 0 {
				depth--
			}
		case '?', ':', ',':
			if depth == 0 {
				return true
			}
		}
	}
	return false
}

func canonicalizeCEL(expr string) string {
	out, err := CanonicalizeCEL(expr)
	if err != nil {
		return expr
	}
	return out
}
