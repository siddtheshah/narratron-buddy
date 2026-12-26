# Narratron Task List

## Adventures
- [ ] Tune planner `read_lore` / `search_lore` fallback and `deep_planning.depth` prompting on lore-heavy adventures.
  - On `pantheon-of-hearts` (`depth=2`), `gemini-3.5-flash-lite` returned `done=True read=[] search=[]` on T1–T4 even when relevant lore fell just outside the top 6 `PredicateQuestion` picks (e.g. Medusa scored 0.45 on T3).

## Game Panels & Deprecating `view`

Keep `panel.html` 100% passive (zero authored JavaScript, sandboxed iframe, strict CSP, no `innerHTML`) and extend the trusted bridge with small, statically inspectable declarative directives so all games can migrate off `view` and eliminate raw CEL strings in Go game definitions.

- [x] [Completed: Antigravity] Extend `game_engine/panel_html.py` and `frontend/game/game-panel-bridge.ts` with bounded declarative directives (no `innerHTML`, no authored scripts):
  - `<template data-panel-repeat="...">` (with optional `data-panel-key` and a hard item-count cap) using `cloneNode` and in-place DOM updates (`textContent`, `hidden`, `disabled`, `appendChild`/`remove`) so focus, inputs, and CSS transitions survive updates.
  - Item-bound / parameterized action arguments (validated server-side against transition schema, permission, and guard) so repeated controls do not hit `MaxPanelActions = 64`.
  - Safe dynamic visuals: `data-panel-src` restricted to pre-inlined `svg_assets` keys, plus `data-panel-class` and either allowlisted `data-panel-style-*` properties (no `url()`) or a geometry-only SVG subset for dynamic diagrams/meters.
  - Optional `data-panel-tab` helper if CSS-only radio tabs / `<details>` feel too verbose.
- [x] [Completed: Antigravity] Add Go-to-CEL transpiled `ActionFn` / `ActionExprFn` helpers to `gamesdk.PanelBuilder` (`game_engine/gamesdk/view.go`, `compiler.go`) so `panel` game definitions have zero raw CEL strings (and migrate existing `panel` games: `example_adventure`, `space-funk-odyssey`, `undertow`, `example_game`).
- [x] [Completed: Antigravity] Migrate the 5 remaining `view` adventures to `panel`:
  - `the-vesper-line` (no repeats, 11 actions, 26-child dynamic inline SVG diagram, `canvas_api`)
  - `the-trader` (4 repeats, 16 actions, 3-child dynamic inline SVG)
  - `pantheon-of-hearts` (10 repeats, 8 actions, form/input, tabs, dynamic SVG icons)
  - `peaks-of-tianmu` (17 repeats incl. nested tool/elixir choices, 14 actions, 2 dynamic inline SVGs, tabs)
  - `wacky-chess` (13 repeats, 6 view actions over board squares + game controls, dynamic SVG pieces, tabs)
- [ ] [Claimed: Antigravity | Deadline: 2026-12-26T20:35:32Z] Deprecate and remove `view` from `gamesdk`, `game_engine`, and the frontend once all 5 adventures are migrated.
  - Note: `rendered_canvas` (`jewels-of-the-enigmatic-sea`, `games/canvas_scene_demo`) shares `ViewNode` in `gamesdk` and remains separate.

## Auth, Security & Monetization

- [ ] Add rate limits for registration/login, password reset, join-key resolution, uploads, payment attempts, and Live WebSocket connections.
- [ ] Use secure production auth cookies and CSRF protection for authenticated state-changing endpoints.
- [ ] Require authenticated theater ownership (or the active baton holder where appropriate) for agent start, stop, and status endpoints.
  - The current lifecycle endpoints accept a theater ID without checking the caller's identity or authorization.
- [ ] Cloudflare

## Walkable 3D Adventure Prototype

Build a small Blender-authored adventure to validate exploration and dynamic
objects through the game-to-canvas API. Package reusable assets ahead of play;
use browser rendering with Three.js and keep authoritative game state on the
server. Live asset generation and server-rendered video are later options.

- [ ] Extend the theater asset catalog and adventure packaging for worlds and reusable entity definitions.
  - Pin world/model revisions and their spatial metadata together; validate references before play and preserve assets through import, export, and save/load.
  - Define model, collider, animation, and interaction metadata separately; importing a model does not automatically give it game behavior.
  - Preload the current room's assets, cache reusable models, and release unused renderer resources.
- [ ] Add a dedicated 3D canvas view with walking, looking, target selection, and object animation.
  - Support adding, moving, and removing independent model instances at runtime.
  - Start with one shared player controlled by the active orator; keep spectator cameras private and prevent spectator movement from advancing the game.
  - Handle keyboard/pointer focus, text-input exclusion, Escape, blur, and reconnects without leaving movement controls held.
- [ ] Design a backward-compatible canvas API v2 spatial contract.
  - Expose world instance/asset revision, player position and body orientation, separate camera orientation, current region IDs, interaction target, and accepted observation sequence.
  - Use an explicit world coordinate system, preferably integer millimetres; retain the existing 2D image-coordinate contract for current games.
  - Add stable entity IDs and bounded observations of entity transforms and visible interaction state. Keep inventory, puzzle rules, and progression authoritative in game state.
  - Define proposed effects such as `show_world`, `spawn_entity`, `update_entity`, `remove_entity`, and `play_entity_animation`, including passage/collision changes and explicit player repositioning.
- [ ] Implement spatial input ingestion and binding to game transitions.
  - Add semantic events such as `region_entered`, `region_exited`, `target_activated`, and `movement_completed`, with declarative mappings to named game transitions.
  - Record authenticated input ownership, unique input/event IDs, world identity, and the accepted pose snapshot used for each interaction; reject forged or stale evidence and deduplicate retries.
  - Validate movement boundaries, blocked routes, and interaction reach on the host. Detect region crossings along movement paths so brief crossings are not lost between updates.
  - Keep smooth browser movement and bounded spatial updates separate from persisted game actions. Define spatial sequencing separately from game/canvas revisions so camera updates do not continuously invalidate interactions.
  - Use ordinary validated transitions for meaningful actions; use the existing `triggering` flag to narrate discoveries and puzzle changes without narrating every movement update.
- [ ] Extend shared game/canvas commits, persistence, and recovery for spatial state and effects.
  - Stage world/entity changes with game state, roll back rejected actions, and restore the world instance, accepted player pose, entity states, and consumed event identities on save/load and reconnect.
  - Define pose checkpoint frequency separately from per-frame rendering and game commits; preserve atomicity for important game changes.
  - Maintain Python/Go CEL evaluation parity, capability checks, and observation/effect resource bounds.
- [ ] Validate the complete prototype flow: walk into a trigger area, discover the key, collect it, spawn or reveal another object, unlock and animate the door, and enter the second room.
  - Verify proximity/permission checks, blocked movement, duplicate and stale inputs, region crossings, persistence failure rollback, save/load, reconnects, and private spectator cameras.
  - Measure initial load, asset bytes, memory use, and frame rate on a representative laptop and phone with dynamic objects present; use these results to evaluate future streaming or server rendering.

## Native iOS Mobile App
-

## Quality Testing

- [ ] Test Deepseek V4.1-flash as an alternative to gemini.
   - Can use LiteLLM as a wrapper to get compatibility with ADK agents in story modules.

### Other refactors

- [ ] Eliminate traces of 'named element' terminology.
- [ ] Reduce direct image file os path checking. Make better interfaces to access image content within a theater.
