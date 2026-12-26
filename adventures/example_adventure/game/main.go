package main

import (
	"flag"
	"fmt"
	"os"

	"narratron/game_engine/gamesdk"
)

const (
	Empty     = 0
	Red       = 1
	Ivory     = -1
	RedKing   = 2
	IvoryKing = -2
)

// State is the single source of truth for Checkers initial state, state_schema,
// Go type-checking, unit testing, and transpiled CEL field names.
type State struct {
	Board    []int  `json:"board" schema:"fixedLen=64,itemEnum=-2|-1|0|1|2"`
	Turn     int    `json:"turn" schema:"enum=-1|1"`
	Forced   int    `json:"forced" schema:"min=-1,max=63"`
	Winner   int    `json:"winner" schema:"enum=-1|0|1"`
	Draw     bool   `json:"draw"`
	Quiet    int    `json:"quiet" schema:"min=0,max=80"`
	Selected int    `json:"selected" schema:"min=-1,max=63"`
	Receipt  string `json:"receipt" schema:"maxLen=300"`
}

type Edge struct {
	Source int  `json:"source"`
	Target int  `json:"target"`
	Middle int  `json:"middle"`
	DR     int  `json:"dr"`
	Jump   bool `json:"jump"`
}

type Constants struct {
	Indices []int    `json:"indices"`
	Files   []string `json:"files"`
	Edges   []Edge   `json:"edges"`
}

type Derived struct {
	Moves   []Edge `json:"moves"`
	Sources []int  `json:"sources"`
	Targets []int  `json:"targets"`
}

type SelectParams struct {
	Index int `json:"index" schema:"min=0,max=63"`
}

type MoveParams struct {
	Source int `json:"source" schema:"min=0,max=63"`
	Target int `json:"target" schema:"min=0,max=63"`
}

type CellView struct {
	Label      string         `json:"label"`
	Disabled   bool           `json:"disabled"`
	Unselected bool           `json:"unselected"`
	NotTarget  bool           `json:"not_target"`
	NotRed     bool           `json:"not_red"`
	NotIvory   bool           `json:"not_ivory"`
	Symbol     string         `json:"symbol"`
	Action     string         `json:"action"`
	Args       map[string]any `json:"args"`
}

type LegalMoveView struct {
	Source int    `json:"source"`
	Target int    `json:"target"`
	From   string `json:"from"`
	To     string `json:"to"`
	Jump   bool   `json:"jump"`
}

type ModelProjection struct {
	Board      []int           `json:"board"`
	Turn       int             `json:"turn"`
	TurnName   string          `json:"turn_name"`
	Winner     int             `json:"winner"`
	Draw       bool            `json:"draw"`
	Receipt    string          `json:"receipt"`
	RedCount   int             `json:"red_count"`
	IvoryCount int             `json:"ivory_count"`
	LegalMoves []LegalMoveView `json:"legal_moves"`
}

func initialState() State {
	return State{
		Board: []int{
			0, -1, 0, -1, 0, -1, 0, -1,
			-1, 0, -1, 0, -1, 0, -1, 0,
			0, -1, 0, -1, 0, -1, 0, -1,
			0, 0, 0, 0, 0, 0, 0, 0,
			0, 0, 0, 0, 0, 0, 0, 0,
			1, 0, 1, 0, 1, 0, 1, 0,
			0, 1, 0, 1, 0, 1, 0, 1,
			1, 0, 1, 0, 1, 0, 1, 0,
		},
		Turn:     Red,
		Forced:   -1,
		Winner:   Empty,
		Draw:     false,
		Quiet:    0,
		Selected: -1,
		Receipt:  "Select a piece to begin.",
	}
}

// buildEdges generates all 170 legal step and jump edges for an 8x8 checkers board.
func buildEdges() []Edge {
	var edges []Edge
	for r := 0; r < 8; r++ {
		for c := 0; c < 8; c++ {
			if (r+c)%2 != 1 {
				continue
			}
			src := r*8 + c
			for _, dr := range []int{1, -1} {
				for _, dc := range []int{1, -1} {
					nr, nc := r+dr, c+dc
					if nr >= 0 && nr < 8 && nc >= 0 && nc < 8 {
						edges = append(edges, Edge{Source: src, Target: nr*8 + nc, Middle: -1, DR: dr, Jump: false})
					}
				}
			}
			for _, dr := range []int{2, -2} {
				for _, dc := range []int{2, -2} {
					nr, nc := r+dr, c+dc
					if nr >= 0 && nr < 8 && nc >= 0 && nc < 8 {
						mid := (r+dr/2)*8 + (c + dc/2)
						edges = append(edges, Edge{Source: src, Target: nr*8 + nc, Middle: mid, DR: dr, Jump: true})
					}
				}
			}
		}
	}
	return edges
}

func gameConstants() Constants {
	return Constants{
		Indices: gamesdk.Range(64),
		Files:   []string{"a", "b", "c", "d", "e", "f", "g", "h"},
		Edges:   buildEdges(),
	}
}

// --- Pure Go helper functions (transpiled to CEL `functions`) ---

func candidates(c Constants, board []int, side int, forced int) []Edge {
	own := gamesdk.Filter(c.Edges, func(m Edge) bool { return board[m.Source]*side > 0 })
	open := gamesdk.Filter(own, func(m Edge) bool { return board[m.Target] == 0 })
	forcedOK := gamesdk.Filter(open, func(m Edge) bool { return forced < 0 || (m.Source == forced && m.Jump) })
	return gamesdk.Filter(forcedOK, func(m Edge) bool {
		return (board[m.Source] == RedKing || board[m.Source] == IvoryKing ||
			m.DR == gamesdk.If(m.Jump, -2*side, -side)) &&
			(!m.Jump || board[m.Middle]*side < 0)
	})
}

func prioritize(moves []Edge) []Edge {
	if gamesdk.Exists(moves, func(m Edge) bool { return m.Jump }) {
		return gamesdk.Filter(moves, func(m Edge) bool { return m.Jump })
	}
	return moves
}

func legal(c Constants, board []int, side int, forced int) []Edge {
	return prioritize(candidates(c, board, side, forced))
}

func sideName(side int) string {
	if side == Red {
		return "Red"
	}
	return "Ivory"
}

func coordinate(c Constants, index int) string {
	return c.Files[index%8] + gamesdk.String(8-index/8)
}

// --- Derived & Invariants ---

func derivedMoves(s State, c Constants) []Edge {
	if s.Winner != 0 || s.Draw {
		return []Edge{}
	}
	return legal(c, s.Board, s.Turn, s.Forced)
}

func derivedSources(d Derived) []int {
	return gamesdk.Map(d.Moves, func(m Edge) int { return m.Source })
}

func derivedTargets(s State, d Derived) []int {
	filtered := gamesdk.Filter(d.Moves, func(m Edge) bool { return m.Source == s.Selected })
	return gamesdk.Map(filtered, func(m Edge) int { return m.Target })
}

func invDarkSquaresOnly(s State, c Constants) bool {
	return gamesdk.All(c.Indices, func(i int) bool {
		return s.Board[i] == 0 || (i/8+i%8)%2 == 1
	})
}

// --- Transitions ---

func requestNarratronAction(s State) State {
	return s
}

func selectGuard(d Derived, a SelectParams) bool {
	return gamesdk.Exists(d.Moves, func(m Edge) bool { return m.Source == a.Index })
}

func selectPiece(s State, a SelectParams) State {
	s.Selected = gamesdk.If(s.Selected == a.Index, -1, a.Index)
	return s
}

func moveGuard(d Derived, a MoveParams) bool {
	return gamesdk.Exists(d.Moves, func(m Edge) bool {
		return m.Source == a.Source && m.Target == a.Target
	})
}

func applyPlayerMove(s State, c Constants, d Derived, a MoveParams) State {
	chosen := gamesdk.Filter(d.Moves, func(m Edge) bool {
		return m.Source == a.Source && m.Target == a.Target
	})[0]
	promoted := s.Board[a.Source]*s.Board[a.Source] == 1 &&
		((s.Turn == Red && a.Target < 8) || (s.Turn == Ivory && a.Target >= 56))
	board := gamesdk.Map(c.Indices, func(i int) int {
		if i == a.Source || (chosen.Jump && i == chosen.Middle) {
			return Empty
		}
		if i == a.Target {
			return gamesdk.If(promoted, 2*s.Turn, s.Board[a.Source])
		}
		return s.Board[i]
	})
	continuing := gamesdk.If(chosen.Jump && !promoted, len(legal(c, board, s.Turn, a.Target)) > 0, false)
	nextTurn := gamesdk.If(continuing, s.Turn, -s.Turn)
	forced := gamesdk.If(continuing, a.Target, -1)
	won := len(legal(c, board, nextTurn, forced)) == 0
	quiet := gamesdk.If(chosen.Jump || promoted, 0, s.Quiet+1)

	s.Board = board
	s.Turn = nextTurn
	s.Forced = forced
	s.Selected = gamesdk.If(continuing, a.Target, -1)
	s.Winner = gamesdk.If(won, -nextTurn, 0)
	s.Draw = !won && quiet >= 80
	s.Quiet = quiet
	s.Receipt = coordinate(c, a.Source) + " → " + coordinate(c, a.Target) +
		gamesdk.If(chosen.Jump, " · captured a piece", "") +
		gamesdk.If(promoted, " · crowned king", "") +
		gamesdk.If(continuing, " · continue jumping", "")
	return s
}

func moveCanvasEffects(s State, next State, canvas gamesdk.Canvas) []gamesdk.PutStampEffect {
	if s.Winner == 0 && next.Winner == Red && canvas.Page != nil {
		return []gamesdk.PutStampEffect{
			{
				Op:        "put_stamp",
				Target:    gamesdk.PageTarget{PageID: canvas.Page.ID},
				Key:       "checkers-victory-crown",
				AssetID:   "stamp:crown",
				Center:    gamesdk.CanvasPoint{X: 8500, Y: 1800},
				Width:     1600,
				Rotation:  0,
				Draggable: true,
			},
		}
	}
	return []gamesdk.PutStampEffect{}
}

func resetCanvasEffects(canvas gamesdk.Canvas) []gamesdk.RemoveStampEffect {
	if canvas.Page != nil {
		return []gamesdk.RemoveStampEffect{
			{
				Op:     "remove_stamp",
				Target: gamesdk.PageTarget{PageID: canvas.Page.ID},
				Key:    "checkers-victory-crown",
			},
		}
	}
	return []gamesdk.RemoveStampEffect{}
}

func narratronAvailable(s State) bool {
	return s.Turn == Ivory && s.Winner == 0 && !s.Draw
}

func narratronMoveGuard(s State, d Derived, a MoveParams) bool {
	return s.Turn == Ivory && gamesdk.Exists(d.Moves, func(m Edge) bool {
		return m.Source == a.Source && m.Target == a.Target
	})
}

func applyNarratronMove(s State, c Constants, d Derived, a MoveParams) State {
	chosen := gamesdk.Filter(d.Moves, func(m Edge) bool {
		return m.Source == a.Source && m.Target == a.Target
	})[0]
	promoted := s.Board[a.Source]*s.Board[a.Source] == 1 &&
		((s.Turn == Red && a.Target < 8) || (s.Turn == Ivory && a.Target >= 56))
	board := gamesdk.Map(c.Indices, func(i int) int {
		if i == a.Source || (chosen.Jump && i == chosen.Middle) {
			return Empty
		}
		if i == a.Target {
			return gamesdk.If(promoted, 2*s.Turn, s.Board[a.Source])
		}
		return s.Board[i]
	})
	continuing := gamesdk.If(chosen.Jump && !promoted, len(legal(c, board, s.Turn, a.Target)) > 0, false)
	nextTurn := gamesdk.If(continuing, s.Turn, -s.Turn)
	forced := gamesdk.If(continuing, a.Target, -1)
	won := len(legal(c, board, nextTurn, forced)) == 0
	quiet := gamesdk.If(chosen.Jump || promoted, 0, s.Quiet+1)

	s.Board = board
	s.Turn = nextTurn
	s.Forced = forced
	s.Selected = -1
	s.Winner = gamesdk.If(won, -nextTurn, 0)
	s.Draw = !won && quiet >= 80
	s.Quiet = quiet
	s.Receipt = "Ivory: " + coordinate(c, a.Source) + " → " + coordinate(c, a.Target) +
		gamesdk.If(chosen.Jump, " · captured a piece", "") +
		gamesdk.If(promoted, " · crowned king", "") +
		gamesdk.If(continuing, " · continue jumping", "")
	return s
}

func narratronConcede(s State, initial State) State {
	s.Board = initial.Board
	s.Forced = -1
	s.Selected = -1
	s.Winner = Red
	s.Draw = false
	s.Receipt = "Ivory concedes · Red wins"
	return s
}

func concedeCanvasEffects(canvas gamesdk.Canvas) []gamesdk.PutStampEffect {
	if canvas.Page != nil {
		return []gamesdk.PutStampEffect{
			{
				Op:        "put_stamp",
				Target:    gamesdk.PageTarget{PageID: canvas.Page.ID},
				Key:       "checkers-victory-crown",
				AssetID:   "stamp:crown",
				Center:    gamesdk.CanvasPoint{X: 8500, Y: 1800},
				Width:     1600,
				Rotation:  0,
				Draggable: true,
			},
		}
	}
	return []gamesdk.PutStampEffect{}
}

// --- Panel & Model State Projections ---

func statusParam(s State) string {
	if s.Winner != 0 {
		return sideName(s.Winner) + " wins"
	}
	if s.Draw {
		return "Draw — quiet-turn limit reached"
	}
	return sideName(s.Turn) + " to move" + gamesdk.If(s.Forced >= 0, " · continue the jump", "")
}

func receiptParam(s State) string {
	return s.Receipt
}

func cellsParam(s State, c Constants, d Derived) []CellView {
	return gamesdk.Map(c.Indices, func(cell int) CellView {
		return CellView{
			Label: coordinate(c, cell) +
				gamesdk.If(s.Board[cell] == 0,
					" empty",
					" "+sideName(gamesdk.If(s.Board[cell] > 0, Red, Ivory))+
						gamesdk.If(s.Board[cell] == RedKing || s.Board[cell] == IvoryKing, " king", " piece")) +
				gamesdk.If(cell == s.Selected, " selected", ""),
			Disabled:   !(gamesdk.In(cell, d.Sources) || gamesdk.In(cell, d.Targets)),
			Unselected: cell != s.Selected,
			NotTarget:  !gamesdk.In(cell, d.Targets),
			NotRed:     s.Board[cell] <= 0,
			NotIvory:   s.Board[cell] >= 0,
			Symbol:     gamesdk.If(s.Board[cell] == RedKing || s.Board[cell] == IvoryKing, "♛", ""),
			Action:     gamesdk.If(gamesdk.In(cell, d.Targets), "move_sq", "select_sq"),
			Args: gamesdk.If(
				gamesdk.In(cell, d.Targets),
				map[string]any{"source": s.Selected, "target": cell},
				map[string]any{"index": cell},
			),
		}
	})
}

func projectModelState(s State, c Constants, d Derived) ModelProjection {
	return ModelProjection{
		Board:      s.Board,
		Turn:       s.Turn,
		TurnName:   sideName(s.Turn),
		Winner:     s.Winner,
		Draw:       s.Draw,
		Receipt:    s.Receipt,
		RedCount:   len(gamesdk.Filter(c.Indices, func(i int) bool { return s.Board[i] > 0 })),
		IvoryCount: len(gamesdk.Filter(c.Indices, func(i int) bool { return s.Board[i] < 0 })),
		LegalMoves: gamesdk.Map(d.Moves, func(m Edge) LegalMoveView {
			return LegalMoveView{
				Source: m.Source,
				Target: m.Target,
				From:   coordinate(c, m.Source),
				To:     coordinate(c, m.Target),
				Jump:   m.Jump,
			}
		}),
	}
}

func buildCheckers() *gamesdk.GameBuilder {
	g := gamesdk.NewGame().
		CanvasAPI("put_stamp", "remove_stamp").
		StateStruct(initialState()).
		ConstantsStruct(gameConstants()).
		DerivedStruct(Derived{}).
		Instructions(
			"request_narratron_action is a player UI request that changes no gameplay state and spends no resources. Review current state and committed events for justified Narratron actions; it grants no rewards, consent, or extra turn. If nothing is due, take no action.\n" +
				"Checkers game in the Library of Origins. You play Ivory (turn == -1) against the player's Red (turn == 1). When turn == -1 and moves are available, use 'narratron_move' to advance an Ivory piece.\n" +
				"On your turn in an unfinished game, you may instead use 'narratron_concede' with no arguments to resign, including when the player asks you to concede. This awards Red the win and the victory crown on the current canvas page. Commit the action before describing the concession as completed.",
		)

	g.FunctionFn("candidates", candidates).
		FunctionFn("prioritize", prioritize).
		FunctionFn("legal", legal).
		FunctionFn("sideName", sideName).
		FunctionFn("coordinate", coordinate)

	g.DerivedFn("moves", derivedMoves).
		DerivedFn("sources", derivedSources).
		DerivedFn("targets", derivedTargets).
		InvariantFn(invDarkSquaresOnly).
		ModelStateFn(projectModelState)

	g.Action("request_narratron_action").
		Actor("player").
		Permission("contributor").
		Description("Ask Narratron to review the current game and take any justified action.").
		ResultFn(requestNarratronAction).
		Triggering(true)

	g.Action("select").
		Permission("contributor").
		ParamsStruct(SelectParams{}).
		GuardFn(selectGuard).
		ResultFn(selectPiece).
		Triggering(false)

	g.Action("move").
		Permission("contributor").
		ParamsStruct(MoveParams{}).
		GuardFn(moveGuard).
		ResultFn(applyPlayerMove).
		Triggering(true).
		Preview(true).
		CanvasEffectsFn(moveCanvasEffects)

	g.Action("reset").
		ResetToInitial().
		Triggering(true).
		CanvasEffectsFn(resetCanvasEffects)

	g.Action("narratron_move").
		Actor("narratron").
		Description("Make an Ivory move on Narratron's turn (turn == -1).").
		AvailableFn(narratronAvailable).
		ParamsStruct(MoveParams{}).
		GuardFn(narratronMoveGuard).
		ResultFn(applyNarratronMove)

	g.Action("narratron_concede").
		Actor("narratron").
		Description("Concede as Ivory on Narratron's turn, awarding Red the win and the victory crown.").
		AvailableFn(narratronAvailable).
		GuardFn(narratronAvailable).
		ResultFn(narratronConcede).
		CanvasEffectsFn(concedeCanvasEffects)

	g.Panel().
		ParamFn("status", statusParam).
		ParamFn("receipt", receiptParam).
		ParamFn("cells", cellsParam).
		ActionFn("request_narratron_action", "request_narratron_action", nil, gamesdk.WithActionPermission("contributor")).
		ActionFn("reset", "reset", nil, gamesdk.WithConfirmation("Start a new game? This replaces the current position.")).
		ActionFn("select_sq", "select", nil, gamesdk.WithActionPermission("contributor")).
		ActionFn("move_sq", "move", nil, gamesdk.WithActionPermission("contributor"))

	return g
}

func main() {
	outPath := flag.String("out", "", "Output path for game.json (prints to stdout if empty)")
	pretty := flag.Bool("pretty", false, "Pretty-print JSON output")
	flag.Parse()

	g := buildCheckers()
	var (
		data []byte
		err  error
	)
	if *pretty {
		data, err = g.BuildPrettyJSON()
	} else {
		data, err = g.BuildJSON()
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "compile error:\n%v\n", err)
		os.Exit(1)
	}
	if *outPath != "" {
		if err := os.WriteFile(*outPath, data, 0o644); err != nil {
			fmt.Fprintf(os.Stderr, "write error: %v\n", err)
			os.Exit(1)
		}
		return
	}
	os.Stdout.Write(data)
}
