# Narratron 1.0 App Store submission

The first submission covers the native Narratron app for iPhone and iPad and its bundled widget extension. Use the production Narratron service for review and verify the reviewer walkthrough on the exact build selected in App Store Connect.

## Build and upload

| Setting | Value |
| --- | --- |
| Xcode project and scheme | `ios/Narratron.xcodeproj`, **Narratron** |
| App bundle ID | `app.narratron.mobile` |
| Widget bundle ID | `app.narratron.mobile.widgets` |
| Marketing version and initial build | `1.0` (build `1`) |
| Minimum OS | iOS and iPadOS 17 |
| Suggested App Store Connect SKU | `app.narratron.mobile` |

1. Sign in under **Xcode → Settings → Apple Accounts** with the enrolled Apple Account. Confirm that the team selected under **Signing & Capabilities** for **Narratron** and **NarratronWidgetExtension** owns both bundle IDs. [Apple's signing setup](https://developer.apple.com/documentation/xcode/preparing-your-app-for-distribution)
2. In App Store Connect, the Account Holder accepts the current agreement in **Business**. In **Apps → + → New App**, create the iOS record using the main app bundle ID. The widget ships with the app. [Create the app record](https://developer.apple.com/help/app-store-connect/create-an-app-record/add-a-new-app)
3. Run `./ios/upload-app-store.sh` from the repository root. The script verifies the archived app's Release configuration before using Xcode's automatic distribution signing to upload to App Store Connect. Release builds connect to `https://narratron.app`. Server selection and local quick sign-in are available in Debug builds. Xcode manages the build number, and the archive and logs are saved under `output/ios/`. To override the distribution team, run `APPLE_TEAM_ID=YOUR_TEAM_ID ./ios/upload-app-store.sh`. After Apple processes the build, install it from internal TestFlight, then select the verified build on the version page. [Xcode distribution](https://developer.apple.com/documentation/xcode/distributing-your-app-for-beta-testing-and-releases)
4. Complete export compliance, availability, pricing, content rights and release settings. Answer the encryption questions based on the actual binary and enabled services. Set DSA trader status when prompted and supply verification details if applicable. [Export compliance](https://developer.apple.com/help/app-store-connect/manage-app-information/overview-of-export-compliance/) · [DSA trader status](https://developer.apple.com/help/app-store-connect/manage-compliance-information/manage-european-union-digital-services-act-trader-requirements)

## Product page draft

| Field | Suggested value |
| --- | --- |
| Name | Narratron |
| Subtitle | Live Storytelling Remote |
| Primary language | English (U.S.) |
| Primary category | Entertainment |
| Keywords | `tabletop,roleplay,gamemaster,narrator,voice,stage,storytelling,adventure,remote` |
| Marketing URL | https://narratron.app |
| Privacy Policy URL | https://narratron.app/privacy |
| Support URL | https://narratron.app/support |
| Copyright | © 2026 Narratron LLC |

### Description

Run a Narratron theater from your iPhone or iPad. Control scenes and music, talk to the AI narrator, and follow your group's story as it unfolds.

- Browse ready-to-play adventures or open a theater from your Narratron account.
- Use push-to-talk or type directions to guide the narrator and generate scenes.
- Follow the live stage, story log, and party activity.
- Put the stage on a TV or projector with AirPlay or a compatible display connection while keeping the controls on your device.

A Narratron account and an internet connection to your theater are required. Some AI features use generation credits.

### Screenshots

Capture the final app with sample content you have the rights to publish. Supply at least one large iPhone and one 13-inch iPad screenshot. Example portrait sizes are 1320 × 2868 for iPhone and 2064 × 2752 for iPad. Capture the theater lobby or adventure catalog, the Remote tab with a scene loaded, and the Watch tab. An App Store preview video is optional. A reviewer-only recording can show background voice or AirPlay on supported hardware. [Screenshot specifications](https://developer.apple.com/help/app-store-connect/reference/app-information/screenshot-specifications/) · [App Review attachments](https://developer.apple.com/help/app-review/before-submitting-for-review/complete-review/)

## App Review Information

Create a dedicated Narratron user using a project-controlled mailbox and a unique password. Register it on `narratron.app`, where new users start with zero credits. Fund it through the existing credit gift flow or an authorized production credit grant. Seed a theater named **App Review Demo** with a scene and keep enough credits available for multiple live-voice and scene-generation attempts. Use an ordinary owner account with no personal content. If review requires testing the participant role, provide a second account and the theater's join key in the review notes.

Test credentials on a fresh install without depending on an existing session. Save them in a password manager and enter them in the **App Review Information** sign-in fields, along with the review contact's name, phone number, and email. Maintain the account and production backend through review. Use a separate disposable account for deletion testing. [Apple's demo account requirements](https://developer.apple.com/help/app-review/before-submitting-for-review/complete-review/)

### Review notes draft

Narratron is a native remote and stage viewer for tabletop hosts and interactive storytellers. The app connects to `https://narratron.app`. The provided Narratron demo account owns a sample theater and has generation credits for testing.

1. Choose **Sign In** and enter the demo credentials. When the theater lobby opens, review the third-party AI data sharing disclosure and choose **Allow AI Data Sharing** to test AI features. Under **My Theaters**, select **App Review Demo**.
2. Open **Remote**. In the **Agent** row, tap **Off — Tap to Start** if the agent is stopped. Use **Type** to enter a direction such as “Describe the lantern-lit library in one sentence.”
3. To try live voice, use **Microphone**, allow microphone access, and speak a short direction. **Keep Voice Open When Minimized** enables background voice for an active session. Mute the mic or stop the agent to end the test.
4. Open **Watch** to view the scene and story. The remote and stage can be reviewed on one device. The TV control opens optional external display settings.
5. To verify revocation, stop the agent and return to the lobby. Open **Account Options → AI Data Sharing** and tap **Revoke AI Data Sharing**. Reopen **App Review Demo** and tap **Off — Tap to Start** to see the disclosure again.

Before sending the notes, add the devices and OS versions tested, enabled third-party services, and how digital credit purchases work in each launch storefront. Add access details for any other feature or role selected for the release.

## Review requirements to close before submission

- **Policy, Support, Privacy Manifests, and AI Consent.** The public privacy policy (`/privacy`), Terms of Service (`/terms`), and dedicated Support page (`/support`, monitored at `narratron.app@gmail.com`) are implemented alongside in-app links in Auth and Theater Lobby. Both the app and `NarratronWidgetExtension` bundle `PrivacyInfo.xcprivacy` (`NSPrivacyTracking = false`, `UserDefaults` `CA92.1`), `Info.plist` sets `ITSAppUsesNonExemptEncryption = false` with non-dev `NSLocalNetworkUsageDescription`, and Release builds hide `#if DEBUG` localhost shortcuts. Explicit third-party AI data sharing consent (`AIDataConsentSheet` + `AIDataSharingConsentStore`) gates live voice, agent start, typed commands, AI suggestions, AI orator actions, and AppIntents. Users can review and revoke consent from the lobby. **Remaining:** deploy the updated web pages to production, verify the AI consent prompt & revocation flow on device, and complete the App Privacy questionnaire in App Store Connect. [App Privacy details](https://developer.apple.com/app-store/app-privacy-details/) · [Guidelines 5.1.1 and 5.1.2](https://developer.apple.com/app-store/review/guidelines/#privacy)
- **Account deletion.** Self-service account deletion is wired in the iOS Lobby menu and Legal & Account section, backed by `AccountLifecycleService` (S16 resolved): it invalidates web cookies and Bearer tokens, stops active live sessions, deletes local/GCS theater files, editor drafts, and personal stamp blobs, and records durable `theater_ownership_records` tombstones so deleted theater IDs cannot be reclaimed. **Remaining:** verify the full flow on a disposable production account before submission. [Apple's account deletion requirements](https://developer.apple.com/help/app-review/guideline-reference/5-1-1-account-deletion/)
- **Moderation, User Blocking, and Guideline 4.7.** Server-side objectionable content filtering (`ContentFilter`) screens chat, `/suggest`, WebSocket canvas text annotations, and profile bios. Signed-in iOS and mobile web users can report theaters (**Party → Safety & Feedback → Report Content**), block/unblock abusive users from **Party**, **Chat**, or **Blocked Users** (immediately hiding their messages and preventing them from joining blocker-owned theaters). **Watch → Game** is gated off for iOS 1.0 (`NarratronFeatureFlags.hostedGamePanelsEnabled = false`), keeping interactive game panels web-only so iOS 1.0 avoids Guideline 4.7 hosted-software scope. **Remaining:** verify reporting/blocking against production and complete the age-rating questionnaire in App Store Connect. [Guidelines 1.2 and 4.7](https://developer.apple.com/app-store/review/guidelines/) · [Age ratings](https://developer.apple.com/help/app-store-connect/manage-app-information/set-an-app-age-rating/)
- **Credits and storefronts.** The iOS Lobby offers StoreKit credit packs where the app's products are available. Using the allowlisted demo account, open **Lobby → Buy Credits**, choose a pack, and confirm that the shared account balance increases. Follow the [server and App Store Connect setup](README.md#app-store-credit-purchases), complete the Digital Goods and Services questionnaire if shown, and submit the first consumables with the app release. [Purchase guidelines](https://developer.apple.com/app-store/review/guidelines/#business) · [Digital Goods and Services questionnaire](https://developer.apple.com/help/app-store-connect/manage-app-information/complete-the-digital-goods-and-services-questionnaire) · [Submit In-App Purchases](https://developer.apple.com/help/app-store-connect/manage-submissions-to-app-review/submit-an-in-app-purchase)
- **Device QA.** Run the reviewer walkthrough against production on a physical iPhone and iPad. Cover microphone permission denial and recovery, AI consent & revocation, background and lock-screen voice, the widget, and a second-screen setup. Verify the selected build and final metadata in App Store Connect before using **Add for Review** and **Submit for Review**. [App Review submission](https://developer.apple.com/help/app-store-connect/manage-submissions-to-app-review/submit-an-app/)
