package main

import (
	"flag"
	"fmt"
	"os"

	"narratron/game_engine/gamesdk"
)

func buildTicTacToe() *gamesdk.GameBuilder {
	g := gamesdk.NewGame().
		CanvasAPI("put_stamp", "remove_stamp").
		Instructions(
			"Tic-Tac-Toe game. You play as O (turn == -1) against the player's X (turn == 1). " +
				"When turn == -1 and an empty square is available, use 'narratron_move' with the chosen square index (0 to 8).\n" +
				"On your turn in an unfinished game, you may instead use 'narratron_concede' with no arguments to resign, awarding X the victory. " +
				"Commit the action before describing the concession as completed.",
		)

	// State variables: initial values + JSON Schema in one place.
	g.StateList("board", []int{0, 0, 0, 0, 0, 0, 0, 0, 0}, gamesdk.IntSchema(gamesdk.IntEnum(-1, 0, 1)), gamesdk.FixedLen(9))
	g.StateInt("turn", 1, gamesdk.IntEnum(-1, 1))
	g.StateInt("winner", 0, gamesdk.IntEnum(-1, 0, 1))
	g.StateBool("draw", false)
	g.StateString("receipt", "Select an empty square to place X.", gamesdk.MaxLen(300))

	// Constants.
	g.ConstRange("indices", 9)
	g.Const("winning_lines", []map[string]int{
		{"a": 0, "b": 1, "c": 2},
		{"a": 3, "b": 4, "c": 5},
		{"a": 6, "b": 7, "c": 8},
		{"a": 0, "b": 3, "c": 6},
		{"a": 1, "b": 4, "c": 7},
		{"a": 2, "b": 5, "c": 8},
		{"a": 0, "b": 4, "c": 8},
		{"a": 2, "b": 4, "c": 6},
	})

	// Reusable CEL helper functions.
	g.Function("checkWin", []string{"board", "side"},
		`constants.winning_lines.exists(line, board[line.a] == side && board[line.b] == side && board[line.c] == side)`)
	g.Function("isFull", []string{"board"},
		`constants.indices.all(i, board[i] != 0)`)
	g.Function("coordinate", []string{"index"},
		`"(" + string(index / 3) + ", " + string(index % 3) + ")"`)

	// Derived values & invariants.
	g.Derived("availableCells", `state.winner != 0 || state.draw ? [] : constants.indices.filter(i, state.board[i] == 0)`)
	g.Invariant(`size(state.board) == 9`)
	g.Invariant(`!state.draw || state.winner == 0`)

	const crownStamp = `[{
		"op": "put_stamp", "target": {"page_id": canvas.page.id},
		"key": "tictactoe-victory-crown", "asset_id": "stamp:crown",
		"center": {"x": 8500, "y": 1800}, "width": 1600,
		"rotation": 0, "draggable": true
	}]`

	// Player move.
	g.Action("move").
		Permission("contributor").
		Description("Place an X in an empty square on the board (indices 0 to 8).").
		ParamInt("index", gamesdk.Min(0), gamesdk.Max(8)).
		Guard(`state.turn == 1 && state.winner == 0 && !state.draw && state.board[action.index] == 0`).
		Bind("nextBoard", `constants.indices.map(i, i == action.index ? 1 : state.board[i])`).
		Bind("won", `checkWin(nextBoard, 1)`).
		Bind("full", `isFull(nextBoard)`).
		Bind("isDraw", `!won && full`).
		Bind("nextTurn", `won || isDraw ? 1 : -1`).
		Bind("nextWinner", `won ? 1 : 0`).
		PatchResult(map[string]string{
			"board":   `nextBoard`,
			"turn":    `nextTurn`,
			"winner":  `nextWinner`,
			"draw":    `isDraw`,
			"receipt": `won ? "X played at " + coordinate(action.index) + " · X wins!" : isDraw ? "X played at " + coordinate(action.index) + " · Draw game" : "X played at " + coordinate(action.index) + " · O's turn"`,
		}).
		Triggering(true).
		CanvasEffects(`canvas.page != null && won ? ` + crownStamp + ` : []`)

	// Narratron move.
	g.Action("narratron_move").
		Actor("narratron").
		Description("Place an O in an empty square on Narratron's turn (turn == -1).").
		Available(`state.turn == -1 && state.winner == 0 && !state.draw`).
		ParamInt("index", gamesdk.Min(0), gamesdk.Max(8)).
		Guard(`state.turn == -1 && state.winner == 0 && !state.draw && state.board[action.index] == 0`).
		Bind("nextBoard", `constants.indices.map(i, i == action.index ? -1 : state.board[i])`).
		Bind("won", `checkWin(nextBoard, -1)`).
		Bind("full", `isFull(nextBoard)`).
		Bind("isDraw", `!won && full`).
		Bind("nextTurn", `won || isDraw ? -1 : 1`).
		Bind("nextWinner", `won ? -1 : 0`).
		PatchResult(map[string]string{
			"board":   `nextBoard`,
			"turn":    `nextTurn`,
			"winner":  `nextWinner`,
			"draw":    `isDraw`,
			"receipt": `won ? "O played at " + coordinate(action.index) + " · O wins!" : isDraw ? "O played at " + coordinate(action.index) + " · Draw game" : "O played at " + coordinate(action.index) + " · X's turn"`,
		})

	// Narratron concede — PatchResult copies board & turn automatically!
	g.Action("narratron_concede").
		Actor("narratron").
		Description("Concede as O on Narratron's turn, awarding X the win and the victory crown.").
		Available(`state.turn == -1 && state.winner == 0 && !state.draw`).
		Guard(`state.turn == -1 && state.winner == 0 && !state.draw`).
		PatchResult(map[string]string{
			"winner":  `1`,
			"draw":    `false`,
			"receipt": `"O concedes · X wins!"`,
		}).
		CanvasEffects(`canvas.page != null ? ` + crownStamp + ` : []`)

	// Reset.
	g.Action("reset").
		ResetToInitial().
		Triggering(true).
		CanvasEffects(`canvas.page != null ? [{"op": "remove_stamp", "target": {"page_id": canvas.page.id}, "key": "tictactoe-victory-crown"}] : []`)

	// Panel parameters & actions (loop generates square_0..square_8).
	panel := g.Panel().
		Param("status", `state.winner == 1 ? "X wins!" : state.winner == -1 ? "O wins!" : state.draw ? "Draw — game over" : (state.turn == 1 ? "Your turn (X)" : "Narratron's turn (O)")`).
		Param("receipt", `state.receipt`).
		Param("cells", `constants.indices.map(i, {
			"label": "Square " + coordinate(i) + (state.board[i] == 1 ? " X" : state.board[i] == -1 ? " O" : " empty"),
			"symbol": state.board[i] == 1 ? "X" : state.board[i] == -1 ? "O" : "",
			"disabled": state.board[i] != 0 || state.turn != 1 || state.winner != 0 || state.draw,
			"not_x": state.board[i] != 1,
			"not_o": state.board[i] != -1,
			"empty": state.board[i] == 0
		})`).
		Action("reset", "reset", "{}", gamesdk.WithConfirmation("Start a new game? This clears the board."))

	for i := 0; i < 9; i++ {
		panel.Action(
			fmt.Sprintf("square_%d", i),
			"move",
			gamesdk.ActionArgs(map[string]string{"index": gamesdk.Lit(i)}),
			gamesdk.WithActionPermission("contributor"),
		)
	}

	g.ModelState(`{"board": state.board, "turn": state.turn, "turn_symbol": state.turn == 1 ? "X" : "O", "winner": state.winner, "draw": state.draw, "receipt": state.receipt, "available_cells": constants.indices.filter(i, state.board[i] == 0)}`)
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
