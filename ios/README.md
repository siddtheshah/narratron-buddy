# Narratron Native iOS App

Native SwiftUI iOS client (`iOS 17+`, with `iOS 18+` Control Center widgets) for Narratron,
providing parity with the web mobile remote (`frontend/remote/`) plus native capabilities:

- **Continuous Background Voice**: `UIBackgroundModes: audio` + armed `AVAudioSession` (`.playAndRecord`, `.voiceChat`) so you can minimize Narratron or lock your phone while keeping the live Opus voice stream and WebSockets open.
- **Button-Based Mic Control**:
  - Tactile on-screen Push-to-Talk (hold) & Tap-to-Toggle button with Core Haptics + VU meter ring
  - **AirPods / Headset Mute Gesture** (`AVAudioApplication.setInputMuteStateChangeHandler`)
  - **iPhone Action Button & Shortcuts** (`AppIntents`: `ToggleNarratronMicIntent`, `NextSceneIntent`, `GenerateSceneIntent`)
  - **Dynamic Island, Lock Screen Live Activity & Control Center Widget** (`NarratronWidgetExtension`)
  - **External Bluetooth Keyboard / Game Controller / Foot Pedal** (`Spacebar` & `GCController`)
- **Screen Mirroring & Multitasking**:
  - **Second-Screen Theater Mode**: Connect via AirPlay Screen Mirroring or USB-C/HDMI to project a clean 16:9 stage (native clean stage or full `/obs` stage) on a TV/projector while keeping Remote controls private on your iPhone.
  - **AirPlay Route Picker** (`AVRoutePickerView`)
  - **Picture-in-Picture Canvas Preview** (`AVPictureInPictureController`) to float the live scene over other apps (e.g., D&D Beyond or Notes) while background voice remains open.

## Structure

- `ios/NarratronKit/` — Local Swift Package containing API client, Bearer/Keychain auth, WebSocket streams, Apple CoreAudio native Opus encoder (`AVAudioConverter` + `kAudioFormatOpus`, zero third-party dependencies), audio/speech queue coordinator, shared App Intents, and observable stores.
- `ios/NarratronApp/` — Main iOS SwiftUI app target.
- `ios/NarratronWidgetExtension/` — WidgetKit extension for Dynamic Island / Lock Screen Live Activity and iOS 18 Control Center microphone widget.
- `ios/Narratron.xcodeproj/` — Xcode project referencing `NarratronKit`, `Narratron`, and `NarratronWidgetExtension`.

## Running & Testing

1. **Run `NarratronKit` unit tests** (fast, runs natively on macOS):
   ```bash
   swift test --package-path ios/NarratronKit
   ```
2. **Build the full iOS app + Widget Extension from CLI**:
   ```bash
   xcodebuild -project ios/Narratron.xcodeproj -scheme Narratron -destination 'generic/platform=iOS' CODE_SIGNING_ALLOWED=NO build
   ```
3. **Run on a physical iPhone (recommended for background audio, AirPods stem mute, Action Button, and TV mirroring)**:
   - Open `ios/Narratron.xcodeproj` in Xcode.
   - Select your Apple Developer Team under **Signing & Capabilities** for both **Narratron** and **NarratronWidgetExtension** (and update the bundle IDs if needed, e.g., `com.yourname.narratron` and `com.yourname.narratron.widgets`).
   - Connect your iPhone and press Run (`Cmd+R`).
4. **Testing against a local Narratron server**:
   - Start Narratron on your Mac: `uv run main.py --testing_use_local --host 0.0.0.0`
   - In the iOS app sign-in screen, expand **Server** and enter `http://<your-mac-lan-ip>:8000`, then tap **Quick Sign In as localtest**.
5. **Binding the iPhone Action Button**:
   - On iPhone 15 Pro / 16+, open **Settings → Action Button → Shortcut → Narratron → Toggle Narratron Microphone**.
