# Theater game packages

`game/game.yaml` declares a game's state, transitions and view. Narratron has no
built-in game rules or game-specific renderer. The example adventure contains a
checkers implementation; `testing/game_fixtures.py` declares an unrelated counter
using the same runtime and renderer.

The entry point is mounted by adventure selection, folder import and ZIP import.
Each declaration must choose one of three presentations.

- `view` opens the legacy structured game panel.
- `panel` opens the authored [`game/panel.html`](game_html_panels.md).
- `rendered_canvas` opens the game-owned SVG on the main canvas.

The canvas game button opens and closes the selected presentation.
The active orator can submit actions; when the active orator enables collaboration
mode, viewers with contributor permission can also submit actions annotated with
`"permission": "contributor"`. Other viewers see the committed view.
A live story agent is not required.

## Game-owned canvas scenes

Use a top-level `rendered_canvas` to display an SVG when a viewer opens the
game. The scene is fitted to the canvas viewport using the root SVG's
`viewBox` and appears below stamps, drawings, and game controls. It also works
on a theater with no generated artwork.

Use the same CEL expressions and structured SVG nodes as the panel. The root
must be a single, non-repeating `svg`. Use `repeat` on child nodes to lay out
pieces or tiles, and use `image` to place an SVG from the `game/` directory.
Set `x`, `y`, `width`, and `height` in the parent SVG's coordinate system.
The root can use `src` to supply static artwork and its `viewBox`.

```yaml
rendered_canvas:
  kind: svg
  props: {viewBox: '"0 0 960 540"'}
  children:
    - kind: image
      props:
        src: '"rover.svg"'
        x: 'state.column * 96'
        y: 'state.row * 96'
        width: '96'
        height: '96'
```

Project saved state and `derived` bindings into the scene. CEL can calculate
coordinates, choose assets and colors, generate labels, and filter lists for
repeated elements. Keep your visual expressions deterministic for viewers to
see the same composition. For games with `canvas_api`, scene expressions
receive the usual render-time canvas observation with `canvas.event == null`.
Accepted actions update the shared scene. Saved games reconstruct the visual
from state during load.

The SVG passes pointer input to the canvas. Use
[canvas events or keyboard shortcuts](game_canvas_interface.md) to drive
game actions. While a rendered canvas is open, permitted shortcuts are also
available as buttons. The scene has no per-frame CEL evaluation, SVG scripts,
or node-level actions. A template can repeat up to 256 times, the scene has a
1,024 generated-node budget, and its output including expanded assets is
limited to 128 KiB.

Try [Beacon Relay](../games/canvas_scene_demo/game/game.yaml) in Game Lab.
Turn off AI play, load `games/canvas_scene_demo/game/game.yaml`, and choose
**Advance rover**, **Charge relay**, then **Advance rover**.

## Interaction model: turn-based transactional games

Narratron supports **turn-based transactional** games. Play advances through
discrete, validated changes to shared state, with stable points where the player
and Narratron can inspect the result and decide what to do next. Narratron does
not support real-time game environments: mechanics must tolerate either side
taking time to respond, without requiring continuous input, physics updates or
precisely timed reactions.

The main game transactions must either require acceptance from both the player
and Narratron, or strongly constrain what each can do independently before the
other gets to act. This can take two forms:

- **Mutual acceptance:** one side proposes specific terms, and the other accepts or rejects them. For a trade, record the pending offer, then exchange goods and payment together only when the recipient accepts those exact terms. Changing the terms requires a new acceptance. Rejection or cancellation clears the offer without completing the exchange. Apply the same rule to Narratron's offers to the player.
- **Bounded turns:** agreed rules authorize a limited action or sequence, then hand control to the other side. In checkers, a legal move (including a required chain of jumps) ends the side's turn. Neither side may keep taking unrelated moves while waiting for the other. Individual moves need no separate approval from the opponent because the turn rules already constrain them.

An accepted game transaction can span several runtime transitions: proposing an
offer commits pending state; accepting it later commits the exchange. Each
transition is atomic, but runtime validation of a proposal is **not** Narratron's
acceptance. Authors must encode pending terms, acceptance, turn ownership and
action limits in state and transition guards. Narration, disabled buttons and
planner instructions alone do not enforce these rules. The host does not add a
universal approval handshake or alternating-turn rule to packages.

### Conceptual tests for a game idea

Use these questions before designing a package:

1. **Can both sides wait?** If the player pauses or Narratron takes a while to respond, can play remain at a valid decision point without missed inputs, collisions or deadlines changing the outcome? If continuous timing is essential, the game does not fit.
2. **Can an action settle as a discrete result?** Can a move, purchase, trade or production step be described by explicit inputs and a complete resulting state? It must resolve within the runtime's execution limits, without an ongoing simulation loop.
3. **What stops either side acting alone indefinitely?** Identify the required acceptance, turn boundary or finite action budget. Test both directions: the player must not bypass Narratron's decision, and Narratron must not bypass the player's. A stream of individually valid clicks is insufficient if it lets one side advance the main game without that boundary.
4. **Can the rules enforce the boundary?** Out-of-turn moves, repeated acceptance and acceptance of changed terms must fail through guards and state checks. Local selection and previews may explore choices, but must not complete a shared outcome before its required acceptance or turn commitment.

- **Checkers — fits.** Moves have discrete outcomes, legal moves are constrained, and turns pass between the player and Narratron. The board can wait for either side.
- **Brickbreaker — does not fit.** The moving ball and paddle require continuous simulation and timely player input. Waiting changes whether the player hits the ball.
- **Cookie Clicker-style progression — fits with bounded transactions.** Clicks, purchases and production can become discrete actions or finite batches. Require a handoff or mutual acceptance at the main progression boundaries; resolve production as explicit steps. Continuous background ticking and unlimited progression while Narratron waits do not fit this model.
- **Angry Birds — does not fit in its usual physics-based form.** Choosing a shot is discrete, but resolving flight, collisions and collapsing structures depends on a continuous physics simulation. A bounded rules-based shot outcome would be a redesigned transactional game.

Selection, previews and other small interactions do not each need a Narratron
response. They must stay within the current turn's constraints. For example, a
player can adjust an offer privately before submitting it, but cannot use those
adjustments to transfer goods before the other side accepts.

## Minimal package

Use YAML for human-authored packages: comments explain intent, and `|-` lets CEL
expressions span lines without escaping their quotes. `game/game.yml` and the
existing `game/game.json` format are also supported everywhere, including imports,
the theater editor, Adventure Runner and Game Testing Lab. Keep exactly one game
declaration in the `game/` folder; multiple declarations are rejected.

### Live-agent play outside Adventure Mode

Live-agent game play is an advanced feature and is **off by default**, including
when a game package is present. Build the game's rules, state, actions, and view
in the theater editor or an IDE, then explicitly enable it in `theater.yaml`
alongside the valid `game/game.yaml` package:

```yaml
story_planning:
  adventure_mode: false
game_tool:
  enabled: true
```

The live agent receives `view_game_instructions`, `view_game_state`,
`get_available_actions`, and `take_game_action`. State reads respect the package's
`model_state` projection. Available actions include only `actor: narratron`
transitions whose `available` expression is true, with their argument schemas.
`take_game_action(name, arguments_json, revision)` submits JSON arguments against
the observed revision; the runtime validates actor permissions, inputs, guards,
and state invariants before committing and updating the canvas.

Committed player and contributor actions with `triggering: true` are sent to the
live agent as complete input turns, prompting it to respond and play when allowed.
Exploratory actions with `triggering: false` do not interrupt it. Pending triggering
actions made while the agent is stopped are delivered when an enabled session
starts. Narratron's own moves return their results directly without triggering
another input turn. Adventure Mode uses its dedicated `StoryGameModule`
(`lore/GAME.md`) game flow instead.

```yaml
version: 2
initial:
  count: 0
state_schema:
  type: object
  properties:
    count: {type: integer, minimum: 0, maximum: 10}
  required: [count]
  additionalProperties: false

transitions:
  increment:
    permission: contributor
    parameters: {type: object, additionalProperties: false}
    guard: state.count < 10
    # Return the complete next state.
    result: |-
      {"count": state.count + 1}

view:
  kind: column
  children:
    - kind: text
      props:
        text: '"Count: " + string(state.count)'
    - kind: button
      props:
        text: '"Add one"'
        disabled: state.count >= 10
      action:
        name: '"increment"'
        arguments: '{}'
```

All values in `props`, and the `name` and `arguments` of a view action, are CEL
expression **strings**. Literal text therefore keeps its CEL quotes, as in
`text: '"Add one"'`. Quote numeric and boolean CEL expressions too: `columns: '8'`
or `disabled: 'false'`. State data uses ordinary YAML values such as `count: 0`
and `draw: false`. For expressions containing `: `, `#`, or leading punctuation,
use a quoted string or `|-` to avoid YAML syntax ambiguity.

The YAML loader accepts one document with string mapping keys and JSON-compatible
values. Duplicate keys, aliases, custom executable tags and non-finite numbers
are rejected. Only lowercase `true` and `false` implicitly become booleans;
words like `yes`, `no`, `on`, `off`, and dates remain strings. YAML goes through
the same schemas, CEL validation and execution limits as JSON. The bundled
`adventures/example_adventure/game/game.yaml` is a commented checkers example.

## State and transitions

- `initial`: an arbitrary JSON object. There are no reserved game field names.
- `instructions`: optional game-specific guidance shown to the Narratron game controller (`StoryGameModule` in Adventure Mode, or the live agent via `view_game_instructions`) with the current game state. Explain when the Narratron side should use its actions and which projected fields are authoritative.
- `model_state`: optional CEL expression that projects the complete game state into a concise JSON value for story modules. The full state remains persisted and validated; this projection is limited to 16 KiB. If omitted, story modules see the full state.
- `state_schema`: JSON Schema for every initial, restored and resulting state.
- `constants`: optional immutable JSON data available to expressions.
- `functions`: ordered named CEL expressions with `parameters` and `expr`. A function may call earlier functions, but not itself or later functions. It receives its parameters and `constants`; it has no implicit access to state.
- `derived`: ordered `{ "name": "...", "expr": "..." }` bindings, evaluated from `state`, `initial` and `constants`. These values are not persisted.
- `invariants`: CEL boolean expressions checked against state and derived values.
- `transitions`: author-named actions. Each declares a `parameters` JSON Schema, optional boolean `guard`, optional ordered `bindings`, and a `result` expression returning the **complete next state object**. Action arguments are available as `action`. Bindings cannot overwrite names already in scope.
- Each transition can set `actor` to `"player"`, `"contributor"`, or `"narratron"`, `permission` to `"orator"` (default) or `"contributor"`, and include a short `description`. Setting `permission: "contributor"` (or `actor: "contributor"`) allows viewers with contributor permission to invoke the action on the canvas whenever the active orator has Collaboration Mode enabled. A button's `action` in `view` can also set `permission: "contributor"` to annotate a specific view action. An optional state-only `available` CEL expression controls whether a Narratron action appears in the current Narratron action list. The transition's `guard` remains the authoritative check when an action is submitted. In Adventure Mode, `StoryGameModule` can execute Narratron actions in response to either a completed story response or a committed player game action (`StoryRecorderModule` reconciles factual sticky notes and cannot mutate game state). Encode prerequisites such as required player input, consent and turn order in transition guards; the source of an event does not bypass them. Response-triggered game control cannot request another narration pass, and Narratron receipts cannot trigger further actions. View buttons may reference only player/contributor actions. The canvas action endpoint likewise accepts only player/contributor actions. `StoryGameModule` (or the live agent when `game_tool.enabled: true`) sees the current state, revision, package instructions, and Narratron action contracts, and can submit only those actions. The story responder sees the current game state in its turn prompt, without action contracts or package instructions, and cannot mutate it. An optional `triggering` boolean (default `true`) controls whether a player or contributor action notifies Narratron; set `triggering: false` for exploratory UI interactions like selection. With `local_preview: true` at the package root (for structured `view` packages without `canvas_api` or `user` references), these interactions run privately in the browser until a triggering action submits the draft. A successful triggering player or contributor game action notifies Narratron (`StoryGameModule` in Adventure Mode, or the live agent when `game_tool.enabled: true`) with both the submitted action and an independent snapshot of the newly committed state, so the Narratron side can react and narrate without waiting for a separate spoken turn.

The host validates arguments, computes derived values, checks the guard, evaluates
transition bindings and result, validates the candidate state and invariants, and
materializes its view. Only then does it publish and persist the new state. Any
failure leaves the old state, revision and view intact. It never partially applies
an accepted transition's individual fields.

A transition may declare `on_error: {guard: '...', result: '...'}` to recover
from argument, guard, or evaluation failures. Recovery expressions receive only
`state`, `initial`, and `constants`, so broken derived values and unvalidated
arguments cannot block recovery. The guard must restrict recovery to the intended
phase. The result is a complete state, validated and rendered before it commits
with the original action's receipt and revision. Failed recovery rolls back the
whole action. Permissions, stale revisions and persistence failures never trigger
recovery. Recovery runs only on the server; local previews retain their last valid
draft. Invalid input is shown as validation feedback; evaluation failures undo the
action with a brief retry message.

Reset, selection, movement, trading, automatic reactions, turns and game-over
rules are all authored transitions/expressions, not built-in host operations.
Without `local_preview`, every action remains a shared, revisioned transition.

## Local exploration and turn commitment

Set `local_preview: true` to send the state and compiled player rules with the
view. The browser interprets a bounded, data-only CEL tree; package JavaScript
never executes. Narratron instructions, model projections and Narratron-only
transitions are excluded from this client program. The exporter supports integer,
string, boolean, null, list and map expressions used by the bundled games.
Unsupported expressions (including floating-point literals) keep the package on
the existing server-rendered path.

Non-triggering transitions update a private draft without making network calls,
persisting shared state, or notifying Narratron. The UI offers Undo and Discard
changes. A triggering transition such as Trader's Propose trade sends the draft
and final action in one request. Set `preview: true` on a triggering transition
to preview it first and display an explicit Submit button (when `local_preview: true`
is active on a structured `view` without `canvas_api` or `user` references).
After that preview, use Undo to try a different move or Submit to commit it.
Submit is orange when a move is ready to commit; selecting a piece alone leaves
it disabled. Multi-step sequences such as continued checkers jumps retain their
per-step commit boundary.

The action request contains `{name, arguments, revision, draft: [{name, arguments}]}`.
The server checks the original revision, every step's actor and contributor
permission, argument schemas, guards, resulting state and invariants, then
publishes the final view. Draft prefixes may contain only non-triggering player
actions. The final action must trigger game control. The entire draft commits
with one revision, persistence operation, durable receipt and story game-action
event; any failed step rolls everything back. The client never submits a replacement
state. Old action requests without a draft remain supported.

Polling the same game revision preserves the draft. A newer revision, different
package, or permission change discards it with a visible explanation. Rejected
submissions discard the draft and refresh the authoritative view. Reloading also
discards private exploration; other viewers see only committed state.

## Rendering language

Structured `view` declarations support `column`, `row`, `grid`, `tabs`, `text`,
`button`, `form`, `input`, `svg`, `g`, `path`, `rect`, `circle`, `ellipse`,
`line`, `polyline`, `polygon`, `svg_text`, and `image`. Each node has CEL-valued
`props` and optional `children`. External `.svg` files loaded from `game/` via
`src` additionally support `tspan`, `defs`, `linearGradient`, `radialGradient`,
`stop`, `clipPath`, `mask`, and `symbol` when materialized into the rendered
view tree.

An `svg` node can also reference a static `.svg` asset placed in the adventure's
`game/` folder using the `src` (or `href` / `asset`) prop (for example,
`"src": "\"knight.svg\""` or `"src": "\"game/pieces/knight.svg\""`). SVG files in
`game/` are validated against the same tag and attribute allowlist (no scripts,
`foreignObject`, event handlers, or external URLs) and materialized into the
rendered view tree.

`repeat` is a CEL expression yielding a list; `binding` names the current item in
each copy's scope (default `item`). For example, a grid can repeat a cell template
over a package-defined list of coordinates. There is no host board size, cell
coordinate system, piece type or player color.

Supported properties:

- Content/accessibility: `text`, `label`, `id`, `disabled`, `pressed`.
- Layout/style: `columns` (grid), `gap`, `padding`, `color`, `background` (color only), `fontSize`, `fontWeight`, `borderRadius`, `outline`, `aspectRatio`, `textAlign`.
- A row with `layout: '"sidebar"'` places its first child on the left and its second child on the right in a wider panel. It stacks the children on narrow screens.
- A `tabs` node displays its children as panels, using each child's `label` prop
  as the tab title. Panels share a fixed-height scroll area so switching tabs
  does not resize the game panel. The first tab opens by default. Selection stays local to the
  viewer, survives game updates, and works for read-only viewers. Arrow keys,
  Home and End navigate tabs. Give the tabs node a stable `id` if its position
  in the view can change; changing the game package resets the selection.
  Optional numeric `panelHeight` sets the shared panel height in pixels (clamped
  to 160–560px and 55vh); omitted values keep the default height. This allows
  dense tables to show more rows while keeping tab switching stable.
- SVG: `src` (relative `.svg` file in `game/`), `viewBox`, `preserveAspectRatio`, `x`, `y`, `x1`, `y1`, `x2`, `y2`, `dx`, `dy`, `width`, `height`, `cx`, `cy`, `r`, `rx`, `ry`, `d`, `points`, `fill`, `fill-opacity`, `fill-rule`, `stroke`, `stroke-width`, `stroke-opacity`, `stroke-linecap`, `stroke-linejoin`, `stroke-dasharray`, `stroke-dashoffset`, `stroke-miterlimit`, `opacity`, `transform`, `text-anchor`, `dominant-baseline`, `font-size`, `font-weight`, `font-family`, `letter-spacing`, and gradient/stop attributes.

A button's `action` declares CEL expressions for its `name` and JSON-object
`arguments`. Optional `confirmation` is literal confirmation-dialog text, and
optional `permission` (`"orator"` or `"contributor"`) annotates whether
collaborating contributors may invoke the action.
Disabled buttons are a UI aid; the server always validates the submitted action
and guard independently. The structured view renderer uses text nodes and an
allowlist of tags, attributes and styles; it never evaluates theater JavaScript,
inserts raw theater HTML, or loads theater CSS (optional `local_preview` runs
only a bounded, data-only CEL expression tree in the browser, and authored
[`game/panel.html`](game_html_panels.md) panels render in a sandboxed iframe).

### Text and number entry

Structured views can submit typed values through a `form` node's action. Put
`input` nodes inside it with a `name` prop matching a transition parameter. A
button without its own action submits the enclosing form, as does Enter in an
input. Buttons with their own actions retain their usual behavior. For example:

```yaml
view:
  kind: form
  props: {label: '"Add combatant"'}
  action: {name: '"add_combatant"', arguments: '{"team": "party"}'}
  children:
    - kind: input
      props:
        name: '"name"'
        label: '"Combatant name"'
        required: 'true'
        maxLength: '60'
    - kind: input
      props:
        name: '"initiative"'
        type: '"number"'
        label: '"Initiative total"'
        value: '10'
        required: 'true'
        min: '-100'
        max: '100'
        step: '1'
    - kind: button
      props: {text: '"Add combatant"'}
```

Inputs support `type` (`text`, the default, or `number`), `name`, `label`, `value`,
`placeholder`, `required`, `disabled`, `maxLength`, `min`, `max`, and `step`.
Labels are displayed and exposed to assistive technology. Set `labelHidden: 'true'`
to retain an accessible label without a visible caption, such as in a compact
table with column headings. Number fields submit
JSON numbers; text fields submit strings. Named enabled inputs override matching
keys in the form action's static arguments. The action name and permissions come
from the rendered form. Inputs are local until submission; they do not mutate
shared state, and new committed revisions discard unsaved values. All normal
permission, revision, schema, guard, and invariant checks still apply.

A form button without an action can declare a `clearInputs` prop evaluating to
a map of input names to replacement strings or numbers, for example
`clearInputs: '{"name0": "", "initiative0": 0}'`. It updates only those inputs
in the enclosing form, preserves other draft entries, and makes no server call.
The button remains disabled for read-only viewers. This is useful for a small
per-row clear control alongside one shared batch-submit button.

The browser caps text fields at **1,000 characters**, even if an authored
`maxLength` is larger or omitted. The server independently rejects action
argument strings longer than 1,000 characters, including nested values, mapping
keys, and draft steps. Authors should set tighter JSON Schema `maxLength` limits
where appropriate (for example, 60-character names). Browser validation is a
usability aid; the transition's parameter schema must enforce its field types,
required fields, and bounds. Text renders as text, never HTML or CEL source.
This input contract applies to structured views; passive HTML panels retain
their existing restrictions.

CEL view expressions execute on the server when state changes. The browser gets
the materialized view, not raw state or rules (unless `local_preview: true` is
active), and can render it repeatedly without recomputing mechanics. Views are
the same for every viewer unless expressions reference `user.username` (the
signed-in viewer's username, or `""` when unauthenticated or for Narratron).
Packages that reference `user` render per-viewer on the server and suppress
`local_preview` client export and raw state delivery; packages that do not
reference `user` should not render hidden information or include it in action
arguments.

## CEL and execution limits

The runtime uses a CEL evaluator (CEL-Go by default, with a Python CEL
interpreter backend), with no Python compilation or host I/O extensions.
Supported calls are `size`, `string`, `int`, `bool`, `random_int`,
author-defined functions, and collection `map`, `filter`, `exists`, `all`, `size` methods.
Arithmetic, conditions, list/map literals and indexing are available. Arbitrary
methods, regular-expression methods, object construction and recursive functions
are rejected.

`random_int(min, max)` returns a uniformly random integer with **both bounds
included**. For example, `random_int(1, 6)` rolls a six-sided die and
`random_int(0, 1)` flips a coin. Both arguments must be CEL integers, with
`min <= max`; equal bounds return that value. Invalid arguments fail evaluation.
Each call draws afresh, including calls inside author-defined functions and
collection macros; expressions containing random calls are not memoized.

Roll in a transition binding and store the result in state when it must be
reused or survive save/restore. For example:

```yaml
bindings:
  - name: roll
    expr: 'random_int(1, 6)'
result: '{"last_roll": roll, "total": state.total + roll}'
```

This draws once and uses the same roll for both fields. Direct random calls in
derived values, guards, invariants or views draw again whenever evaluated; keep
those expressions deterministic by reading the stored state instead. Packages
whose exported browser rules contain randomness fall back to server rendering,
even with `local_preview: true`, so a preview cannot roll a different outcome
from the committed action.

Limits include:

- Package: 128 KiB (the YAML or JSON declaration, its decoded JSON, and each `game/*.svg` asset; up to 64 SVG assets totaling 1 MiB and 512 elements per SVG); CEL expression: 4,000 characters and 1,000 AST nodes.
- Every replayed draft action and the final submitted action starts with its own 500,000 visited AST nodes and a five-second deadline. An action's permission checks, nested macros, author functions, validation, view preparation and model context share its budget. Work does not accumulate across actions, even within one submission. More complex positions can require more work per action.
- On a step or time limit, only the exhausted action retries once from its input position with 2,000,000 steps and a ten-second deadline; completed draft actions are not replayed again. Initial package preparation and saved-state restoration use the same bounded recovery policy. An attempt's exhaustion remains fatal even if CEL masks a nested error. Invalid actions, CEL errors and persistence failures are not retried. An individual action's two attempts can consume up to 2,500,000 steps and about fifteen seconds in total. A submission can contain up to 64 draft actions plus its final action.
- Evaluated JSON values, state and materialized view: 128 KiB each. CEL values are copied incrementally with a size budget and a nesting limit of 64, so oversized repeated values are rejected before a full JSON expansion is allocated.
- Action: 4 KiB per step (32 KiB total request payload including draft steps); rendered view: 1,024 nodes, nesting depth 12, repetition 256.
- JSON Schema references and regular expressions are rejected to prevent network resolution, recursive references and unbounded regex evaluation.

Limits are host policy, not package-adjustable settings. This is an experimental
format with bounded execution, not a claim of formal rule correctness.

## Persistence and API

`GameState` is independent of `StoryState`. Saved data is keyed by the source
file's SHA-256 hash and includes the generic state object and monotonic revision.
A changed package starts from its declared initial state instead of interpreting
an old save using different rules. Format-1 prototype saves are not migrated.
Converting JSON to YAML or changing comments also changes the source hash and
starts a fresh game when the package is next loaded.

`POST /api/game/action?theater_id=...` accepts:

```json
{"name": "increment", "arguments": {}, "revision": 0}
```

Stale revisions return 409. Illegal actions return 400. Viewer submissions return
403 (unless Collaboration Mode is enabled, the viewer has contributor permission,
and the action is annotated with `"permission": "contributor"`). Successful
actions return the new revision and materialized view and notify canvas
subscribers. Retries with the same revision cannot apply twice.

Game failures are isolated from story and chat loading. Invalid packages expose
a game-only error; invalid saved games retain the current valid game state and
report the restore failure. Transition and rendering failures roll back the
action. Unexpected endpoint failures return a controlled HTTP 500 without
internal exception details. Notification failures are logged without rolling
back an already persisted move; refreshing retrieves the committed revision.
Failed actions also publish a game error to canvas subscribers. The game button
shows an error badge while the panel remains closed until clicked; the panel
shows the message alongside the last valid view. A successful action clears the
error. Internal tracebacks remain in server logs.
Budget recovery replays evaluation only; a successful submission increments its
revision, persists and emits its story callback once. Uncommitted random draws
may be redrawn during the retry. If the recovery budget also runs out, the
entire submission rolls back, including completed draft actions, and the previous
position and view are retained. Try another action. Diagnostics
distinguish step exhaustion from deadline exhaustion.
These exception boundaries run in the server process, not a separate sandbox
process, so they do not protect against process termination or resource exhaustion.

For the updated example, redeploy `adventures/example_adventure` to load its new
package. A running theater retains its loaded program until its canvas state
manager is recreated; in-place rule hot reload is not implemented.

Run the contract, package and browser checks with:

```powershell
uv run pytest -n 0 game_engine/game_state_test.py components/game_package_test.py api_server/game_actions_test.py
npm run build
npm run test:ui -- frontend/game/game-renderer_test.ts --workers=1
```
