package main

import (
	"flag"
	"fmt"
	"os"

	"narratron/game_engine/gamesdk"
)

// State is the single source of truth for Beacon Relay's initial state,
// state_schema, Go type-checking, unit testing, and transpiled CEL field names.
type State struct {
	Position int  `json:"position" schema:"enum=0|1|2"`
	Powered  bool `json:"powered"`
}

type Constants struct {
	PadX []int `json:"pad_x"`
}

type Derived struct {
	Complete  bool   `json:"complete"`
	CanMove   bool   `json:"canMove"`
	CanCharge bool   `json:"canCharge"`
	Status    string `json:"status"`
}

func initialState() State {
	return State{
		Position: 0,
		Powered:  false,
	}
}

func gameConstants() Constants {
	return Constants{
		PadX: []int{180, 480, 780},
	}
}

// --- Derived & Invariants ---

func derivedComplete(s State) bool {
	return s.Position == 2
}

func derivedCanMove(s State, d Derived) bool {
	return !d.Complete && (s.Position == 0 || s.Powered)
}

func derivedCanCharge(s State) bool {
	return s.Position == 1 && !s.Powered
}

func derivedStatus(s State, d Derived) string {
	if d.Complete {
		return "Relay online"
	}
	if s.Powered {
		return "Gate unlocked"
	}
	if s.Position == 1 {
		return "Charge the relay"
	}
	return "Advance to the relay"
}

func invPoweredToFinish(s State) bool {
	return s.Position != 2 || s.Powered
}

// --- Transitions ---

func advanceGuard(d Derived) bool {
	return d.CanMove
}

func applyAdvance(s State) State {
	s.Position = s.Position + 1
	return s
}

func chargeGuard(d Derived) bool {
	return d.CanCharge
}

func applyCharge(s State) State {
	s.Powered = true
	return s
}

func buildCanvasSceneDemo() *gamesdk.GameBuilder {
	g := gamesdk.NewGame().
		CanvasAPI().
		StateStruct(initialState()).
		ConstantsStruct(gameConstants()).
		DerivedStruct(Derived{})

	g.DerivedFn("complete", derivedComplete).
		DerivedFn("canMove", derivedCanMove).
		DerivedFn("canCharge", derivedCanCharge).
		DerivedFn("status", derivedStatus).
		InvariantFn(invPoweredToFinish)

	g.Action("advance").
		GuardFn(advanceGuard).
		Triggering(false).
		ResultFn(applyAdvance)

	g.Action("charge").
		GuardFn(chargeGuard).
		Triggering(false).
		ResultFn(applyCharge)

	g.Action("reset").
		Triggering(false).
		ResetToInitial()

	g.Keyboard("",
		gamesdk.KeyboardBinding{
			ID:      "advance",
			Key:     "ArrowRight",
			Label:   "Advance rover",
			Enabled: "canMove",
			Action:  gamesdk.NewViewAction("advance", ""),
		},
		gamesdk.KeyboardBinding{
			ID:      "charge",
			Key:     " ",
			Label:   "Charge relay",
			Enabled: "canCharge",
			Action:  gamesdk.NewViewAction("charge", ""),
		},
		gamesdk.KeyboardBinding{
			ID:      "reset",
			Key:     "r",
			Label:   "Reset",
			Enabled: "state.position != 0",
			Action:  gamesdk.NewViewAction("reset", ""),
		},
	)

	g.RenderedCanvas(
		gamesdk.Node("svg",
			gamesdk.Node("circle").
				RepeatOver("constants.pad_x", "padX").
				PropsMap(map[string]string{
					"cx":   "padX",
					"cy":   "332",
					"r":    "11",
					"fill": `padX == constants.pad_x[state.position] ? "#81F6CF" : "#476179"`,
				}),
			gamesdk.Node("rect").
				PropsMap(map[string]string{
					"x":      "458",
					"y":      "164",
					"width":  "44",
					"height": "8",
					"rx":     "4",
					"fill":   `state.powered ? "#81F6CF" : "#EB954F"`,
				}),
			gamesdk.Image("rover.svg").
				PropsMap(map[string]string{
					"x":      "constants.pad_x[state.position] - 48",
					"y":      "238",
					"width":  "96",
					"height": "72",
				}),
			gamesdk.Node("svg_text").
				PropsMap(map[string]string{
					"text":        "status",
					"x":           "480",
					"y":           "450",
					"text-anchor": `"middle"`,
					"fill":        `"#D3E9F1"`,
					"font-family": `"monospace"`,
					"font-size":   "26",
				}),
		).PropsMap(map[string]string{
			"src":   `"relay.svg"`,
			"label": `"Beacon Relay. " + status`,
		}),
	)

	return g
}

func main() {
	outPath := flag.String("out", "", "Output path for game.json (prints to stdout if empty)")
	pretty := flag.Bool("pretty", false, "Pretty-print JSON output")
	flag.Parse()

	g := buildCanvasSceneDemo()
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
