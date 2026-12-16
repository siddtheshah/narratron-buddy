# Terms of Service

*Last Updated: November 2026*

Welcome to **Narratron**, operated by **Narratron LLC** ("Narratron," "we," "us," or "our"). These Terms of Service ("Terms") govern your access to and use of the Narratron web platform (`https://narratron.app`), our native iOS and iPadOS application (`app.narratron.mobile`) and bundled widgets, our interactive live storytelling canvas, theater hosting and authoring tools, AI orchestration and media generation services, and related websites, APIs, and documentation (collectively, the "Service").

By creating an account, downloading our mobile app, or accessing or using the Service, you agree to be bound by these Terms and acknowledge our [Privacy Policy](/privacy). If you do not agree to these Terms, do not access or use the Service.

---

## 1. Description of the Service

Narratron is a collaborative live storytelling and interactive tabletop platform powered by real-time canvas rendering and third-party generative AI services. Depending on how you access the Service (desktop browser, mobile web remote, or the native iOS/iPadOS app), features include:

- **Interactive Storytelling Canvas & Virtual Tabletop**: Real-time scenes, layered animations, visual effects, dynamic transitions, interactive canvas elements, 2D virtual tabletop tools (such as battlemaps, stamps, tokens, and the Orator Action Wheel; see the [Virtual Tabletop Guide](/docs/virtual-tabletop)), and shared viewer collaboration features (spectator chat, audience suggestions, and live doodling).
- **Live AI Voice & Narration Orchestration**: Real-time conversational AI narration via live microphone streaming or text directions, story planning and Adventure Mode, character-voiced turns, synthesized narration, and on-demand scene, character, reference, and personal stamp image generation.
- **Atmospheric Audio & Music**: Support for uploaded audio tracks and playlists alongside AI-assisted music generation, catalog matching, and audio adaptation.
- **Custom Adventures, Avatars & Games**: Ready-to-play premade adventures, a Theater Editor for authoring and customizing theaters and lore, 3D animated companion [Avatar Packages](/docs/avatar-packages), turn-based transactional [Game Packages](/docs/game-packages) (interactive game panels are available on the Narratron web app and are not shipped in the native iOS/iPadOS 1.0 app), and personal profile stamps.
- **Streaming, Remote Control & Companion Integrations**: Clean browser-source stage views (`/obs`) for OBS Studio and virtual tabletops such as Foundry VTT, standalone pop-out panels (`/popout`), mobile remote control (`/remote`), [Beyond20](/docs/beyond20) dice-roll integration, and external display / AirPlay stage support in the iOS/iPadOS app.
- **User Help**: Free indexed documentation help (`basic` mode) and optional credit-metered personalized AI help (`personalized` mode) that displays its quoted credit cost before submission and may propose theater setting changes that require explicit confirmation by the theater owner holding the baton.

Features may vary across web, mobile web, and iOS/iPadOS clients, and we may add, modify, or discontinue features over time.

---

## 2. Eligibility, Accounts & Profiles

- **Minimum Age**: You must be at least **13 years of age** (or the higher minimum age of digital consent in your jurisdiction, if applicable) to create an account or use the Service. Account registration requires your affirmative attestation that you are at least 13 years old. If you are under the age of majority in your jurisdiction, you represent that your parent or legal guardian has reviewed and agreed to these Terms on your behalf.
- **Account Registration & Security**: You agree to provide accurate, complete registration information and to keep your credentials secure. Usernames are unique (case-insensitively), and you are responsible for all activity occurring under your account. Notify us promptly at [narratron.app@gmail.com](mailto:narratron.app@gmail.com) if you suspect unauthorized access to your account.
- **Public Profiles & Friends**: Registered accounts have a public profile page (`/users/{username}`) that displays your username, bio, profile accent color, and uploaded or generated personal stamps (up to 10 personal stamps per account). Usage statistics are hidden from other users unless you explicitly opt in to display them. Accounts may also form friend connections, including automatically when a credit gift link is claimed.
- **Self-Service Account Deletion**: You may delete your account at any time through the account settings on the web or in the iOS/iPadOS app. Deleting your account immediately invalidates your current session, automatically stops active live sessions for your theaters, deletes your local and durable theater files, editor drafts, and personal stamp files, records durable deletion tombstones so deleted theater IDs are permanently quarantined against reuse (including if a transient storage error occurs during file cleanup), and permanently removes your user account record and cascading database records (such as active sessions, friendships, user block lists, payment transaction history, usage history, personal stamp records, and theater deployment records). Certain records—specifically moderation reports, preserved theater evidence snapshots, and submitted product feedback—deliberately survive account or theater deletion for trust, safety, legal, and abuse-prevention purposes. See our [Privacy Policy](/privacy) for full details on data retention and deletion.

---

## 3. Virtual Credits, Purchases, Metering & Gifting

### Credit Packages & Payment Processing

- **No Free Starter Credits**: New Narratron accounts start with **0.0 credits**. You can explore documentation, use free indexed help, view demos, join shared theaters as a spectator, and store theaters within the free storage allowance without credits, but live AI generation, narration, personalized AI help, and excess theater storage require credits.
- **One-Time Purchases**. Stripe processes web purchases in U.S. dollars (USD). In the iOS and iPadOS app, where available, Apple processes consumable credit packs at the price shown by the App Store. Both fund the same Narratron account balance. Purchased credits have no expiration. The USD web prices are listed below.
- **Starter Pack**: 100 credits for $5.00 USD
- **Pro Pack**: 400 credits for $18.00 USD
- **Ultra Pack**: 1,000 credits for $40.00 USD
- **Pricing Changes**: Narratron LLC may update credit package offerings, prices, or credit consumption rates at any time. Current per-action and storage rates are published through the Service's pricing interface and apply prospectively to future usage. You are responsible for any applicable taxes, bank fees, or currency conversion charges imposed by your payment provider.

### Credit Metering, Storage & Baton Billing

- **Generation & Feature Metering**: Credits are deducted based on metered usage across AI-powered features, including live voice minutes, live agent tool calls, image/reference/stamp generation, music generation, story planning and Adventure Mode actions, character-voiced turns, interactive canvas actions, layered animations, theater editor assistant calls, and opt-in personalized AI help.
- **Theater Storage Allowance & Metering**: Each account receives **50 MB** of free theater storage, subject to a maximum total storage limit of **500 MB** per account and **10 MB** per uploaded file. Theater storage exceeding the 50 MB free allowance is metered and deducted periodically (calculated hourly against the published daily per-GB credit rate) from the theater owner's credit balance.
- **Baton Handoff Billing**: When a theater owner hands the active orator **baton** to an authorized contributor, all metered AI generation and narration usage incurred while that contributor holds the baton is billed to the **theater owner's** credit balance.
- **Negative Balances**: Because certain live usage and periodic storage charges settle after work is incurred, your balance may occasionally drop below zero. If your balance reaches zero or becomes negative, credit-metered features will be unavailable until you add sufficient credits to restore a positive balance.

### Non-Transferability & Built-In Credit Gifting

- **No Cash Value & Limited Transferability**: Credits are virtual units usable solely within the Service. They have **no real-world cash or monetary value**, cannot be redeemed or exchanged for money, and are **non-transferable and non-assignable except through Narratron's built-in Credit Gift feature**.
- **Credit Gift Links**: An authenticated user may create a single-use credit gift link valid for **7 days**. Credits are not deducted or reserved when the link is generated; instead, when another authenticated user claims the link before it expires, the gifted credits are deducted from the sender's balance and credited to the recipient's balance atomically (and the sender and recipient become friends on Narratron). You cannot claim your own gift link, and a claim will fail if the link has expired, has already been claimed, or the sender no longer holds sufficient credits.
- **No Unauthorized Resale**: You may not sell, auction, broker, or trade Narratron accounts, credits, or credit gift links for money or other external value.

### Refunds, Chargebacks & Forfeiture

- **Refunds**. Apple handles App Store refund requests. For web purchases, sales are final except where applicable law requires a refund or Narratron LLC verifies a billing error. When Apple issues a refund, Narratron deducts the refunded portion of the pack from the purchasing account, even if the credits have already been used or gifted. This may leave a negative balance. Apple refund reversals restore those credits.
- **Chargebacks & Payment Disputes**: If you believe an unauthorized or erroneous charge occurred, contact [narratron.app@gmail.com](mailto:narratron.app@gmail.com) first so we can investigate. Initiating fraudulent, abusive, or unwarranted chargebacks or payment reversals may result in immediate revocation of credited balances and suspension or permanent banning of your account.
- **Forfeiture on Deletion or Termination**: Any unused credits remaining in your account are **forfeited without refund or cash payout** if you voluntarily delete your account or if your account is suspended or terminated for violating these Terms, except as required by applicable law.

---

## 4. Third-Party AI Providers & External Services

Narratron relies on third-party AI model providers, cloud infrastructure, payment processors, and external platforms to operate. **Narratron LLC does not have custom or enterprise agreements with its third-party AI providers.** Prompts, live voice audio, theater context, uploaded reference images, viewer suggestions, and personalized help queries sent through AI features are transmitted under each provider's standard public terms and policies.

By using features powered by these third parties, you agree not to use the Service in any manner that violates their applicable terms or usage policies:

- **OpenAI** (live realtime voice agent, image/reference generation, and structured decision calls): [OpenAI Terms of Use](https://openai.com/policies/terms-of-use), [OpenAI Business Terms](https://openai.com/policies/business-terms), and [OpenAI Usage Policies](https://openai.com/policies/usage-policies).
- **Google and Google Cloud** (Gemini API and Vertex AI text, story planning, image, speech, and help models; Lyria music generation; Google Cloud Text-to-Speech Chirp 3: HD; cloud hosting and storage; and transactional email delivery): [Google Terms of Service](https://policies.google.com/terms), [Gemini API Additional Terms of Service](https://ai.google.dev/gemini-api/terms), [Google Generative AI Prohibited Use Policy](https://policies.google.com/terms/generative-ai/use-policy), and [Google Cloud Terms of Service](https://cloud.google.com/terms).
- **fal.ai** (FLUX image generation, layered animation processing, MiniMax video generation, Stable Audio music adaptation, and Seed Speech synthesis): [fal.ai Terms of Service](https://fal.ai/legal/terms-of-service).
- **Stripe** (USD credit package checkout and payment processing): [Stripe Legal Hub](https://stripe.com/legal) and [Stripe Consumer Terms of Service](https://stripe.com/legal/consumer).
- **TikTok** (optional OAuth draft video clip export): [TikTok Terms of Service](https://www.tiktok.com/legal/terms-of-service).
- **Apple** (iOS/iPadOS App Store distribution): [Apple Media Services Terms and Conditions](https://www.apple.com/legal/internet-services/itunes/).
- **Third-Party Companion Tools**: Integrations and compatibility with external tools such as **OBS Studio**, **Foundry VTT**, and the **Beyond20** browser extension are provided for convenience. Narratron LLC is not affiliated with, endorsed by, or responsible for those third-party products, which are governed solely by their own licenses and terms.

**AI Output & Availability Disclaimers**: Third-party AI models are probabilistic and outside Narratron LLC's direct control. AI-generated outputs may contain hallucinations, factual errors, unintended bias, visual or audio artifacts, or content-filter refusals. Narratron LLC does not guarantee the accuracy, uniqueness, safety, or continuous availability of any third-party AI provider or model, and providers may experience outages, rate limits, or model changes without notice.

---

## 5. User Content & Intellectual Property

### Your Content & License to Narratron LLC

You retain ownership of all original text, prompts, character lore, uploaded images, audio tracks, custom adventure modules, custom avatar packages, custom game packages, personal stamps, doodles, and annotations ("User Content") that you upload, create, or submit to the Service.

By submitting or hosting User Content on the Service, you grant **Narratron LLC** a worldwide, non-exclusive, royalty-free, sublicensable (solely to our cloud, AI, and technical service providers as needed to run the Service) license to host, store, reproduce, process, transcode, transmit, display, and perform your User Content solely as necessary to operate, maintain, secure, moderate (including creating immutable evidence snapshots when a theater is reported), and deliver the Service to you and your authorized theater participants.

### Custom Packages & Uploaded Assets

When you upload or attach custom adventures, game packages, 3D avatar packages, audio files, reference artwork, or personal stamps, you represent and warrant that:

- You own or have obtained all necessary copyrights, licenses, permissions, and consents to upload, display, perform, and transmit those materials through Narratron and to any third-party AI providers used to process them.
- Your packages and files do not contain malware, unauthorized tracking scripts, exploits, or content that violates these Terms or applicable law.

### AI-Generated Outputs

As between you and Narratron LLC, subject to your compliance with these Terms and the terms of the underlying third-party AI providers, Narratron LLC does not claim ownership of AI-generated text, speech, music, images, or animations generated during your use of the Service. You acknowledge that AI-generated outputs may not be unique, may resemble outputs generated for other users, and may have limited or no copyright protection under applicable law. You are solely responsible for evaluating whether your use, publication, or monetization of AI-generated outputs complies with applicable law, third-party rights, and the underlying provider's terms.

### Host Responsibility for Shared Theaters

If you create or host a theater, you are responsible for managing access and conduct within it, including:

- Safeguarding and distributing theater **join keys** only to participants you authorize.
- Configuring **Collaboration Mode** (spectator chat, viewer suggestions, live doodling, and contributor game actions) appropriately for your audience.
- Authorizing contributors and managing **baton handoffs** (and reclaiming the baton or ending a session if a contributor misuses the theater or incurs unwanted credit usage).
- Ensuring that live streams, recordings, or public broadcasts of your theater comply with applicable laws and platform rules.

### Narratron Platform Rights & Product Feedback

All rights, title, and interest in and to the Service—including its software, user interface, trademarks, branding, documentation, and Narratron-authored premade adventures, avatars, and games (except to the extent any component is separately licensed under an open-source license)—belong to Narratron LLC and its licensors. If you submit bug reports or improvement suggestions through our feedback form or community channels, you grant Narratron LLC a perpetual, irrevocable, worldwide, royalty-free license to use, modify, and incorporate that feedback into the Service without restriction or compensation.

---

## 6. Live Audio, Recording & External Exports

### Live Microphone Streaming & Background Voice

When you enable your microphone in a live Narratron session (push-to-talk or open microphone on web or iOS/iPadOS), your microphone audio is **streamed over the internet** to Narratron servers and forwarded to the active third-party live AI voice provider (such as OpenAI Realtime or Gemini Live) so the AI narrator can respond and orchestrate the canvas in real time. On the native iOS/iPadOS app, enabling **Keep Voice Open When Minimized** keeps live microphone streaming active while the app is minimized or the screen is locked during an armed voice session until you mute the microphone, disable the setting, or stop the agent.

You are solely responsible for informing and obtaining any consent required by applicable wiretapping, recording, or privacy laws from anyone in your physical room or voice call before streaming their voice to the Service.

### Local Canvas Recording & Privacy Guarantees

When you use Narratron's canvas clip export tool on a **desktop web browser**, video and audio capture occurs locally within your browser. Narratron servers do not record or retain your desktop local clip media unless you explicitly initiate an external transfer—such as exporting a clip to TikTok, which may upload a WebM clip to our server solely for ephemeral FFmpeg conversion to MP4 before immediately deleting the temporary files.

### Mobile Server-Side Ephemeral Clip Recording

When an authenticated active orator records a clip (up to 30 seconds) from the **mobile web remote or native iOS/iPadOS app**, Narratron's server temporarily opens a headless browser session of your theater's clean OBS stage (`/obs`), captures up to 30 seconds of stage video and audio, transcodes the capture to MP4 in a temporary directory, streams the MP4 back to your device, and immediately deletes the temporary server files. Narratron does not permanently archive these recorded clips. On iOS/iPadOS, clips are saved to your device's Photos library only when you explicitly tap Save.

### TikTok Draft Export

If you choose to connect your TikTok account via OAuth (`video.upload` scope) to send a clip (up to 10 MB) as a TikTok draft, Narratron holds your short-lived OAuth access token in server memory solely to initialize or relay the draft upload (and, where needed for browser WebM clips, ephemerally transcode the clip to MP4 before uploading and deleting the temporary files). Once transferred to TikTok's inbox, your draft is subject to TikTok's Terms of Service, Privacy Policy, and Community Guidelines.

---

## 7. Acceptable Use Policy, Moderation & Enforcement

### Prohibited Conduct

You agree not to use the Service to:

- Create, upload, stream, generate, or share content that is illegal, exploits or harms minors (including CSAM or CSAE), depicts non-consensual intimate imagery, promotes self-harm or violent extremism, or constitutes harassment, hate speech, defamation, doxxing, or credible threats of violence.
- Infringe or misappropriate any copyright, trademark, patent, trade secret, right of publicity, or other proprietary or privacy right of any third party.
- Upload or distribute malware, viruses, or harmful code, or attempt to scrape, reverse-engineer, overload, or disrupt the Service or its infrastructure.
- Circumvent or tamper with authentication, theater join keys, rate limits, safety filters, storage limits, or credit metering systems.
- Impersonate another person or entity, forge participant identities, or misrepresent your affiliation with Narratron LLC.
- Violate any applicable law or any third-party AI provider's Usage Policies or Prohibited Use Policies (including restrictions against using API outputs to train competing foundational models where prohibited by the provider).

### Reporting & Preserved Theater Snapshots

Authenticated users who have access to a theater may report abusive or objectionable activity (including harmful content, harassment, sexual content, illegal content, or other violations) using the in-app reporting tools described in [Feedback and Reporting](/docs/feedback-and-reporting). When a theater is reported, Narratron automatically captures and stores an **immutable, content-addressed archive snapshot** of the theater's files and state together with the report details (including the theater ID and name, theater owner ID, active orator ID, reporter ID, reason, and description) for moderation review. Moderation reports and snapshots are retained even if the theater or an associated user account is subsequently deleted.

### Suspension, Banning & Termination

Narratron LLC reserves the right, but does not undertake a general obligation to monitor all sessions in real time, to investigate suspected violations, review reported theater snapshots, remove or disable access to theaters or content, and suspend, restrict, or permanently ban accounts (revoking all active sessions) at any time, with or without prior notice, if we reasonably determine that you violated these Terms, abused payment or credit systems, or created a safety, security, or legal risk.

---

## 8. Copyright & DMCA Takedown Policy

Narratron LLC respects the intellectual property rights of others and complies with the Digital Millennium Copyright Act (17 U.S.C. § 512) ("DMCA").

### Submitting a Takedown Notice

If you believe that material hosted on the Service infringes your copyright, please send a written DMCA notice to our Designated Copyright Agent containing all of the following:

1. A physical or electronic signature of the copyright owner or a person authorized to act on their behalf.
2. Identification of the copyrighted work claimed to have been infringed (or a representative list if multiple works are covered).
3. Identification of the allegedly infringing material and information reasonably sufficient to locate it on the Service (such as the theater ID, URL, profile username, or stamp ID).
4. Your name, mailing address, telephone number, and email address.
5. A statement that you have a good-faith belief that use of the material in the manner complained of is not authorized by the copyright owner, its agent, or the law.
6. A statement that the information in the notification is accurate, and under penalty of perjury, that you are the copyright owner or authorized to act on the copyright owner's behalf.

Send DMCA notices to our Designated Copyright Agent:

- **Agent**: DMCA Copyright Agent, Narratron LLC
- **Email**: [narratron.app@gmail.com](mailto:narratron.app@gmail.com) (Subject line: "DMCA Takedown Notice")

### Counter-Notification & Repeat Infringers

If your content was removed or disabled due to a DMCA notice and you believe the removal was a mistake or misidentification, you may submit a written counter-notification to our Designated Copyright Agent containing the elements required by 17 U.S.C. § 512(g)(3) (your signature, identification of the removed material and its prior location, a statement under penalty of perjury of good-faith belief of mistake or misidentification, your contact information, and consent to the jurisdiction of the federal district court for your judicial district—or, if outside the United States, any judicial district in which Narratron LLC may be found—and acceptance of service of process from the original complainant). Upon receipt of a valid counter-notice, we may restore the material in 10 to 14 business days unless the complainant notifies us that they have filed a court action seeking to restrain the allegedly infringing activity.

In accordance with the DMCA and other applicable law, Narratron LLC maintains a policy of terminating, in appropriate circumstances, the accounts of users who are repeat infringers.

---

## 9. Apple App Store / iOS Additional Terms

If you download, install, or use the native **Narratron** mobile application (`app.narratron.mobile`) from the Apple App Store on an iPhone or iPad, the following additional terms apply and prevail over any conflicting provision of these Terms with respect to the Apple-distributed app:

1. **Acknowledgement**: You and Narratron LLC acknowledge that these Terms are concluded between you and **Narratron LLC** only, and not with Apple Inc. ("Apple"). Narratron LLC, not Apple, is solely responsible for the Narratron iOS/iPadOS application and its content. These Terms do not establish usage rules that conflict with or are less restrictive than the [Apple Media Services Terms and Conditions](https://www.apple.com/legal/internet-services/itunes/).
2. **Scope of License**: Narratron LLC grants you a limited, revocable, non-exclusive, **non-transferable** license to download and use the Narratron app on any Apple-branded products that you own or control, solely as permitted by the Usage Rules set forth in the Apple Media Services Terms and Conditions (except that the app may be accessed and used by other accounts associated with you via Family Sharing or volume purchasing, where applicable).
3. **Maintenance and Support**: Narratron LLC is solely responsible for providing any maintenance and support services for the Narratron app as specified in these Terms or as required under applicable law. You and Narratron LLC acknowledge that Apple has **no obligation whatsoever** to furnish any maintenance or support services with respect to the app.
4. **Warranty**: Narratron LLC is solely responsible for any product warranties, whether express or implied by law, to the extent not effectively disclaimed. In the event of any failure of the Narratron app to conform to any applicable warranty, you may notify Apple, and Apple will refund the purchase price for the app (if any; the Narratron app is currently distributed at no purchase cost) to you. To the maximum extent permitted by applicable law, Apple will have **no other warranty obligation whatsoever** with respect to the app, and any other claims, losses, liabilities, damages, costs, or expenses attributable to any failure to conform to any warranty are Narratron LLC's sole responsibility.
5. **Product Claims**: You and Narratron LLC acknowledge that Narratron LLC, not Apple, is responsible for addressing any claims by you or any third party relating to the Narratron app or your possession and/or use of it, including: (i) product liability claims; (ii) any claim that the app fails to conform to any applicable legal or regulatory requirement; and (iii) claims arising under consumer protection, privacy, or similar legislation.
6. **Intellectual Property Claims**: In the event of any third-party claim that the Narratron app or your possession and use of it infringes that third party's intellectual property rights, Narratron LLC, not Apple, will be solely responsible for the investigation, defense, settlement, and discharge of any such intellectual property infringement claim.
7. **Legal Compliance (Export Control & Sanctions)**: You represent and warrant that (i) you are not located in a country that is subject to a U.S. Government embargo, or that has been designated by the U.S. Government as a "terrorist supporting" country; and (ii) you are not listed on any U.S. Government list of prohibited or restricted parties.
8. **Developer Name and Contact**: Any end-user questions, complaints, or claims regarding the Narratron app should be directed to **Narratron LLC** at [narratron.app@gmail.com](mailto:narratron.app@gmail.com) or through our [Support Page](/support).
9. **Third-Party Terms of Agreement**: You must comply with applicable third-party terms of agreement when using the Narratron app (including your wireless data service agreement, AirPlay/external display terms, and the third-party provider terms listed in Section 4).
10. **Third-Party Beneficiary**: You and Narratron LLC acknowledge and agree that **Apple, and Apple's subsidiaries, are third-party beneficiaries** of these Terms as they relate to the Narratron iOS/iPadOS app, and that upon your acceptance of these Terms, Apple will have the right (and will be deemed to have accepted the right) to enforce these Terms against you as a third-party beneficiary thereof.

---

## 10. Disclaimers of Warranties

TO THE MAXIMUM EXTENT PERMITTED BY APPLICABLE LAW, THE SERVICE (INCLUDING ALL SOFTWARE, HOSTED THEATERS, PREMADE ADVENTURES, AVATARS, GAMES, AND AI-GENERATED OUTPUTS) IS PROVIDED ON AN **"AS IS"** AND **"AS AVAILABLE"** BASIS, WITHOUT WARRANTIES OF ANY KIND, WHETHER EXPRESS, IMPLIED, STATUTORY, OR OTHERWISE, INCLUDING IMPLIED WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE, TITLE, QUIET ENJOYMENT, AND NON-INFRINGEMENT.

NARRATRON LLC DOES NOT WARRANT THAT THE SERVICE WILL BE UNINTERRUPTED, TIMELY, SECURE, ERROR-FREE, OR FREE OF HARMFUL COMPONENTS, THAT STORED THEATER DATA WILL NEVER BE LOST (YOU ARE ENCOURAGED TO KEEP BACKUPS OF IMPORTANT LORE AND ASSETS), OR THAT AI-GENERATED OUTPUTS WILL BE ACCURATE, APPROPRIATE, OR RELIABLE. SOME JURISDICTIONS DO NOT ALLOW THE EXCLUSION OF CERTAIN IMPLIED WARRANTIES, SO PARTS OF THIS SECTION MAY NOT APPLY TO YOU.

---

## 11. Limitation of Liability

TO THE MAXIMUM EXTENT PERMITTED BY APPLICABLE LAW, IN NO EVENT WILL **NARRATRON LLC** OR ITS MEMBERS, MANAGERS, OFFICERS, EMPLOYEES, CONTRACTORS, AFFILIATES, OR LICENSORS BE LIABLE FOR ANY INDIRECT, INCIDENTAL, SPECIAL, CONSEQUENTIAL, EXEMPLARY, OR PUNITIVE DAMAGES, OR ANY LOSS OF PROFITS, REVENUE, DATA, USE, GOODWILL, OR OTHER INTANGIBLE LOSSES, ARISING OUT OF OR RELATING TO YOUR ACCESS TO, USE OF, OR INABILITY TO USE THE SERVICE OR ANY THIRD-PARTY AI PROVIDER OR INTEGRATION, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGES.

TO THE MAXIMUM EXTENT PERMITTED BY APPLICABLE LAW, NARRATRON LLC'S TOTAL AGGREGATE LIABILITY FOR ALL CLAIMS ARISING OUT OF OR RELATING TO THESE TERMS OR THE SERVICE, WHETHER IN CONTRACT, TORT (INCLUDING NEGLIGENCE), STRICT LIABILITY, OR OTHERWISE, WILL NOT EXCEED THE GREATER OF: (A) **FIFTY U.S. DOLLARS ($50.00 USD)** OR (B) THE TOTAL AMOUNTS YOU ACTUALLY PAID TO NARRATRON LLC FOR CREDITS OR THE SERVICE DURING THE **TWELVE (12) MONTHS** IMMEDIATELY PRECEDING THE EVENT GIVING RISE TO THE CLAIM.

SOME JURISDICTIONS DO NOT ALLOW THE EXCLUSION OR LIMITATION OF INCIDENTAL OR CONSEQUENTIAL DAMAGES OR CERTAIN LIABILITIES; IN SUCH JURISDICTIONS, NARRATRON LLC'S LIABILITY IS LIMITED TO THE GREATEST EXTENT PERMITTED BY APPLICABLE LAW.

---

## 12. Indemnification

To the maximum extent permitted by applicable law, you agree to defend, indemnify, and hold harmless **Narratron LLC** and its members, managers, officers, employees, agents, and affiliates from and against any third-party claims, actions, demands, losses, damages, liabilities, costs, and reasonable attorneys' fees arising out of or relating to:

- Your User Content, uploaded assets, or custom adventure, avatar, or game packages;
- Your use of the Service or your management of shared theaters (including join keys, collaboration settings, baton handoffs, or live streams/recordings);
- Your violation of these Terms, any third-party provider terms referenced in Section 4, or any applicable law (including recording or audio-consent laws); or
- Your infringement or violation of any intellectual property, privacy, publicity, or other rights of any third party.

---

## 13. Governing Law & Dispute Resolution

- **Informal Resolution First**: Before filing any formal legal claim against Narratron LLC, you agree to contact us at [narratron.app@gmail.com](mailto:narratron.app@gmail.com) with a brief written description of the dispute and your contact information, and to give us at least **30 days** to attempt to resolve the issue informally in good faith.
- **Governing Law**: These Terms and any dispute arising out of or relating to them or the Service are governed by the laws of the State of **New Jersey**, United States, without regard to its conflict-of-laws principles, except to the extent mandatory consumer protection laws in your jurisdiction require otherwise.
- **Venue**: Subject to applicable mandatory consumer protection laws that entitle you to bring claims in your local courts, any judicial action or proceeding arising out of or relating to these Terms or the Service must be brought exclusively in the state or federal courts located in **New Jersey**, and you and Narratron LLC consent to the personal jurisdiction and venue of those courts.

---

## 14. Modifications, Severability & Entire Agreement

- **Changes to These Terms**: We may update these Terms from time to time to reflect changes in the Service, our third-party providers, pricing, or legal requirements. When we make changes, we will update the "Last Updated" date at the top of this page. For **material changes**, we will provide reasonable advance notice—such as by displaying a prominent notice within the Service or sending an email to the address associated with your account—before the updated Terms take effect. Your continued use of the Service after the effective date of revised Terms constitutes your acceptance of them. If you do not agree to the updated Terms, you must stop using the Service and delete your account.
- **Severability & Waiver**: If any provision of these Terms is held invalid, illegal, or unenforceable, that provision will be enforced to the maximum extent permissible and the remaining provisions will remain in full force and effect. Our failure to enforce any right or provision of these Terms does not constitute a waiver of that right or provision.
- **Assignment**: You may not assign or transfer these Terms or your account without our prior written consent. Narratron LLC may assign or transfer these Terms in connection with a merger, acquisition, corporate reorganization, or sale of all or substantially all of its assets.
- **Survival**: Sections 2 (deletion/retention terms), 3 (refunds, chargebacks, and forfeiture), 4, 5, 7 (moderation retention), 8, 9 (Apple third-party beneficiary and warranty/claim terms), 10, 11, 12, 13, and 14 will survive any termination of your account or these Terms.
- **Entire Agreement**: These Terms, together with our [Privacy Policy](/privacy) and any additional guidelines or feature-specific notices incorporated by reference, constitute the entire agreement between you and Narratron LLC regarding the Service and supersede any prior or contemporaneous agreements or understandings on the same subject matter.

---

## 15. Contact Us

If you have questions, support requests, or legal inquiries regarding these Terms or the Service, please contact us:

- **Operator**: Narratron LLC
- **Support, General & Legal/DMCA Inquiries**: [narratron.app@gmail.com](mailto:narratron.app@gmail.com)
- **Resources**: [Support](/support) · [About Narratron](/docs/about) · [Feedback and Reporting](/docs/feedback-and-reporting) · [Privacy Policy](/privacy)
