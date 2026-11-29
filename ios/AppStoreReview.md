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

1. Sign in to Xcode with the enrolled Apple Account. In **Signing & Capabilities**, turn on automatic signing and select the enrolled team for **Narratron** and **NarratronWidgetExtension**. Confirm that team owns both bundle IDs before the first upload. [Apple's signing setup](https://developer.apple.com/documentation/xcode/preparing-your-app-for-distribution)
2. In App Store Connect, the Account Holder accepts the current agreement in **Business**. In **Apps → + → New App**, create the iOS record using the main app bundle ID. The widget ships with the app. [Create the app record](https://developer.apple.com/help/app-store-connect/create-an-app-record/add-a-new-app)
3. With a generic iOS device selected, choose **Product → Archive**. In Organizer select **Distribute App → TestFlight & App Store**. After processing, install the build from internal TestFlight, then select the verified build on the 1.0 version page. [Xcode distribution](https://developer.apple.com/documentation/xcode/distributing-your-app-for-beta-testing-and-releases)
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
| Privacy Policy URL | https://narratron.app/privacy after the policy is finalized and deployed |
| Support URL | Publish a support page with a monitored contact address |
| Copyright | Confirm the year and legal rights holder |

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

1. Choose **Sign In** and enter the demo credentials. Under **My Theaters**, select **App Review Demo**.
2. Open **Remote**. In the **Agent** row, tap **Off — Tap to Start** if the agent is stopped. Use **Type** to enter a direction such as “Describe the lantern-lit library in one sentence.”
3. To try live voice, use **Microphone**, allow microphone access, and speak a short direction. **Keep Voice Open When Minimized** enables background voice for an active session. Mute the mic or stop the agent to end the test.
4. Open **Watch** to view the scene and story. The remote and stage can be reviewed on one device. The TV control opens optional external display settings.

Before sending the notes, add the devices and OS versions tested, enabled third-party services, and how digital credit purchases work in each launch storefront. Add access details for any other feature or role selected for the release.

## Review requirements to close before submission

- **Policy and App Privacy.** Finalize the public privacy policy and in-app policy link, and publish the support contact. Verify what Narratron and its providers retain for live voice, prompts, chat, images, account data, payments, and diagnostics. Complete the App Privacy questionnaire against those verified practices. Disclose third-party AI sharing in context and obtain explicit permission before sending personal data. The microphone permission covers access to the mic. [App Privacy details](https://developer.apple.com/app-store/app-privacy-details/) · [Guidelines 5.1.1 and 5.1.2](https://developer.apple.com/app-store/review/guidelines/#privacy)
- **Account deletion.** On a disposable account, verify that the iOS account menu deletes the account and signs the user out. Resolve the [backend cleanup gap](../AUDIT.md#s16--p2-account-deletion-and-theater-redeployment-have-remaining-lifecycle-and-ownership-gaps) for live sessions, theater files, and drafts before making deletion claims in the policy. [Apple's account deletion requirements](https://developer.apple.com/help/app-review/guideline-reference/5-1-1-account-deletion/)
- **Moderation and age rating.** Verify filtering, a user-accessible way to report content and block abusive users, and a published support contact for the shared content and AI features in the release. The web app has theater reporting. The native app needs a reviewer-verifiable path for its enabled sharing features. Complete the age-rating questionnaire against those features and the hosted catalog. **Watch → Game** can open hosted games inside the app. If that feature ships, review guideline 4.7, including the software index, universal links, and age restrictions. [Guidelines 1.2 and 4.7](https://developer.apple.com/app-store/review/guidelines/) · [Age ratings](https://developer.apple.com/help/app-store-connect/manage-app-information/set-an-app-age-rating/)
- **Credits and storefronts.** The current iOS build opens browser-based Stripe Checkout from the U.S. storefront and has no StoreKit credit products. Verify the U.S. handoff and how customers in each other launch storefront can access paid features under Apple's digital-purchase rules. Complete the Digital Goods and Services questionnaire if App Store Connect shows it. If the launch adds consumable StoreKit credits, create their product records and review screenshots and submit the first products with the app version. [Purchase guidelines](https://developer.apple.com/app-store/review/guidelines/#business) · [Digital Goods and Services questionnaire](https://developer.apple.com/help/app-store-connect/manage-app-information/complete-the-digital-goods-and-services-questionnaire) · [Submit In-App Purchases](https://developer.apple.com/help/app-store-connect/manage-submissions-to-app-review/submit-an-in-app-purchase)
- **Device QA.** Run the reviewer walkthrough against production on a physical iPhone and iPad. Cover microphone permission denial and recovery, background and lock-screen voice, the widget, and a second-screen setup. Verify the selected build and final metadata in App Store Connect before using **Add for Review** and **Submit for Review**. [App Review submission](https://developer.apple.com/help/app-store-connect/manage-submissions-to-app-review/submit-an-app/)
