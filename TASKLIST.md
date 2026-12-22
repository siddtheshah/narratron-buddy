# Narratron Task List

## Adventures

- [x] [Completed: Antigravity] Fix responder `SceneReaction` `proposed_factual_changes[].info` 500-char validation failures.
  - Observed on `umbral-dungeon` Turns 6–7 in baseline runs (`String should have at most 500 characters`), causing full responder + decision selection retries.
- [ ] Investigate low/zero cross-turn prefix caching across `planner`, `responder`, and `recorder`.
  - Live benchmarks showed `cached=0` on almost all calls for all three roles (only one run hit 3,595 cached tokens on `responder`); audit static/history/volatile prompt ordering and implicit cache thresholds.
- [ ] Tune planner `read_lore` / `search_lore` fallback and `deep_planning.depth` prompting on lore-heavy adventures.
  - On `pantheon-of-hearts` (`depth=2`), `gemini-3.5-flash-lite` returned `done=True read=[] search=[]` on T1–T4 even when relevant lore fell just outside the top 6 `PredicateQuestion` picks (e.g. Medusa scored 0.45 on T3).
- [x] [Completed: Antigravity] Update legacy ADK/tool wording in adventure `PLANNER.md` files.
  - Updated `adventures/example_adventure/lore/PLANNER.md`, `adventures/pantheon-of-hearts/lore/PLANNER.md`, and `adventures/umbral-dungeon/lore/PLANNER.md` (the latter two are gitignored content packages ready to upload via `scripts/content.py`).
- [x] [Completed: Antigravity] Investigate missing-lore warning for `lore/nemesis_and_rooms_palette.md` in `umbral-dungeon`.
  - Root cause: `PLANNER.md` referenced `lore/nemesis_and_rooms_palette.md`, which `LoreLibrary.read_lore` passed directly to `read_lore_document` relative to `lore/` (resolving to `lore/lore/nemesis_and_rooms_palette.md`). Fixed by stripping a redundant leading `lore/` prefix in `LoreLibrary.read_lore` when not matching a real visible path.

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

Build a native Swift/SwiftUI iOS app (`ios/`) that delivers parity with the web
mobile remote (`frontend/remote/`) while adding native iOS capabilities that
mobile Safari cannot support reliably: hardware/system button microphone
control, continuous voice while minimized or screen-locked, and second-screen
TV/projector mirroring and Picture-in-Picture.

- [x] [Completed: Codex] Add searchable, directly editable theater settings to the iOS app.
  - Discover editable entries from the shared theater defaults and save each change independently.
- [ ] Add optional ReplayKit screen sharing to the agent with `RPBroadcastUploadExtension` and throttled JPEG frames sent through `LiveVoiceController.sendScreenFrame`.

### App Store review

See the [Narratron 1.0 submission guide](ios/AppStoreReview.md) for the listing draft, upload steps, and reviewer walkthrough.

- [x] [Completed: Codex] Prepare the production demo account for App Review.
  - Verified native sign-in and saved the demo credentials in App Store Connect. The account owns the seeded **App Review Demo** theater and had 400 credits after sandbox testing.
- [ ] Finish the product page and App Store Connect declarations.
  - Capture final-build screenshots for a large iPhone and a 13-inch iPad. Finalize the listing copy, copyright, content rights, age rating, export compliance, availability, pricing, and release settings. Complete the Digital Goods and Services questionnaire and DSA trader status when applicable.
- [ ] Publish the [privacy policy](site_docs/privacy_policy.md), [terms](site_docs/terms_of_service.md), and [support page](site_docs/support.md) to production if needed, then complete the App Privacy questionnaire.
  - Check that the support contact is monitored. Verify how Narratron and its providers collect, share, and retain account data, payments, diagnostics, live voice, and user content. Use those findings to complete App Privacy and update the public policy as needed.
- [ ] Verify AI data sharing consent on a physical device using TestFlight.
  - Check that the app discloses third-party AI sharing and requires permission before sending live voice or text. Verify that revoking consent from the lobby or active theater stops further sharing.
- [ ] Verify that account deletion cleans up or quarantines the user's data per the policy.
  - Use a disposable production account to verify that deletion ends active sessions, invalidates sign-in tokens, handles stored data according to the policy, and prevents redeployment of deleted theaters.
- [ ] Verify filtering, reporting, and blocking for shared and AI-generated content. Provide a reviewer-accessible path to those controls. If **Watch → Game** ships, address the hosted-game index, universal links, and age restrictions under App Review Guideline 4.7.
  - In production, verify filtering for chat, suggestions, canvas text, and profile bios. Test reporting under **Party → Safety & Feedback** and blocking from **Party** or **Chat**.
- [x] [Completed: Codex] Remove legacy browser checkout from iOS and upload a new review build.
  - Checked the Release archive for legacy payment paths, uploaded Narratron 1.0 (build 7), and made it available to Internal Testing in TestFlight.
- [x] [Completed: Codex] Verify Starter fulfillment, duplicate delivery, and a sandbox refund on TestFlight build 7.
  - On the iPhone 15 Pro, the Starter purchase raised the production demo balance from 400 to 500 across Apple's sandbox notification and the app's redemption request. The approved sandbox refund returned the balance to 400. Verified the balance in production and correlated the requests in Cloud Run.
- [x] [Completed: Codex] Complete the credit pack metadata and resubmit iOS 1.0 with all three consumables.
  - Uploaded the on-device purchase screen for Starter (100 credits, $4.99), Pro (400 credits, $17.99), and Ultra (1,000 credits, $39.99). Saved the reviewer walkthrough and configured the production and sandbox App Store Server Notifications URLs.
  - Submitted build 7 and all three credit packs together on December 22, 2026. All four items entered **Waiting for Review**. [App Store Connect submission](https://appstoreconnect.apple.com/apps/6840780483/distribution/reviewsubmissions/details/479dde1c-04d1-4ee8-b307-945d62b81a81)
- [ ] Run the reviewer walkthrough against production on a physical iPhone and iPad using the signed TestFlight build.
  - Verify live voice and microphone permission recovery, a 15-minute background and lock-screen session, call interruption, Wi-Fi-to-cellular handoff, AirPods mute, Action Button, widget controls, AirPlay/HDMI mirroring, and Picture-in-Picture.

## Quality Testing

- [ ] Test Deepseek V4.1-flash as an alternative to gemini.
   - Can use LiteLLM as a wrapper to get compatibility with ADK agents in story modules.

### Other refactors

- [ ] Eliminate traces of 'named element' terminology.
- [ ] Reduce direct image file os path checking. Make better interfaces to access image content within a theater.
