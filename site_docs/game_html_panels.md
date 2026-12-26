# Authored game panels

Panel-based games supply `game/panel.html` beside `game/game.json` (or
`game/game.yaml` / `game/game.yml`) and declare a top-level `panel` object:

```yaml
panel:
  parameters:
    score: state.score
    status: 'state.score >= 10 ? "Finished" : "Playing"'
    finished: state.score >= 10
  actions:
    add_point:
      name: '"add"'
      arguments: '{"amount": 1}'
```

When authoring in Go with `game_engine/gamesdk`, build `panel` with `g.Panel()`
using `ParamFn`, `ActionFn`, and `ActionExprFn` instead of hand-written CEL
strings.

`parameters` maps names to CEL expressions with access to `state`, `initial`,
`constants`, `derived`, helper `functions`, `user` (if referenced), and opted-in
`canvas` observations. Parameters are recomputed after actions and when canvas
observations change. They do not mutate game state; transitions own state
changes. Up to 24 parameters and 64 named actions are supported.

A minimal matching `panel.html`:

```html
<!doctype html>
<html>
<head>
  <style>
    body { margin: 0; color: #eef3fb; font-family: system-ui; }
    .score { font-size: 2rem; }
    button { padding: 0.5rem 1rem; }
  </style>
</head>
<body>
  <p class="score" data-panel-text="score"></p>
  <p data-panel-text="status"></p>
  <button data-panel-action="add_point" data-panel-disabled="finished">Add point</button>
</body>
</html>
```

## Declarative directives

Every `data-panel-*` directive reads a path against the current parameter scope
(innermost `<template data-panel-repeat>` item first, then outer repeat items,
then top-level `parameters`). Special path prefixes:

- `.` or `$item`: the current repeated item
- `$index`: the zero-based repeat index
- `$root` or `$root.<path>`: explicit lookup from top-level `parameters`
- Dot segments index nested maps or array elements (e.g., `cells.0.label`)

### Content, visibility, and actions

- `data-panel-text="path"`: writes a value as plain text without interpreting
  HTML. Lists and maps display as JSON.
- `data-panel-hidden="path"`: hides an element when the value is truthy.
- `data-panel-disabled="path"`: disables an action button or input when the
  value is truthy.
- `data-panel-action="<id>"`: invokes a statically named, server-resolved panel
  action. Use a `<button>` for keyboard accessibility. Missing or unauthorized
  actions are automatically disabled.
- `data-panel-action-bind="path"`: resolves the panel action ID dynamically from
  a string parameter or repeated item field.
- `data-panel-arg-<name>="path"` / `data-panel-args="path"`: binds scalar
  arguments (`string` up to 1,000 chars, finite `number`, `boolean`, or `null`;
  up to 16 arguments per element) merged on top of the action's CEL arguments at
  click time. Useful with repeated items so one panel action (such as `move`)
  can serve an entire board or list without declaring per-cell actions.
- `data-panel-form="<action_id>"`: marks a container whose `<input type="text">`,
  `radio` (add `data-panel-int="true"` to parse integer values), or `checkbox`
  fields merge into the matching action's arguments. Server schema validation
  and guards always validate the merged arguments.

### Bounded repetition

Use `<template data-panel-repeat="path" data-panel-key="keyPath">` to render a
list of items (for example, board squares, inventory rows, or cards):

```html
<template data-panel-repeat="cells" data-panel-key="index">
  <button class="square" data-panel-action="move" data-panel-arg-index="index" data-panel-disabled="disabled">
    <span data-panel-text="symbol"></span>
  </button>
</template>
```

The template must contain a single root element (which may contain nested
elements or nested `<template data-panel-repeat>` blocks up to depth 4).
Repetition is capped at **256 items per template** and **1,024 repeated elements
total** per render. Stable `data-panel-key` values preserve DOM nodes across
updates.

### Dynamic classes, styles, and attributes

- `data-panel-class="path"`: appends up to 16 validated CSS class tokens while
  preserving static `class` names. Accepts a space-separated string, a string
  array, or a `{className: bool}` map.
- `data-panel-style-<prop>="path"`: sets an allowlisted inline CSS property
  (`width`, `height`, `min-width`, `max-width`, `min-height`, `max-height`,
  `flex-grow`, `grid-template-columns`, `gap`, `aspect-ratio`, `color`,
  `background`, `background-color`, `border-color`, `outline-color`, `opacity`,
  `transform`). Unsafe values (`url()`, `image-set()`, `expression()`,
  `@import`, `javascript:`, `data:`) and values over 128 characters are ignored.
- `data-panel-attr-<name>="path"`: sets an allowlisted dynamic attribute:
  - HTML elements: `value`, `min`, `max`, `aria-label`, `aria-pressed`, `title`,
    `alt`, `placeholder` (a focused input's `value` is not overwritten while the
    user is typing).
  - Inline SVG elements: `x`, `y`, `x1`, `y1`, `x2`, `y2`, `cx`, `cy`, `r`,
    `rx`, `ry`, `width`, `height`, `d`, `points`, `transform`, `fill`,
    `fill-opacity`, `stroke`, `stroke-width`, `stroke-opacity`,
    `stroke-dasharray`, `stroke-dashoffset`, `stroke-linecap`,
    `stroke-linejoin`, `opacity`, `text-anchor`, `visibility`, `aria-label`.

Actions support `confirmation` and `permission` (`"orator"` or `"contributor"`).
Server checks of actor roles, arguments, guards, revisions, and canvas effects
always remain authoritative. When `local_preview: true` is set on a `panel`
package without `canvas_api` or `user` references, non-triggering and `preview: true`
actions can run privately in the browser until submitted. While the game package
stays the same, updates push new parameters and action states into the existing
frame, preserving local DOM state such as checked radio/checkbox inputs, scroll
position, and expanded `<details>`. Changing the game package recreates the
frame and resets that local state.

## SVG assets and inline SVG

Display static SVG assets from `game/` with standard `<img>` elements, or bind
them dynamically with `data-panel-src`:

```html
<img src="pieces/token.svg" alt="Player token" width="48" height="48">
<img data-panel-src="piece_asset" alt="" width="48" height="48">
```

Paths resolve within `game/`; the optional `game/` prefix is also accepted.
Nested folders and repeated images are supported. Assets are validated against
the SVG tag and attribute allowlist and embedded as SVG data images, without
network requests. With `data-panel-src`, an empty or unknown asset key hides the
image. Missing static assets, traversal, absolute paths, external URLs, authored
data URLs, `srcset`, and non-SVG images are rejected. The expanded panel,
including embedded images, is limited to 1 MiB. Changes to referenced SVGs
change package identity.

Safe inline `<svg>` elements (`svg`, `g`, `rect`, `circle`, `ellipse`, `line`,
`polyline`, `polygon`, `path`, `text`, `tspan`) are also supported inside
`panel.html` with allowlisted static attributes plus `data-panel-text`,
`data-panel-hidden`, `data-panel-class`, and SVG `data-panel-attr-*` bindings.

## HTML restrictions

Panels are passive HTML with inline CSS. Standard text, section, list, table,
button, label (`for`), passive inputs (`<input type="text">`, `radio`, and
`checkbox`), details, progress, meter, img, template, and safe inline SVG
elements are supported. The loader rejects scripts, event handlers, links,
forms, embeds, other resource attributes, and authored metadata. The file must
be UTF-8, at most 128 KiB, and contain at most 2,048 elements. A declared panel
requires its HTML file at runtime and on theater import. ZIP and folder imports
preserve `game/panel.html`.

The browser renders the validated HTML in a sandboxed iframe with an opaque
origin. Its content security policy permits data images while blocking other
resource types, network connections, base URL changes, and form submissions.
Inline CSS is allowed; CSS imports, fonts, and remote background images cannot
load resources. Game authors can control panel sizing by setting `width` /
`max-width` / `--panel-width` and `height` / `min-height` / `--panel-height` on
`:root`, `html`, or `body` in `panel.html`; the host clamps width to 280px–960px
(and viewport bounds) and height to 220px–780px (defaulting to 510px × 430px).
Only a host-generated, nonce-authorized binding/action bridge executes
JavaScript. Authored JavaScript is unsupported. Panel parameters are JSON data
and are never interpolated as markup. Changes to panel HTML change the package
identity, invalidating saved state from the previous package just as a changed
game declaration does.
