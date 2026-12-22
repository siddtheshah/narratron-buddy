# Narratron Task List

- [ ] [Claimed: Codex | Deadline: 2026-12-22T18:28:40Z] Remove completed entries from the task list.

## Music
- [x] [Completed: Codex] Restore music catalog indexing and reuse on mounted storage

## Adventures
- [x] [Completed: Antigravity] Recover story recording from slow model calls without duplicate work and stress test the adventure CLI.
- [x] [Completed: Codex] Replace adventure resource counts with one vote per registered user and a public score on web and iOS.
- [x] [Completed: Codex] Fix `pantheon-of-hearts` recorder validation failures on `Player Activity Log`.
  - Live 6-turn benchmark hit `Sticky note divider count mismatch` on Turn 1 and `Invalid sticky value length` on Turn 4/5, blocking subsequent turns and driving 19 recorder calls.
- [ ] Fix responder `SceneReaction` `proposed_factual_changes[].info` 500-char validation failures.
  - Observed on `umbral-dungeon` Turns 6–7 in baseline runs (`String should have at most 500 characters`), causing full responder + decision selection retries.
- [ ] Investigate low/zero cross-turn prefix caching across `planner`, `responder`, and `recorder`.
  - Live benchmarks showed `cached=0` on almost all calls for all three roles (only one run hit 3,595 cached tokens on `responder`); audit static/history/volatile prompt ordering and implicit cache thresholds.
- [ ] Tune planner `read_lore` / `search_lore` fallback and `deep_planning.depth` prompting on lore-heavy adventures.
  - On `pantheon-of-hearts` (`depth=2`), `gemini-3.5-flash-lite` returned `done=True read=[] search=[]` on T1–T4 even when relevant lore fell just outside the top 6 `PredicateQuestion` picks (e.g. Medusa scored 0.45 on T3).
- [ ] Update legacy ADK/tool wording in adventure `PLANNER.md` files.
  - `adventures/pantheon-of-hearts/lore/PLANNER.md` (lines 3 & 5) still references checking sticky schemas before updating and "eight lore reads and eight searches per run."
- [ ] Investigate missing-lore warning for `lore/nemesis_and_rooms_palette.md` in `umbral-dungeon`.
  - Baseline run logged `Lore document was not found` twice during Turn 1 reads despite the file existing in `adventures/umbral-dungeon/lore/`.


## Auth, Security & Monetization
- [ ] Add rate limits for registration/login, password reset, join-key resolution, uploads, payment attempts, and Live WebSocket connections.
- [ ] Use secure production auth cookies and CSRF protection for authenticated state-changing endpoints.
- [ ] Require authenticated theater ownership (or the active baton holder where appropriate) for agent start, stop, and status endpoints.
  - The current lifecycle endpoints accept a theater ID without checking the caller's identity or authorization.
- [ ] Cloudflare
- [x] [Completed: Antigravity] Allow users to set a display name separate from their account username, preferring display name over username across the app.
  - Added optional `display_name` column (`storage/schema/postgres.sql`, `scripts/migrate_cloud_sql_schema.py`) with validation/content filtering and fallback to `username` (`storage/database.py`).
  - Exposed `display_name` alongside `username` in auth/profile, friends/friend-theaters, presence/active viewers, baton, chat/suggestions (keeping `profile_username` for blocking and profile links), and blocked-user payloads.
  - Updated web frontend (auth modal with immutable-username registration notice + optional display name, topbar, profile identity & settings editor, friends, canvas baton, chat/popout, mobile remote) and iOS models/views (`AuthModels`, `TheaterModels`, `RemoteModels`, `ModerationModels`, `AuthView`, `TheaterLobbyView`, `PartyTab`, `WatchTab`, `TheaterRemoteStore`), verified with backend pytest, Playwright UI tests, TypeScript check, and Ruff.

## Walkable 3D Adventure Prototype

Build a small Blender-authored adventure to validate exploration and dynamic
objects through the game-to-canvas API. Package reusable assets ahead of play;
use browser rendering with Three.js and keep authoritative game state on the
server. Live asset generation and server-rendered video are later options.

- [x] Create a reproducible Blender scene and export workflow.
  - Locate or install Blender; keep the editable `.blend` source and an optional build script alongside the prototype assets. Run project Python tooling through `uv`.
  - Build two connected rooms using simple geometry and plain materials: a table, collectible key, chest, and separate animated door.
  - Export GLB assets with stable entity IDs, named spawn points, interaction targets, collision shapes, and trigger volumes. Keep objects that move or disappear separate from the environment.
  - Define units, origin, axis directions, and export transforms; verify consistent scale and orientation in the browser.
  - Target an initial scene download under 5 MB; measure the actual export size. No paid generation is required for this prototype.
  - Completed in `adventures/example_adventure/worlds/library_of_origins/`: editable source, `uv` build launcher, complete and reusable GLBs, spatial manifest, Blender renders, and Three.js preview. Scene approximately 2.05 MB; Chromium verification covers scale/orientation, door animation, and key visibility. See the world README for commands and prototype limitations.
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
- [x] Update the game-to-canvas design document to distinguish implemented behavior from planned behavior.
  - Updated `site_docs/game_canvas_interface.md` with an implementation status table and section callouts separating live-host behavior (still-image and game-page observations, atomic `show_scene`/`put_stamp`/`remove_stamp` commits, and live `key_pressed` keyboard shortcut wiring) from planned/contract-only pointer and canvas-edit events (`event: null`), unimplemented output commands (`show_animation`, `set_stamp_tray`, `set_overlay`), animation catalog adapter, and receipt/replay recovery.
- [ ] Validate the complete prototype flow: walk into a trigger area, discover the key, collect it, spawn or reveal another object, unlock and animate the door, and enter the second room.
  - Verify proximity/permission checks, blocked movement, duplicate and stale inputs, region crossings, persistence failure rollback, save/load, reconnects, and private spectator cameras.
  - Measure initial load, asset bytes, memory use, and frame rate on a representative laptop and phone with dynamic objects present; use these results to evaluate future streaming or server rendering.

## Native iOS Mobile App

Build a native Swift/SwiftUI iOS app (`ios/`) that delivers parity with the web
mobile remote (`frontend/remote/`) while adding native iOS capabilities that
mobile Safari cannot support reliably: hardware/system button microphone
control, continuous voice while minimized or screen-locked, and second-screen
TV/projector mirroring and Picture-in-Picture.

- [x] Finish macOS/Xcode setup and scaffold the iOS workspace (`ios/`).
  - Xcode license agreed; created `ios/Narratron.xcodeproj` (SwiftUI, iOS 17+ target + iOS 18+ Control Center widget extension `NarratronWidgetExtension`) backed by local Swift Package `ios/NarratronKit` and documented setup in `ios/README.md`.
  - Supports selectable server origins (`https://narratron.app` default plus custom LAN / `--testing_use_local` dev servers with local-network permissions) and Universal Links / `narratron://` deep links.
  - Note: run `sudo xcodebuild -runFirstLaunch` (and `xcodebuild -downloadPlatform iOS` if using Simulator) plus select your Apple Developer Team in Xcode before deploying to a physical iPhone.
- [x] Add native-client backend compatibility hooks.
  - Extended `_auth_token_from_request` in `api_server/shared.py` with `bearer_token_from_request` (`Authorization: Bearer <token>`) and updated `api_server/auth.py` (`X-Narratron-Client: native` token response & Bearer logout) and `api_server/clip_recording.py` (native Bearer WS access without browser `Origin` while preserving CSWSH protection for cookies).
  - Verified Apple's native CoreAudio Opus encoder (`AVAudioConverter` + `kAudioFormatOpus`, 16 kHz mono, 20ms @ 24 kbps — zero third-party C libraries required) round-trips cleanly through `services/audio_codecs.py` (`LiveAudioDecoder`), with unit coverage in `services/audio_codecs_test.py`.
- [x] Implement native authentication, Keychain storage, and theater lobby.
  - Implemented `KeychainTokenStore`, `NarratronAPIClient`, `NarratronSessionStore`, `AuthView`, and `TheaterLobbyView` (login, registration with age attestation, password reset, local dev auto-login, My Theaters, Friend Theaters, Join by Key/URL, Quick Deploy premade adventures).
- [x] Build the real-time state sync layer and role-gated navigation shell.
  - Implemented `TheaterRemoteStore`, `/ws/canvas-state` + `/ws/doodle` WebSocket streams, `NWPathMonitor`-aware reconnection, 4 role-gated tabs (**Assets**, **Remote**, **Watch**, **Party**), incoming 30s baton-pass modal, connection badge, and toast banners.
- [x] Implement the Remote tab (controls, typed commands, and native clip sharing).
  - Implemented `RemoteControlsTabView` (Agent power toggle with 402 credit errors, Collab toggle, Scene & Music control bars, Adventure Mode Direction, Command composer sheet, and 30s `/ws/clip-recording` with `AVPlayer` preview, Save to Photos, and native Share Sheet).
- [x] Implement the Assets and Party tabs.
  - Implemented `AssetsTabView` + `MusicBrowserSheet` (Browse Music + Scenes/Characters/Animations double-tap carousels with haptics) and `PartyTabView` (Join Key copy/share, Orator badge + Take Back Baton, Connected Viewers, Contributors).
- [x] Implement the Watch tab (preview, independent audio, Chat, Agent/Avatar, Story, and Game).
  - Implemented `WatchTabView`, `WatchAudioPlayer` + `SpeechQueueCoordinator` (shuffled playlists & generation-synced speech queue), Chat (suggestions, upvote/withdraw), Agent thought + avatar poster stage, Adventure Mode `story_log.jsonl` turn view, and authenticated `WKWebView` Game bridge.
- [x] Build the native live voice pipeline and background ("minimized") voice session.
  - Implemented `OpusStreamEncoder` (48 kHz->16 kHz CoreAudio native Opus), `AgentLiveSocketClient` (`activity_start`/`activity_end`/5s pings), and `LiveVoiceController` (`AVAudioEngine`, `.playAndRecord` + `.voiceChat`, `UIBackgroundModes: audio`, armed muted background session via `AVAudioApplication.shared.setInputMuted(true)`, interruption & route-change recovery).
- [x] Add button-based mic & remote controls (hardware, system UI, and Live Activities).
  - Implemented tactile PTT/Toggle mic button with Core Haptics + VU ring, AirPods/headset mute gesture (`AVAudioApplication.inputMuteStateChangeNotification`), `AppIntents` (`ToggleNarratronMicIntent`, `StartSpeakingIntent`, `StopSpeakingIntent`, `NextSceneIntent`, `GenerateSceneIntent` for iPhone Action Button & Shortcuts), `NarratronWidgetExtension` (`ActivityKit` Dynamic Island + Lock Screen Live Activity & iOS 18 `ControlWidget`), hardware keyboard Spacebar toggle, and `GCController` Bluetooth clicker/controller bindings.
- [x] Implement Screen Mirroring, Second-Screen Clean Stage, AirPlay, and Picture-in-Picture.
  - Implemented `ExternalDisplayManager` + `ExternalDisplaySceneDelegate` + `ExternalStageView` (automatic secondary `UIWindowScene` clean 16:9 TV/projector stage with Native Clean Stage and Full `/obs` Stage modes), `AirPlayRoutePicker`, and `CanvasPictureInPictureController` (`AVSampleBufferDisplayLayer` floating canvas preview).
  - *(Optional follow-up)* ReplayKit Screen Share to Agent (`RPBroadcastUploadExtension`) streaming throttled JPEG frames via `LiveVoiceController.sendScreenFrame`.
- [x] [Completed: Codex] Match the iOS cast stage to the fullscreen web canvas and forward stage audio.
- [x] [Completed: Codex] Register the dedicated cast stage on iOS 27 and verify the Device Hub path.

### App Store review

See the [Narratron 1.0 submission guide](ios/AppStoreReview.md) for the listing draft, upload steps, and reviewer walkthrough.

- [x] Build and verify an unsigned iOS Release archive for version `1.0`, build `1`, with the app icon, widget extension, and UserDefaults privacy manifest.
- [x] Add native account deletion, lobby Privacy Policy & Terms of Use links, and in-theater Party-tab content reporting (iOS + web mobile). Swift API tests and Playwright tests pass for deletion, reporting, and failure handling.
- [x] Sign and upload a build to App Store Connect for internal TestFlight.
  - Narratron 1.0 (build 6) was uploaded and assigned to Internal Testing. Upload and validate a follow-up build after the iOS browser checkout cleanup below.
- [ ] Provision and verify the production App Review demo account.
  - Choose a project-controlled email for registration. Give the account ownership of a seeded demo theater and credits for repeated live voice and scene generation tests. Verify username and password sign-in from a fresh install, then enter the credentials and reviewer contact details in App Store Connect.
- [ ] Finish the product page and App Store Connect declarations.
  - Capture final-build screenshots for a large iPhone and a 13-inch iPad. Finalize the listing copy, copyright, content rights, age rating, export compliance, availability, pricing, and release settings. Complete the Digital Goods and Services questionnaire and DSA trader status when applicable.
- [ ] Publish a final privacy policy and a support page with a monitored contact.
  - Verify how Narratron and its providers collect, share, and retain account data, payments, diagnostics, live voice, and user content. Use those findings to complete App Privacy and update the public policy.
  - Completed in code: finalized `site_docs/privacy_policy.md`, `site_docs/terms_of_service.md`, `site_docs/support.md` (`/support` and `/docs/support` routes, web topbar/footer/docs links, and iOS Auth/Lobby Support links) for Narratron LLC (`narratron.app@gmail.com`). Pending: production deploy and App Privacy questionnaire in App Store Connect.
- [ ] Disclose third-party AI sharing and obtain explicit permission before sending personal data. Verify the consent flow for live voice and text inputs.
  - Completed in code: added versioned, per-account `AIDataSharingConsentStore`, `AIDataConsentSheet`, and strict opt-in gating across live voice, agent start, typed commands, AI suggestions, AI orator actions, and `NarratronAppIntents` (with Lobby & active theater revocation controls and updated `privacy_policy.md`). Pending: physical-device verification on TestFlight.
- [ ] Verify that account deletion cleans up or quarantines the user's data per the policy.
  - Completed in code: resolved audit item S16 via `AccountLifecycleService` (`services/account_lifecycle.py`) and durable `theater_ownership_records` tombstones — stopping active live sessions, deleting local/GCS theater files, editor drafts, and personal stamp blobs, invalidating cookie + Bearer tokens, rejecting unowned/tombstoned redeployments in `deploy_existing_theater`, and aligning `privacy_policy.md`, `terms_of_service.md`, and `support.md`. Pending: disposable-account verification against production.
- [ ] Verify filtering, reporting, and blocking for shared and AI-generated content. Provide a reviewer-accessible path to those controls. If **Watch → Game** ships, address the hosted-game index, universal links, and age restrictions under App Review Guideline 4.7.
  - Completed in code: added server-side `ContentFilter` (`services/content_filter.py`) across chat, `/suggest`, WebSocket canvas text annotations, and profile bios; added `user_blocks` API + iOS/web mobile blocking UI (`BlockedUsersSheet` in Lobby and Party tab, Party/Chat block controls, immediate chat hiding, and owner-block enforcement); gated **Watch → Game** off for iOS 1.0 (`NarratronFeatureFlags.hostedGamePanelsEnabled = false`); added widget + app `PrivacyInfo.xcprivacy` manifests (`NSPrivacyTracking = false`, `CA92.1`), `ITSAppUsesNonExemptEncryption = false`, updated `NSLocalNetworkUsageDescription`, and `#if DEBUG`-gated Localhost server shortcuts. Pending: production verification and App Store Connect age-rating questionnaire.
- [x] [Completed: Codex] Implement configurable StoreKit credit purchases and server fulfillment for iOS.
- [x] [Completed: Codex] Record the StoreKit verification and App Review follow-up tasks.
- [x] [Completed: Codex] Verify StoreKit sandbox purchase fulfillment on a physical iPhone.
  - On December 22, 2026, a development-signed Debug build on an iPhone 15 Pro redeemed a Starter pack against the staged Cloud Run revision. Staging logged one successful HTTP 200 redemption. The iPhone showed 300 credits, and Cloud SQL confirmed the balance rose from 200 to 300.
- [ ] Verify duplicate delivery and refunds in the Apple sandbox.
  - Confirm one purchase ledger entry and that a delivery retry leaves the balance unchanged. Route Apple's sandbox notification URL to a backend with StoreKit enabled, then verify a sandbox refund deducts 100 credits. Follow [the iOS purchase guide](ios/README.md#app-store-credit-purchases).
- [ ] Remove legacy browser checkout from the iOS release and retest StoreKit.
  - App Review cited card payment collection outside in-app purchase under Guideline 2.5.19. Build 6 uses StoreKit in the credit picker and still ships the legacy browser checkout code, messages, and checkout deep-link handling. Remove those paths from the iOS release and retain Stripe checkout on the website.
  - Inspect the new Release archive for leftover browser checkout paths and upload it to TestFlight. Confirm the live Narratron backend serves the StoreKit catalog, then repeat the Starter purchase on the exact build intended for review.
- [ ] Complete the credit pack metadata and resubmit iOS 1.0 with all three consumables.
  - The Paid Apps Agreement is active. App Store Connect has three U.S. consumable drafts: Starter (100 credits, $4.99), Pro (400 credits, $17.99), and Ultra (1,000 credits, $39.99).
  - Confirm pack prices, tax category, and launch storefronts. Upload an App Review screenshot for each pack and complete the Digital Goods and Services questionnaire if shown. Configure the production App Store Server Notifications V2 endpoint before release.
  - Address Apple's open review issue. Provide the allowlisted demo login and the **Lobby → Buy Credits** walkthrough in App Review Information. Add the verified build and all three packs to the same review submission.
- [x] Investigate the macOS Opus encoder test failure (`.converterCreationFailed`), reproduced on the unchanged branch.
  - Hardened `OpusStreamEncoder` with explicit mono `AVAudioChannelLayout` and multi-candidate CoreAudio fallback, verified 16 kHz mono Opus round-trip through `services/audio_codecs.py`, fixed the stale pure-viewer tab assertion in `SpeechQueueAndStoryLogTests`, and confirmed all 36 `NarratronKit` tests pass.
- [ ] Run the reviewer walkthrough against production on a physical iPhone and iPad using the signed TestFlight build.
  - Verify live voice and microphone permission recovery, a 15-minute background and lock-screen session, call interruption, Wi-Fi-to-cellular handoff, AirPods mute, Action Button, widget controls, AirPlay/HDMI mirroring, and Picture-in-Picture. Select the verified build and submit after the open review requirements are addressed.


## Quality Testing
- [ ] Test Deepseek V4.1-flash as an alternative to gemini.
   - Can use LiteLLM as a wrapper to get compatibility with ADK agents in story modules.

### Other refactors

- [ ] Eliminate traces of 'named element' terminology.
- [ ] Reduce direct image file os path checking. Make better interfaces to access image content within a theater.


## Canvas UI

- [x] [Completed: Codex] Keep the canvas top bar visible when revealing hidden sticky notes and prevent page scrolling.

