# Narratron Native iOS App

Native SwiftUI iOS client (`iOS 17+`, with `iOS 18+` Control Center widgets) for Narratron,
providing parity with the web mobile remote (`frontend/remote/`) plus native capabilities:

- **Continuous Background Voice**: `UIBackgroundModes: audio` + armed `AVAudioSession` (`.playAndRecord`, `.videoChat`) so you can minimize Narratron or lock your phone while keeping the live Opus voice stream and WebSockets open.
- **Button-Based Mic Control**:
  - Tactile on-screen Push-to-Talk (hold) & Tap-to-Toggle button with Core Haptics + VU meter ring
  - **AirPods / Headset Mute Gesture** (`AVAudioApplication.setInputMuteStateChangeHandler`)
  - **iPhone Action Button & Shortcuts** (`AppIntents`: `ToggleNarratronMicIntent`, `NextSceneIntent`, `GenerateSceneIntent`)
  - **Dynamic Island, Lock Screen Live Activity & Control Center Widget** (`NarratronWidgetExtension`)
  - **External Bluetooth Keyboard / Game Controller / Foot Pedal** (`Spacebar` & `GCController`)
- **Screen Mirroring & Multitasking**:
  - **Second-Screen Theater Mode**: Connect via AirPlay Screen Mirroring or USB-C/HDMI to play the live stage, styled dialogue, narration, music, and sound effects on a TV or projector while keeping Remote controls on your iPhone.
  - **AirPlay Route Picker** (`AVRoutePickerView`)
  - **Picture-in-Picture Canvas Preview** (`AVPictureInPictureController`) to float the live scene over other apps (e.g., D&D Beyond or Notes) while background voice remains open.

## Structure

- `ios/NarratronKit/` — Local Swift Package containing API client, Bearer/Keychain auth, WebSocket streams, Apple CoreAudio native Opus encoder (`AVAudioConverter` + `kAudioFormatOpus`, zero third-party dependencies), audio/speech queue coordinator, shared App Intents, and observable stores.
- `ios/NarratronApp/` — Main iOS SwiftUI app target.
- `ios/NarratronWidgetExtension/` — WidgetKit extension for Dynamic Island / Lock Screen Live Activity and iOS 18 Control Center microphone widget.
- `ios/Narratron.xcodeproj/` — Xcode project referencing `NarratronKit`, `Narratron`, and `NarratronWidgetExtension`.

## Running & Testing

For TestFlight and App Store submission, see the [App Store review checklist](AppStoreReview.md).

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
4. **Testing against a local Narratron server with a Debug build**:
   - Start Narratron on your Mac: `uv run main.py --testing_use_local --host 0.0.0.0`
   - In the iOS app sign-in screen, expand **Server** and enter `http://<your-mac-lan-ip>:8000`, then tap **Quick Sign In as localtest**.
5. **Binding the iPhone Action Button**:
   - On iPhone 15 Pro / 16+, open **Settings → Action Button → Shortcut → Narratron → Toggle Narratron Microphone**.

### Testing the cast in Device Hub

Run the Debug build on an iOS simulator and open a theater. Use `xcrun simctl list devices booted` to find its UUID. In Xcode 27 Device Hub, these commands activate the simulator’s TV output and set it to 1280 × 720.

```bash
cast_simulator_id="SIMULATOR-UUID"
xcrun simctl io "$cast_simulator_id" screenConfig --display=external-0 power off
xcrun simctl io "$cast_simulator_id" screenConfig --display=external-0 power on
xcrun simctl io "$cast_simulator_id" screenConfig --display=external-0 geometry 1280x720
```

Once **TV Stage** appears on the simulated iPhone, capture the TV frame.

```bash
xcrun simctl io "$cast_simulator_id" screenshot --display=external-0 /tmp/narratron-tv-stage.png
```

Check that the frame shows the scene, narration, and character dialogue and that the theater controls stay on the simulated iPhone. Simulator playback uses the Mac’s audio output. Use a physical iPhone and receiver to verify AirPlay or HDMI audio routing.

## App Store credit purchases

The iOS lobby offers StoreKit consumables that add to the signed-in Narratron
account balance. The pack sizes are Starter (100), Pro (400), and Ultra (1,000).
The app reads product IDs and pack sizes from the server and prices from
StoreKit, so a server configuration change can enable the products.

### Configure the Apple account

1. Select the business team for both iOS targets in Xcode. If the existing app
   is eligible for transfer, follow Apple's
   [app transfer instructions](https://developer.apple.com/help/app-store-connect/transfer-an-app/overview-of-app-transfer)
   and use its existing bundle ID. For a new app record, set the project-level
   `NARRATRON_BUNDLE_IDENTIFIER` to the main app's ID. The widget uses the same
   ID with `.widgets` appended.
2. Complete the Paid Apps Agreement, banking, and tax setup. In App Store
   Connect, create three
   [consumables](https://developer.apple.com/help/app-store-connect/manage-in-app-purchases/create-consumable-or-non-consumable-in-app-purchases)
   for the app, and set their prices, availability, localized details, and
   review screenshots. Keep the product-to-pack mapping stable for fulfillment
   and refunds.
3. The upload script accepts the business team's ID and an optional new bundle
   ID, for example `APPLE_TEAM_ID=TEAM_ID APPLE_BUNDLE_ID=app.example.narratron ios/upload-app-store.sh`.

### Configure the server

Apply the database schema migration first with
`uv run python scripts/migrate_cloud_sql_schema.py` using the existing Cloud SQL
owner configuration. Local databases apply the schema on startup. Then set these
variables on the application server and redeploy.

| Variable | Value |
| --- | --- |
| `APP_STORE_IAP_ENVIRONMENT` | `Production` for sales, `Sandbox` for a test deployment with a separate database, or empty to disable StoreKit purchases. |
| `APP_STORE_IAP_BUNDLE_ID` | The main iOS app's bundle identifier. |
| `APP_STORE_IAP_APP_ID` | The numeric Apple ID from the App Store Connect app record. Required in production. |
| `APP_STORE_IAP_STARTER_PRODUCT_ID` | The consumable ID for 100 credits. |
| `APP_STORE_IAP_PRO_PRODUCT_ID` | The consumable ID for 400 credits. |
| `APP_STORE_IAP_ULTRA_PRODUCT_ID` | The consumable ID for 1,000 credits. |
| `APP_STORE_IAP_SANDBOX_USER_IDS` | Optional comma-separated numeric Narratron IDs for controlled TestFlight and App Review accounts on the production server. Obtain the ID from `/api/auth/me` while signed in as the tester. |
| `APP_STORE_IAP_ROOT_CERTIFICATES` | Optional comma-separated paths to DER trust roots. The default is the bundled [Apple Root CA – G3](https://www.apple.com/certificateauthority/). |

Set [App Store Server Notifications V2](https://developer.apple.com/documentation/storekit/enabling-app-store-server-notifications)
to `https://<production-host>/api/payments/app-store/notifications` for production
and `https://<sandbox-host>/api/payments/app-store/sandbox-notifications` for sandbox.
If TestFlight or App Review uses the production host, point the sandbox URL at
that host and add only disposable tester/reviewer accounts to the allowlist.
Accounts with a recorded sandbox purchase cannot send credit gifts, including
through links they created earlier.

The server verifies the App Store signature with Apple's public root and online
certificate checks. Refunds deduct the refunded portion from the purchasing
account, including when the credits have already been spent or gifted. The
balance can become negative. Apple refund reversals restore the corresponding
credits.

### Verify and submit

Install the exact build intended for review from TestFlight. Sign in with an
Apple Sandbox Account for sandbox controls, then sign in to Narratron with
the allowlisted demo account. Record the balance, then buy Starter
from **Lobby → Buy Credits**. Confirm the balance increases by 100 credits
and a repeat delivery of the same Apple transaction leaves it unchanged.

In the same app session, use **Request Sandbox Refund** in the credit picker
and submit Apple's refund sheet. Confirm the server processes the sandbox
refund and the balance returns to its starting value.

Also test cancellation, pending approval, reconnect after delivery fails, and
sign-in on another device. Keep Xcode's local StoreKit configuration off when
testing against the server so Apple signs the transactions. Submit the three
credit packs with the verified build, and give App Review the allowlisted
Narratron demo login and the **Lobby → Buy Credits** walkthrough.
