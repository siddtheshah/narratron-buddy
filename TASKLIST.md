# Narratron Task List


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
- [ ] Update the game-to-canvas design document to distinguish implemented behavior from planned behavior.
  - The live host already supports still-image observations and atomic game/stamp changes; it currently applies only `put_stamp` and `remove_stamp` output commands.
  - The live observation adapter currently returns `event: null`; event schemas and evaluator support alone do not provide an input pipeline. Keyboard shortcuts also need live host/frontend wiring.
- [ ] Validate the complete prototype flow: walk into a trigger area, discover the key, collect it, spawn or reveal another object, unlock and animate the door, and enter the second room.
  - Verify proximity/permission checks, blocked movement, duplicate and stale inputs, region crossings, persistence failure rollback, save/load, reconnects, and private spectator cameras.
  - Measure initial load, asset bytes, memory use, and frame rate on a representative laptop and phone with dynamic objects present; use these results to evaluate future streaming or server rendering.

## Native iOS Mobile App

Build a native Swift/SwiftUI iOS app (`ios/`) that delivers parity with the web
mobile remote (`frontend/remote/`) while adding native iOS capabilities that
mobile Safari cannot support reliably: hardware/system button microphone
control, continuous voice while minimized or screen-locked, and second-screen
TV/projector mirroring and Picture-in-Picture.

- [ ] Finish macOS/Xcode setup and scaffold the iOS workspace (`ios/`).
  - Accept the Xcode license (`sudo xcodebuild -license`), install an iOS Simulator runtime if needed (`xcodebuild -downloadPlatform iOS`), and configure an Apple Developer Team ID for physical iPhone deployment (required to test background audio, AirPods mute gestures, Action Button, and external displays).
  - Create `ios/Narratron.xcodeproj` (SwiftUI, iOS 17+ target with iOS 18+ enhancements for Control Center widgets) backed by a local Swift Package (`ios/NarratronKit`) for unit-testable API models, networking, WebSocket state machines, and Opus encoding.
  - Support selectable server origins (`https://narratron.app` default plus custom LAN / `--testing_use_local` dev servers with local-network permissions) and Universal Links / `narratron://` deep links for opening theater URLs directly in the app.
- [ ] Add native-client backend compatibility hooks.
  - Extend `_auth_token_from_request` in `api_server/shared.py` to accept `Authorization: Bearer <token>` alongside the existing `auth_token` cookie/query param, and provide a token response path for native login/registration so iOS can persist sessions in Keychain without relying on browser cookies or breaking future CSRF protection.
  - Update `/ws/clip-recording` in `api_server/clip_recording.py` to allow authenticated native WebSocket clients that do not send a browser `Origin` header or cookie.
  - Add a Python/Swift integration test confirming raw Opus packets encoded on iOS (16 kHz mono, 20ms/30ms @ 24 kbps) decode cleanly through `services/audio_codecs.py` (`LiveAudioDecoder`).
- [ ] Implement native authentication, Keychain storage, and theater lobby.
  - Support login, registration (with age attestation), password reset, logout, and local dev auto-login (`/api/auth/*`), storing session credentials in iOS Keychain and handling `401` expiry gracefully across REST and WebSockets.
  - Build the mobile theater lobby: My Theaters (`GET /api/theaters`), Friend Theaters (`GET /api/friend-theaters`, `/join`), Join by Key / link (`POST /api/theaters/resolve-join-key`), and Quick Deploy from premade adventures (`GET /api/adventures`, `POST /api/theaters/create-and-deploy`).
- [ ] Build the real-time state sync layer and role-gated navigation shell.
  - Match the web mobile visual language and 4 role-gated tabs (**Assets**, **Remote**, **Watch**, **Party**) driven by `/api/theaters/{id}/remote`, `/ws/canvas-state`, and `/ws/doodle` with `NWPathMonitor`-aware automatic reconnection across Wi-Fi/cellular switches.
  - Enforce identical role gating (active orator vs. idle owner vs. pure viewer), including the incoming 30-second baton-pass request modal (`Accept` / `Decline`), connection status badge, and error toasts.
- [ ] Implement the Remote tab (controls, typed commands, and native clip sharing).
  - Wire Agent power toggle (`/agent/start`, `/agent/stop`, handling `402` insufficient credits), Audience Collaboration toggle (`/collab`), Scene bar (previous, pin/unpin, next, new image), Music bar (previous, pin/unpin, next, playlist/track picker sheet, new music), and Adventure Mode Direction (`update_story`) via `/orator-action`.
  - Add the "Direct Narratron" command sheet (`/api/orator/command`).
  - Implement 30s OBS stage clip recording (`/ws/clip-recording`) with native `AVPlayer` preview, Save to Photos (`PHPhotoLibrary`), iOS Share Sheet, and optional TikTok draft handoff.
- [ ] Implement the Assets and Party tabs.
  - **Assets** (orator): Browse Music sheet (`/playlists`, `/playlists/push`) and horizontal carousels for Scenes, Character References, and Animations (image & video thumbnails) with double-tap / haptic push to canvas.
  - **Party** (owner): Join key display with Copy & iOS Share Sheet, active orator status + "Take back baton", live Connected Viewers list (`+ Contributor`), and Contributors list (`Pass Baton` 30s request, `Pending`, `Active Orator`, `Remove`) synced via `/ws/doodle` and `/baton/*`.
- [ ] Implement the Watch tab (preview, independent audio, Chat, Agent/Avatar, Story, and Game).
  - Live canvas preview (`preview_url`, tap-to-mute/unmute overlay) paired with a native `AVPlayer` audio engine for shuffled background music playlists and generation-synced scene narration speech (`scene_speech_ready` matched against `committed_scene_speech_generation`).
  - **Chat**: `/api/chat` stream, suggestions (`💡`), upvote/withdraw, emotes, Beyond20 roll cards, and `?` user help (including personalized help & owner settings proposals).
  - **Agent**: Highlighted/wandering `agent_thought` card and 3D avatar stage (`avatar.json`, `model.glb`, `preview.webp`, action playback via lightweight embedded Three.js `WKWebView` or native GLB renderer with poster fallback).
  - **Story** (Adventure Mode): `story_log.jsonl` turn grouping (player actions, die rolls, narration, dialogue) with embedded orator input controls.
  - **Game**: Zoomable interactive game view hosting Narratron's declarative game renderer inside an authenticated `WKWebView` bridge wired to `/api/game/action` to guarantee 100% parity across game packages.
- [ ] Build the native live voice pipeline and background ("minimized") voice session.
  - Capture 16 kHz mono microphone audio via `AVAudioEngine` and `AVAudioSession` (`.playAndRecord`, mode `.voiceChat` for hardware echo cancellation & noise suppression, `.allowBluetoothHFP`, `.defaultToSpeaker`), encode raw Opus frames (`libopus` via Swift Package), and stream to `/ws/{theater_id}/agent` with `activity_start` / `activity_end` framing and 5s keepalive `ping`s.
  - Enable `UIBackgroundModes: audio` so voice capture, playback, and WebSockets remain alive when the app is minimized or the screen is locked.
  - Add an explicit armed "Background Voice Session" lifecycle that keeps the audio engine alive while muted via `AVAudioApplication.shared.setInputMuted(true)` (preventing iOS from suspending the app between turns), handles phone call/Siri interruptions (`AVAudioSession.interruptionNotification`) and Bluetooth/AirPods route changes cleanly, and provides a clear End Voice Session control to avoid unintended battery drain.
- [ ] Add button-based mic & remote controls (hardware, system UI, and Live Activities).
  - Tactile on-screen Push-to-Talk (hold) and Tap-to-Toggle mic button with Core Haptics feedback and live input-level VU meter.
  - **AirPods & headset mute button**: Support iOS 17+ `AVAudioApplication.setInputMuteStateChangeHandler` so pressing the AirPods stem or headset mute control toggles live Narratron mic transmission in foreground and background.
  - **iPhone Action Button & Shortcuts (`AppIntents`)**: Expose `ToggleNarratronMicIntent`, `StartSpeakingIntent`, `StopSpeakingIntent`, `NextSceneIntent`, and `GenerateSceneIntent` so users can bind the physical iPhone Action Button directly to mic or scene control.
  - **Dynamic Island, Lock Screen & Control Center**: Build an `ActivityKit` Live Activity (showing live theater, Listening/Muted state, and agent status with interactive Mute/End buttons) plus an iOS 18+ `ControlWidget` for one-tap Lock Screen / Control Center mic control.
  - **External Bluetooth keyboard / foot pedal / controller**: Support hardware keyboard Spacebar PTT/toggle and Bluetooth HID / `GCController` triggers for hands-free tabletop play. (Avoid overriding hardware Volume buttons in App Store builds per Apple Guideline 2.5.9.)
- [ ] Implement Screen Mirroring, Second-Screen Clean Stage, AirPlay, and Picture-in-Picture.
  - **Second-Screen Theater Mode (`UIWindowScene` external display)**: Detect AirPlay Screen Mirroring or USB-C/Lightning HDMI connections and render a clean, full-bleed 16:9 Narratron Stage (scenes, animations, narration/dialogue pane, optional doodles/game/avatar matching `/obs`, without private orator controls) on the TV/projector while keeping the iPhone screen on the private Remote controller.
  - **AirPlay Route Picker (`AVRoutePickerView`)**: Provide one-tap AirPlay audio/video routing from Remote and Watch.
  - **Picture-in-Picture Canvas Preview (`AVPictureInPictureController`)**: Float the live canvas scene over other apps (e.g., D&D Beyond or Notes) via `AVSampleBufferDisplayLayer` while background voice remains open.
  - *(Optional follow-up)* **ReplayKit Screen Share to Agent (`RPBroadcastUploadExtension`)**: Stream throttled JPEG frames from the iPhone screen over `/ws/{theater_id}/agent` (`{"type": "image", ...}`) so Narratron can observe an on-device map or app when explicitly enabled.
- [ ] Verify end-to-end on physical iPhone and prepare TestFlight distribution.
  - Run `NarratronKit` unit tests (auth/Keychain, API client, WebSocket state & reconnects, speech queue, Opus framing) and backend codec/auth tests (`uv run pytest`).
  - Validate on a physical iPhone: 15+ minute minimized & screen-locked voice session with call interruption recovery, AirPods stem mute, Action Button toggle, AirPlay/HDMI dual-screen mirroring, PiP + voice multitasking, and Wi-Fi-to-cellular handoff.
  - Configure required `Info.plist` privacy descriptions (`NSMicrophoneUsageDescription`, `NSLocalNetworkUsageDescription`, `NSPhotoLibraryAddUsageDescription`), app icon/launch screen, and TestFlight archiving.

## Quality Testing
- [ ] Test Deepseek V4.1-flash as an alternative to gemini.
   - Can use LiteLLM as a wrapper to get compatibility with ADK agents in story modules.

### Other refactors

- [ ] Eliminate traces of 'named element' terminology.
- [ ] Reduce direct image file os path checking. Make better interfaces to access image content within a theater.

