# Privacy Policy

*Last Updated: November 2026*

This Privacy Policy explains how **Narratron LLC** ("Narratron," "we," "us," or "our") collects, uses, shares, stores, and protects personal information when you use our web application (`narratron.app`), theater hosting and authoring tools, documentation, and native iOS and iPadOS application (**Narratron**, including its bundled widget extension) (collectively, the "Service").

By creating an account or using the Service, you acknowledge the data practices described in this Privacy Policy. Please also review our [Terms of Service](/terms).

---

## 1. Information We Collect

### A. Account, Profile & Social Information

- **Account Registration**: When you register for an account, we collect your chosen username, email address, a salted cryptographic hash of your password (we never store plaintext passwords), account creation timestamp, last-active timestamp, and your age eligibility attestation (`age_attested_at` and attestation version confirming you are at least 13 years old).
- **Profile & Preferences**: Optional bio text, profile accent color, profile statistics visibility setting (`stats_visible`), microphone sensitivity preference (`mic_sensitivity`), and up to 10 personal stamp images you upload or generate.
- **Friends & Credit Gifts**: Friend requests and accepted friendships, theater contributor lists, and peer-to-peer credit gift referral links (including sender, recipient, credit amount, expiration, and claim status).
- **Moderation Status**: If an account is suspended or banned for policy violations, we record the ban timestamp and reason.

### B. User Content, Theater Assets & Collaborative Inputs

- **Uploaded & Imported Assets**: Custom reference images, theater configurations (`theater.yaml`), lore documents, character notes, custom audio playlists, personal and theater stamps, and files or text you explicitly import from publicly shared Google Drive or Google Docs links in the theater editor.
- **Prompts & Live Canvas Activity**: Text prompts, scene directions, live chat messages, audience suggestions and votes, tabletop and embedded game actions, real-time doodle coordinates and annotations, baton handoff requests, and AI-generated outputs (narrative text, illustrations, animations, character speech, and music) saved in your theater workspace.
- **User Help Questions**: Questions you submit to our in-app User Help assistant. Free basic help searches our local documentation index only. Opt-in paid personalized help sends your question to a Google Gemini model and, when you ask about settings for a theater you own, evaluates your theater's `theater.yaml` configuration to propose switches for your review.
- **Product Feedback**: Bug reports and feature suggestions you submit, including category (`bug` or `suggestion`), free-text details, your account ID, and an optional theater ID.

### C. Live Voice, Microphone Access & Clip Recording

- **Microphone Access (Live AI Narration)**: When you hold the active orator baton and enable your microphone on the web or in the iOS/iPadOS app, your device streams live microphone audio over WebSockets to Narratron servers, which decode and forward the audio stream in real time to the configured live AI voice provider (currently OpenAI Realtime API, or Google Gemini Live API where configured). Narratron does **not** record or persistently store raw live microphone audio on our servers; we record only aggregate usage metrics (such as voice minutes) and operational diagnostics.
- **iOS Background & Armed Voice Sessions**: In the iOS/iPadOS app, if you enable **Keep Voice Open When Minimized** during an active voice session, the app uses iOS background audio to continue streaming microphone audio to the live AI narrator while minimized or locked until you mute your microphone or stop the agent.
- **Local Canvas Clips (Desktop Browser)**: When you record a 30-second clip from a desktop browser, screen/tab video capture and optional microphone commentary mixing occur **locally in your browser**. Narratron servers do not receive desktop clips unless you explicitly choose to send a clip to TikTok as a draft. If your desktop browser records in WebM format and you send it to TikTok, our server receives the clip solely to convert it to MP4 in an ephemeral temporary directory, upload it to TikTok, and immediately delete the temporary files.
- **Mobile & iOS Server-Side Ephemeral Clip Recording**: When you record a 30-second clip from the mobile remote or iOS app, Narratron temporarily loads your theater's clean OBS stage in a server-side headless browser, captures up to 30 seconds of stage video and stage audio (not your mobile microphone), encodes an MP4 in an ephemeral temporary directory, streams the MP4 directly to your device, and immediately deletes the temporary server files. On iOS, tapping **Save** uses write-only Photos permission to save the clip to your Photos library; Narratron cannot read your existing photos.

### D. Billing, Credit Usage & Payment Information

- **Usage & Credit Metering**: Your credit balance, lifetime credits used, temporary generation slot leases, theater storage size and billing watermarks, and itemized usage events (voice minutes, images, music, story plans, character-voiced turns, interactive canvas uses, layered animations, live agent tool calls, credit cost, and timestamps).
- **Payment Transactions**: When you purchase credit packs, we store transaction metadata including USD amount, credits added, payment method, transaction status, timestamp, and Stripe session ID. Payments are processed by **Stripe** (primarily via hosted Stripe Checkout on web and iOS, or Stripe PaymentIntent where direct card submission is used). Narratron does **not** store full credit card numbers, expiration dates, or security codes in our database.

### E. Theater View Analytics, Technical Logs & Moderation Reports

- **Theater View Analytics**: When you open a theater canvas, OBS stage, or theater metadata endpoint, we log the theater ID, your user ID (if signed in), timestamp, and IP address to power theater view counts and activity metrics.
- **Technical & Security Diagnostics**: Standard server request metadata—including IP address, user-agent, referring URL, and timestamps—used for authentication, rate limiting (such as User Help limits), abuse prevention, and error diagnostics.
- **Moderation Reports & Evidence Snapshots**: When a signed-in user reports a theater, we store the report reason, free-text description, reporter user ID, theater owner user ID, active orator user ID, theater ID and name, and an immutable, content-addressed ZIP snapshot of the theater's files at the time of the report.

### F. Device Permissions (iOS & iPadOS)

- **Microphone**: Requested explicitly to stream live voice directions to the AI narrator (including optional background voice when armed).
- **Photos (Add-Only)**: Requested explicitly only when you tap **Save** to export a recorded 30-second clip to your Photos library.
- **Local Network**: Used only to connect to AirPlay external displays and optional user-configured local development servers.

---

## 2. How We Use Your Information

We use the information we collect to:

- Host, render, and synchronize live collaborative storytelling theaters, chat, suggestions, stamps, doodles, and external displays in real time.
- Relay your live voice streams, prompts, narrative context, uploaded reference images, viewer suggestions, and opt-in personalized help queries to third-party AI providers to generate story dialogue, character voices, imagery, animations, music, and help answers.
- Authenticate your account, maintain sessions, deliver transactional password-reset emails, manage friend-based theater access, and meter credits and theater storage.
- Process credit purchases via Stripe and maintain transaction histories.
- Compute theater view counts and service statistics, enforce rate limits, investigate moderation reports, prevent fraud or abuse, and troubleshoot technical issues.

---

## 3. Third-Party Services & AI Providers

To deliver interactive AI storytelling, cloud hosting, payments, and optional video draft handoffs, Narratron LLC shares specific categories of data with the third-party providers listed below.

**Important Notice on AI Provider Terms**: Narratron LLC connects to its AI providers under each provider's standard, publicly available developer/API terms and privacy policies. We do **not** currently maintain custom enterprise data-processing or zero-data-retention agreements with these AI providers. We do not include your account email address, password, or billing details in AI model requests; however, any personal information you speak or type into prompts, lore, chat, suggestions, uploaded reference images, or personalized help queries is sent to the applicable provider(s) and governed by their published policies.

### OpenAI

- **Used For**: Live conversational voice narration (OpenAI Realtime API), reference and stamp image generation (OpenAI Image APIs), and low-latency structured decision routing.
- **Data Shared**: Live microphone audio streams, text prompts, system/persona instructions, lore context, viewer suggestions, and uploaded or generated reference images.
- **Policies**: [OpenAI Privacy Policy](https://openai.com/policies/privacy-policy) · [OpenAI Business Terms](https://openai.com/policies/business-terms) · [OpenAI Policies Hub](https://openai.com/policies)

### Google (Gemini API, Vertex AI, Lyria, Google Cloud, Gmail SMTP & Google Fonts)

- **Used For**: Story planning, interactive canvas text, animation planning, hybrid scene image generation, music generation (Lyria), text-to-speech (Gemini Flash TTS and Google Cloud Chirp 3 HD), scene suggestions, text beautification, opt-in personalized User Help, cloud hosting and database/file storage (Google Cloud SQL and Google Cloud Storage), transactional password-reset email delivery (`smtp.gmail.com`), and web font delivery (Google Fonts).
- **Data Shared**: Prompts, narrative history, lore and adventure context, uploaded reference images, speech scripts, personalized help queries, hosted account/theater files and database records, email address and username (for password resets), and standard browser request metadata (for Google Fonts and any public Google Drive/Docs links you import).
- **Policies**: [Google Privacy Policy](https://policies.google.com/privacy) · [Gemini API Additional Terms of Service](https://ai.google.dev/gemini-api/terms) · [Google Cloud Privacy Notice](https://cloud.google.com/terms/cloud-privacy-notice)

### fal.ai (Features & Labels, Inc.)

- **Used For**: Scene image generation and editing (FLUX.3 Klein), layered animation decomposition (Qwen Layered), video animation generation (MiniMax), music adaptation (Stable Audio), and optional speech synthesis (Seed Speech).
- **Data Shared**: Image, video, audio, or speech prompts, uploaded or generated reference images, and source audio tracks when adapting music.
- **Policies**: [fal.ai Privacy Policy](https://fal.ai/legal/privacy-policy) · [fal.ai Terms of Service](https://fal.ai/legal/terms-of-service)

### Stripe

- **Used For**: Processing credit pack purchases (Stripe Checkout and PaymentIntent APIs) and asynchronous payment confirmation webhooks.
- **Data Shared**: Your internal Narratron user ID, selected credit package and purchase metadata, and the payment and billing details you submit during checkout.
- **Policies**: [Stripe Privacy Policy](https://stripe.com/privacy)

### Apple App Store

Apple processes iOS and iPadOS in-app purchases and refunds. Narratron supplies Apple with an opaque account token for purchase delivery and receives signed transaction information, including the product, purchase, and refund details. Narratron uses those details to update the credit balance and reconcile billing. [Apple Privacy Policy](https://www.apple.com/legal/privacy/)

### TikTok (Optional Draft Export)

- **Used For**: Delivering a recorded 30-second clip to your TikTok Creator Inbox as an unpublished draft if you explicitly choose to connect TikTok.
- **Data Shared**: We request only the `video.upload` OAuth scope. Your TikTok OAuth access token and most recent draft `publish_id` are held **in server memory only** (never written to our database, and cleared when expired or when the server restarts). Depending on your device and video format, the clip is uploaded directly from your browser to TikTok's one-time upload URL, or relayed ephemerally through our server (and transcoded from WebM to MP4 if needed) before temporary files are immediately deleted. Narratron never publishes content directly to your public TikTok feed.
- **Policies**: [TikTok Privacy Policy](https://www.tiktok.com/legal/privacy-policy)

### Frontend Asset Libraries & External Links

- **Static UI Libraries & Demo Media**: Certain web pages load static UI libraries from jsDelivr (`cdn.jsdelivr.net`) and demo preview thumbnails from YouTube (`i.ytimg.com`), which receive standard HTTP request information (such as IP address and browser user-agent).
- **No Ad Trackers**: Narratron does **not** embed third-party advertising networks, cross-site ad trackers, or third-party behavioral analytics SDKs.

---

## 4. Cookies, Browser Storage & Native App Storage

### Strictly Necessary Web Cookies

- **`auth_token`**: An `HttpOnly`, `SameSite=Lax` cookie (`Secure` over HTTPS, up to 7-day duration) used to keep you signed in to your Narratron web session.
- **`canvas_access`**: An `HttpOnly`, `SameSite=Lax` cookie (`Secure` over HTTPS, up to 12-hour duration) used to store verified theater join-key grants outside the URL after you enter a theater by join key or friend admission.
- We do **not** set advertising, cross-site tracking, or third-party analytics cookies.

### Browser `localStorage`

We use your browser's `localStorage` to remember local client preferences and convenience settings, including music/audio mute and playback state, selected microphone device and push-to-talk preference, guest chat display name, action-wheel key bindings, minimal performance mode, canvas bookmarks and text visibility, stamp recency, editor PNG upload preferences, onboarding dismissals, and local server run identifiers.

### Native iOS & iPadOS App Storage

- **Apple Keychain**: Stores your Bearer authentication token securely on-device (`kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`) so you remain signed in between app launches.
- **UserDefaults**: Stores app-scoped preferences and workflow state (such as your configured server origin, per-account third-party AI data sharing consent status, and pending credit checkout verification state) solely for app functionality (`NSPrivacyAccessedAPICategoryUserDefaults`, reason `CA92.1`).

---

## 5. Data Retention & Account Deletion

### Standard Retention

- **Active Account & Theater Data**: We retain your account profile, friendships, credit balance, transaction history, usage records, stamps, and theaters while your account is active or until you delete individual items. Deleting an individual theater from your theater controls stops its active live session and removes its local and durable theater files.
- **Session & Recovery Tokens**: Authentication sessions expire after 7 days unless you log out earlier. Password-reset tokens expire after 30 minutes.
- **Ephemeral Media & OAuth State**: Live microphone audio is streamed in real time and not stored. Server-side mobile clip recordings and WebM-to-MP4 transcodes are deleted immediately after delivery or TikTok upload. TikTok OAuth tokens are held only in server memory until expiry or server restart.

### Self-Service Account Deletion

You may delete your account at any time from your account settings on the web or in the iOS app. When you use self-service deletion, Narratron immediately invalidates your current session (both web cookies and Bearer tokens), stops active live sessions for your theaters, evicts cached theater state, deletes your local and durable theater files, editor drafts, and personal stamp image blobs, and permanently deletes your user row and cascading database records—including authentication sessions, friendships, user block lists, theater deployment rows, payment transaction rows, usage event logs, password-reset tokens, credit referrals you sent, stamp database metadata, and generation slot leases.

### Data Retained After Self-Service Deletion

To be transparent about how the Service operates:

- **Moderation Reports, Evidence Snapshots & Feedback**: Theater abuse reports, their immutable archived theater snapshots, and submitted product feedback deliberately survive account and theater deletion—retaining numeric user IDs and archived evidence—for safety enforcement, abuse investigation, and legal compliance.
- **De-Identified Theater View Logs**: Historical `theater_views` rows remain with your `user_id` cleared, while preserving theater ID, view timestamp, and IP address for aggregate analytics and security history.
- **Deletion Tombstones & Transient Storage Errors**: Before removing files, Narratron records durable deletion tombstones (`theater_ownership_records`) storing the theater ID, prior numeric owner ID, deletion timestamp, and deletion reason so deleted theater IDs are permanently quarantined and cannot be reclaimed by another account—including if a transient storage error occurs while purging durable files. If you want confirmation or manual follow-up on any storage artifact, contact [narratron.app@gmail.com](mailto:narratron.app@gmail.com).
- **App Store Transaction Records**. Narratron deletes the App Store account token and removes the link between the Narratron account and its App Store transaction records. Narratron retains transaction identifiers and purchase details for duplicate-delivery prevention and billing reconciliation.
- **Third-Party Providers**. Apple and Stripe retain payment information according to their own retention policies. TikTok and AI providers (OpenAI, Google, fal.ai) retain information according to their own policies.

---

## 6. Security Practices

We implement technical and organizational safeguards appropriate to the Service:

- **Encryption in Transit**: Web, API, WebSocket, and iOS traffic in production is transmitted over TLS/HTTPS. Password-reset emails are sent over SMTP with STARTTLS.
- **Credential & Session Protection**: Passwords are never stored in plaintext; they are stored using per-user random salts and cryptographic SHA-256 hashing. Web authentication cookies use `HttpOnly`, `SameSite=Lax`, and `Secure` (over HTTPS), and iOS Bearer tokens are stored in Apple Keychain (`ThisDeviceOnly`).
- **Access Controls**: Theater editing, live orator control, and private canvas access are gated by account authentication, friendship admission, or theater join keys.

No online platform or storage system can guarantee absolute security. We encourage you to use a strong, unique password for your Narratron account and notify us promptly at [narratron.app@gmail.com](mailto:narratron.app@gmail.com) if you suspect unauthorized access.

---

## 7. Children's Privacy

Narratron is not directed to children under **13 years of age** (or the higher minimum age of digital consent in your jurisdiction, such as 13 to 16 in the European Economic Area or United Kingdom where applicable). Account registration requires you to confirm that you are at least 13 years old, and we record that attestation.

We do not knowingly collect personal information from anyone under 13 (or under the applicable digital consent age without verifiable parental consent). If you believe a child under the applicable age has created an account or provided personal information, please contact [narratron.app@gmail.com](mailto:narratron.app@gmail.com) so we can investigate and delete the account and associated data.

---

## 8. Your Privacy Rights & Choices

Depending on where you live, you may have specific rights regarding your personal information.

### Controls Available to All Users

- **Profile & Content Controls**: Edit your bio, profile color, and stats visibility in your profile settings; upload or delete personal stamps; manage friendships; and delete individual theaters.
- **AI Data Sharing Consent (iOS / iPadOS)**: In the native iOS/iPadOS app, review third-party AI provider disclosures and grant or revoke AI data sharing consent per account at any time from **AI Data Sharing** in the Theater Lobby or active theater settings. Revoking consent immediately stops active live voice and AI agent sessions and blocks subsequent AI requests until you opt back in.
- **User Blocking & Reporting**: Block or unblock other accounts at any time from the **Party** tab, **Chat** message actions, or **Blocked Users** in your account settings to immediately hide their messages and prevent them from joining theaters you own, and report abusive theater activity in-app.
- **Account Deletion**: Delete your account through your web or iOS account settings to automatically stop active live sessions, remove your theaters, drafts, and personal stamp files, and delete your account records, or email [narratron.app@gmail.com](mailto:narratron.app@gmail.com) for assistance.
- **Device & Browser Permissions**: Revoke microphone, Photos, or Local Network permissions at any time through your browser or iOS system settings, and clear cookies or `localStorage` through your browser settings.

### California Residents (CCPA / CPRA)

- **No Sale or Cross-Context Sharing**: Narratron LLC does **not** sell your personal information and does **not** "share" personal information for cross-context behavioral advertising as defined under the California Consumer Privacy Act and California Privacy Rights Act (CCPA/CPRA).
- **California Rights**: Subject to legal exceptions, California residents have the right to know and access the categories and specific pieces of personal information we collect, request correction of inaccurate personal information, request deletion of personal information, and be free from discrimination for exercising privacy rights.

### EEA, UK & Swiss Residents (GDPR / UK GDPR)

- **Data Controller**: Narratron LLC is the data controller for personal information processed through the Service.
- **Legal Bases**: We process personal data on the following legal bases: (1) **performance of a contract** (operating your account, hosting theaters, running AI storytelling features you request, and fulfilling credit purchases); (2) **legitimate interests** (platform security, rate limiting, abuse and fraud prevention, theater view analytics, and service reliability); (3) **legal obligations** (financial/tax recordkeeping and safety or lawful requests); and (4) **consent** (optional microphone streaming, optional background audio, optional TikTok draft connection, and optional Photos saving), which you may withdraw at any time.
- **Your Rights**: You have the right to request access to, rectification of, or erasure of your personal data; restriction of or objection to processing based on legitimate interests; data portability; and the right to lodge a complaint with your local data protection supervisory authority.

### International Data Transfers

Narratron LLC operates in the United States, and our cloud infrastructure and third-party providers (Google, OpenAI, fal.ai, Stripe, and TikTok) process data in the United States and other countries. By using the Service, you understand that your personal information may be transferred to and processed in jurisdictions with data protection laws that may differ from those where you reside.

### Exercising Your Rights

To submit a privacy request (access, correction, portability, or deletion), email [narratron.app@gmail.com](mailto:narratron.app@gmail.com) with your username and request details. We will verify your identity before fulfilling your request and respond within the timeframe required by applicable law.

---

## 9. Updates to This Privacy Policy

We may update this Privacy Policy from time to time to reflect changes in our features, third-party providers, or legal obligations. When we make changes, we will update the "Last Updated" date at the top of this page and provide additional notice where required by law.

---

## 10. Contact Us

If you have questions, privacy requests, or concerns about this Privacy Policy, please contact us:

- **Company**: Narratron LLC
- **Privacy Email**: [narratron.app@gmail.com](mailto:narratron.app@gmail.com)
- **Documentation & Support**: Visit our [Support Page](/support), [About Page](/docs/about), or [Feedback and Reporting Guide](/docs/feedback-and-reporting).
