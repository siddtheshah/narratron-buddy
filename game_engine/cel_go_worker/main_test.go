package main

import (
	"context"
	"strings"
	"testing"

	"cel.dev/cel-go/common/types"
	"cel.dev/cel-go/common/types/ref"
)

func TestAggregateConversions(t *testing.T) {
	e := &execution{}
	for i := 0; i < 100; i++ {
		_, err := e.convert(types.String(strings.Repeat("x", 100000)))
		if err != nil {
			if e.convertedBytes < maxFrame || e.convertedBytes > maxFrame+100010 {
				t.Fatalf("unexpected budget accounting: %d", e.convertedBytes)
			}
			if e.exhausted == nil {
				t.Fatal("aggregate exhaustion must persist")
			}
			return
		}
	}
	t.Fatal("individually valid values exceeded aggregate budget")
}

func TestAggregateSVGAndModelState(t *testing.T) {
	source := "'asset.svg'"
	pkg, err := compile(request{
		Sources: map[string][]string{source: {}, "state": {}},
		Assets:  map[string]rendered{"asset.svg": {Kind: "svg"}},
		Definition: definition{ModelState: stringPointer("state"), View: &view{
			Kind: "svg", Props: map[string]string{"src": source},
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	// Simulate prior candidate conversions near the operation limit.
	e := &execution{ctx: context.Background(), pkg: pkg, cache: map[string]ref.Val{},
		costLimit: defaultCostLimit, convertedBytes: maxFrame - 10000}
	pkg.active = e
	pkg.assetBytes["asset.svg"] = 9000
	_, err = e.prepare(map[string]interface{}{"text": strings.Repeat("x", 2000)})
	if err == nil || !strings.Contains(err.Error(), "aggregate output") {
		t.Fatalf("SVG and model_state must share candidate budget: %v", err)
	}
}

func stringPointer(value string) *string { return &value }

func TestHeadlessPrepareAndAct(t *testing.T) {
	pkg, err := compile(request{
		Sources: map[string][]string{
			"state":                         {},
			"true":                          {},
			`{"count": state.count + 1}`:    {"state"},
		},
		Definition: definition{
			Headless:   true,
			Initial:    map[string]interface{}{"count": int64(0)},
			ModelState: stringPointer("state"),
			Transitions: map[string]transition{
				"tick": {
					Actor:     "narratron",
					Available: "true",
					Guard:     "true",
					Result:    `{"count": state.count + 1}`,
				},
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	e := &execution{ctx: context.Background(), pkg: pkg, cache: map[string]ref.Val{}, costLimit: defaultCostLimit}
	pkg.active = e
	out, err := e.prepare(map[string]interface{}{"count": int64(0)})
	if err != nil {
		t.Fatalf("headless prepare failed: %v", err)
	}
	if len(out.View) != 0 {
		t.Fatalf("expected empty view for headless game, got %d nodes", len(out.View))
	}
	if _, ok := out.Actions["tick"]; !ok {
		t.Fatalf("expected narratron action 'tick' to be available")
	}
}

func TestPrepareSplitsPlayerAndNarratronActions(t *testing.T) {
	pkg, err := compile(request{
		Sources: map[string][]string{
			"state":            {},
			"state.count == 0": {"state"},
			"state.count > 0":  {"state"},
		},
		Definition: definition{
			Headless:   true,
			Initial:    map[string]interface{}{"count": int64(0)},
			ModelState: stringPointer("state"),
			Transitions: map[string]transition{
				"init": {
					Actor:     "narratron",
					Available: "state.count == 0",
					Guard:     "state.count == 0",
					Result:    `state`,
				},
				"move": {
					Actor:     "player",
					Available: "state.count > 0",
					Guard:     "state.count > 0",
					Result:    `state`,
				},
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	e := &execution{ctx: context.Background(), pkg: pkg, cache: map[string]ref.Val{}, costLimit: defaultCostLimit}
	pkg.active = e

	before, err := e.prepare(map[string]interface{}{"count": int64(0)})
	if err != nil {
		t.Fatalf("prepare before init failed: %v", err)
	}
	if _, ok := before.Actions["init"]; !ok || len(before.Actions) != 1 {
		t.Fatalf("expected only narratron 'init', got %v", before.Actions)
	}
	if len(before.PlayerActions) != 0 {
		t.Fatalf("expected no player actions before init, got %v", before.PlayerActions)
	}

	after, err := e.prepare(map[string]interface{}{"count": int64(1)})
	if err != nil {
		t.Fatalf("prepare after init failed: %v", err)
	}
	if len(after.Actions) != 0 {
		t.Fatalf("expected no narratron actions after init, got %v", after.Actions)
	}
	if _, ok := after.PlayerActions["move"]; !ok || len(after.PlayerActions) != 1 {
		t.Fatalf("expected only player 'move', got %v", after.PlayerActions)
	}
}
