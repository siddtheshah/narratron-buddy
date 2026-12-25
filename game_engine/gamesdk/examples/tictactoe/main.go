package main

import (
	"flag"
	"fmt"
	"os"

	"narratron/game_engine/gamesdk"
)

const (
	Empty   = 0
	PlayerX = 1
	PlayerO = -1
)

// State is the single source of truth for initial state, state_schema,
// Go type-checking, unit testing, and transpiled CEL field names.
type State struct {
	Board   []int  `json:"board" schema:"fixedLen=9,itemEnum=-1|0|1"`
	Turn    int    `json:"turn" schema:"enum=-1|1"`
	Winner  int    `json:"winner" schema:"enum=-1|0|1"`
	Draw    bool   `json:"draw"`
	Receipt string `json:"receipt" schema:"maxLen=300"`
}

type Line struct {
	A int `json:"a"`
	B int `json:"b"`
	C int `json:"c"`
}

type Constants struct {
	Indices      []int  `json:"indices"`
	WinningLines []Line `json:"winning_lines"`
}

type MoveParams struct {
	Index int `json:"index" schema:"min=0,max=8"`
}

type CellView struct {
	Label    string `json:"label"`
	Symbol   string `json:"symbol"`
	Disabled bool   `json:"disabled"`
	NotX     bool   `json:"not_x"`
	NotO     bool   `json:"not_o"`
	Empty    bool   `json:"empty"`
}

type ModelProjection struct {
	Board          []int  `json:"board"`
	Turn           int    `json:"turn"`
	TurnSymbol     string `json:"turn_symbol"`
	Winner         int    `json:"winner"`
	Draw           bool   `json:"draw"`
	Receipt        string `json:"receipt"`
	AvailableCells []int  `json:"available_cells"`
}

func initialState() State {
	return State{
		Board:   []int{0, 0, 0, 0, 0, 0, 0, 0, 0},
		Turn:    PlayerX,
		Winner:  Empty,
		Draw:    false,
		Receipt: "Select an empty square to place X.",
	}
}

func gameConstants() Constants {
	return Constants{
		Indices: gamesdk.Range(9),
		WinningLines: []Line{
			{0, 1, 2}, {3, 4, 5}, {6, 7, 8},
			{0, 3, 6}, {1, 4, 7}, {2, 5, 8},
			{0, 4, 8}, {2, 4, 6},
		},
	}
}

// --- Pure Go helper functions (transpiled to CEL `functions`) ---

func checkWin(c Constants, board []int, side int) bool {
	return gamesdk.Exists(c.WinningLines, func(line Line) bool {
		return board[line.A] == side && board[line.B] == side && board[line.C] == side
	})
}

func isFull(c Constants, board []int) bool {
	return gamesdk.All(c.Indices, func(i int) bool {
		return board[i] != Empty
	})
}

func coordinate(index int) string {
	return "(" + gamesdk.String(index/3) + ", " + gamesdk.String(index%3) + ")"
}

// --- Derived & Invariants ---

func availableCells(s State, c Constants) []int {
	if s.Winner != Empty || s.Draw {
		return []int{}
	}
	return gamesdk.Filter(c.Indices, func(i int) bool {
		return s.Board[i] == Empty
	})
}

func invBoardSize(s State) bool {
	return len(s.Board) == 9
}

func invDrawNoWinner(s State) bool {
	return !s.Draw || s.Winner == Empty
}

// --- Transitions ---

func moveGuard(s State, a MoveParams) bool {
	return s.Turn == PlayerX && s.Winner == Empty && !s.Draw && s.Board[a.Index] == Empty
}

func move(s State, c Constants, a MoveParams) State {
	nextBoard := gamesdk.Map(c.Indices, func(i int) int {
		if i == a.Index {
			return PlayerX
		}
		return s.Board[i]
	})
	won := checkWin(c, nextBoard, PlayerX)
	full := isFull(c, nextBoard)
	isDraw := !won && full

	s.Board = nextBoard
	s.Draw = isDraw
	if won || isDraw {
		s.Turn = PlayerX
	} else {
		s.Turn = PlayerO
	}
	if won {
		s.Winner = PlayerX
		s.Receipt = "X played at " + coordinate(a.Index) + " · X wins!"
	} else if isDraw {
		s.Winner = Empty
		s.Receipt = "X played at " + coordinate(a.Index) + " · Draw game"
	} else {
		s.Winner = Empty
		s.Receipt = "X played at " + coordinate(a.Index) + " · O's turn"
	}
	return s
}

func moveCanvasEffects(next State, canvas gamesdk.Canvas) []gamesdk.PutStampEffect {
	if canvas.Page != nil && next.Winner == PlayerX {
		return []gamesdk.PutStampEffect{
			{
				Op:        "put_stamp",
				Target:    gamesdk.PageTarget{PageID: canvas.Page.ID},
				Key:       "tictactoe-victory-crown",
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

func narratronAvailable(s State) bool {
	return s.Turn == PlayerO && s.Winner == Empty && !s.Draw
}

func narratronMoveGuard(s State, a MoveParams) bool {
	return s.Turn == PlayerO && s.Winner == Empty && !s.Draw && s.Board[a.Index] == Empty
}

func narratronMove(s State, c Constants, a MoveParams) State {
	nextBoard := gamesdk.Map(c.Indices, func(i int) int {
		if i == a.Index {
			return PlayerO
		}
		return s.Board[i]
	})
	won := checkWin(c, nextBoard, PlayerO)
	full := isFull(c, nextBoard)
	isDraw := !won && full

	s.Board = nextBoard
	s.Draw = isDraw
	if won || isDraw {
		s.Turn = PlayerO
	} else {
		s.Turn = PlayerX
	}
	if won {
		s.Winner = PlayerO
		s.Receipt = "O played at " + coordinate(a.Index) + " · O wins!"
	} else if isDraw {
		s.Winner = Empty
		s.Receipt = "O played at " + coordinate(a.Index) + " · Draw game"
	} else {
		s.Winner = Empty
		s.Receipt = "O played at " + coordinate(a.Index) + " · X's turn"
	}
	return s
}

func narratronConcede(s State) State {
	s.Winner = PlayerX
	s.Draw = false
	s.Receipt = "O concedes · X wins!"
	return s
}

func concedeCanvasEffects(canvas gamesdk.Canvas) []gamesdk.PutStampEffect {
	if canvas.Page != nil {
		return []gamesdk.PutStampEffect{
			{
				Op:        "put_stamp",
				Target:    gamesdk.PageTarget{PageID: canvas.Page.ID},
				Key:       "tictactoe-victory-crown",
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
				Key:    "tictactoe-victory-crown",
			},
		}
	}
	return []gamesdk.RemoveStampEffect{}
}

// --- Panel & Model State Projections ---

func statusParam(s State) string {
	switch {
	case s.Winner == PlayerX:
		return "X wins!"
	case s.Winner == PlayerO:
		return "O wins!"
	case s.Draw:
		return "Draw — game over"
	case s.Turn == PlayerX:
		return "Your turn (X)"
	default:
		return "Narratron's turn (O)"
	}
}

func receiptParam(s State) string {
	return s.Receipt
}

func cellsParam(s State, c Constants) []CellView {
	return gamesdk.Map(c.Indices, func(i int) CellView {
		cell := s.Board[i]
		suffix := " empty"
		symbol := ""
		if cell == PlayerX {
			suffix = " X"
			symbol = "X"
		} else if cell == PlayerO {
			suffix = " O"
			symbol = "O"
		}
		return CellView{
			Label:    "Square " + coordinate(i) + suffix,
			Symbol:   symbol,
			Disabled: cell != Empty || s.Turn != PlayerX || s.Winner != Empty || s.Draw,
			NotX:     cell != PlayerX,
			NotO:     cell != PlayerO,
			Empty:    cell == Empty,
		}
	})
}

func projectModelState(s State, c Constants) ModelProjection {
	return ModelProjection{
		Board:          s.Board,
		Turn:           s.Turn,
		TurnSymbol:     gamesdk.If(s.Turn == PlayerX, "X", "O"),
		Winner:         s.Winner,
		Draw:           s.Draw,
		Receipt:        s.Receipt,
		AvailableCells: gamesdk.Filter(c.Indices, func(i int) bool { return s.Board[i] == Empty }),
	}
}

func buildTicTacToe() *gamesdk.GameBuilder {
	g := gamesdk.NewGame().
		CanvasAPI("put_stamp", "remove_stamp").
		StateStruct(initialState()).
		ConstantsStruct(gameConstants()).
		Instructions(
			"Tic-Tac-Toe game. You play as O (turn == -1) against the player's X (turn == 1). " +
				"When turn == -1 and an empty square is available, use 'narratron_move' with the chosen square index (0 to 8).\n" +
				"On your turn in an unfinished game, you may instead use 'narratron_concede' with no arguments to resign, awarding X the victory. " +
				"Commit the action before describing the concession as completed.",
		)

	g.FunctionFn("checkWin", checkWin).
		FunctionFn("isFull", isFull).
		FunctionFn("coordinate", coordinate)

	g.DerivedFn("availableCells", availableCells).
		InvariantFn(invBoardSize).
		InvariantFn(invDrawNoWinner).
		ModelStateFn(projectModelState)

	g.Action("move").
		Permission("contributor").
		Description("Place an X in an empty square on the board (indices 0 to 8).").
		ParamsStruct(MoveParams{}).
		GuardFn(moveGuard).
		ResultFn(move).
		Triggering(true).
		CanvasEffectsFn(moveCanvasEffects)

	g.Action("narratron_move").
		Actor("narratron").
		Description("Place an O in an empty square on Narratron's turn (turn == -1).").
		AvailableFn(narratronAvailable).
		ParamsStruct(MoveParams{}).
		GuardFn(narratronMoveGuard).
		ResultFn(narratronMove)

	g.Action("narratron_concede").
		Actor("narratron").
		Description("Concede as O on Narratron's turn, awarding X the win and the victory crown.").
		AvailableFn(narratronAvailable).
		GuardFn(narratronAvailable).
		ResultFn(narratronConcede).
		CanvasEffectsFn(concedeCanvasEffects)

	g.Action("reset").
		ResetToInitial().
		Triggering(true).
		CanvasEffectsFn(resetCanvasEffects)

	panel := g.Panel().
		ParamFn("status", statusParam).
		ParamFn("receipt", receiptParam).
		ParamFn("cells", cellsParam).
		Action("reset", "reset", "{}", gamesdk.WithConfirmation("Start a new game? This clears the board."))

	for i := 0; i < 9; i++ {
		panel.Action(
			fmt.Sprintf("square_%d", i),
			"move",
			gamesdk.ActionArgs(map[string]string{"index": gamesdk.Lit(i)}),
			gamesdk.WithActionPermission("contributor"),
		)
	}

	return g
}

func main() {
	outPath := flag.String("out", "", "Output path for game.json (prints to stdout if empty)")
	pretty := flag.Bool("pretty", false, "Pretty-print JSON output")
	flag.Parse()

	g := buildTicTacToe()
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
