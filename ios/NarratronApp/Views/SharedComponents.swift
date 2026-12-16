import AVKit
import NarratronKit
import Photos
import SwiftUI
import UIKit
import WebKit

extension NarratronSessionStore {
    var creditBalanceText: String {
        currentUser?.credits?.formatted(.number.precision(.fractionLength(0...2))) ?? "—"
    }
}

/// Native AirPlay route picker button (`AVRoutePickerView`).
struct AirPlayRoutePicker: UIViewRepresentable {
    var tintColor: UIColor = UIColor(NarratronTheme.textPrimary)
    var activeTintColor: UIColor = UIColor(NarratronTheme.musicAccent)

    func makeUIView(context: Context) -> AVRoutePickerView {
        let picker = AVRoutePickerView()
        picker.tintColor = tintColor
        picker.activeTintColor = activeTintColor
        picker.prioritizesVideoDevices = true
        return picker
    }

    func updateUIView(_ uiView: AVRoutePickerView, context: Context) {
        uiView.tintColor = tintColor
        uiView.activeTintColor = activeTintColor
    }
}

/// Hosts the `AVSampleBufferDisplayLayer` backing Picture-in-Picture cleanly inside SwiftUI.
struct PiPHostLayerView: UIViewRepresentable {
    let displayLayer: AVSampleBufferDisplayLayer

    func makeUIView(context: Context) -> LayerContainerView {
        let view = LayerContainerView()
        view.backgroundColor = .clear
        view.attach(displayLayer)
        return view
    }

    func updateUIView(_ uiView: LayerContainerView, context: Context) {
        uiView.attach(displayLayer)
    }

    final class LayerContainerView: UIView {
        private weak var hostedLayer: AVSampleBufferDisplayLayer?

        func attach(_ layer: AVSampleBufferDisplayLayer) {
            if hostedLayer !== layer {
                hostedLayer?.removeFromSuperlayer()
                self.layer.addSublayer(layer)
                hostedLayer = layer
            }
            setNeedsLayout()
        }

        override func layoutSubviews() {
            super.layoutSubviews()
            hostedLayer?.frame = bounds
        }
    }
}

/// Loads Narratron images with authentication when the URL belongs to the server.
struct AuthenticatedImageView: View {
    let url: URL?
    let apiClient: NarratronAPIClient
    var contentMode: ContentMode = .fit

    @State private var loadedImage: UIImage?
    @State private var loadedURL: URL?
    @State private var isLoading: Bool = false

    var body: some View {
        Group {
            if let loadedImage {
                Image(uiImage: loadedImage)
                    .resizable()
                    .aspectRatio(contentMode: contentMode)
            } else if isLoading {
                ProgressView()
                    .tint(NarratronTheme.goldAccent)
            } else {
                Image(systemName: "photo")
                    .font(.title2)
                    .foregroundStyle(NarratronTheme.textMuted)
            }
        }
        .task(id: url) {
            await loadIfNeeded()
        }
    }

    private func loadIfNeeded() async {
        guard let url else {
            loadedImage = nil
            loadedURL = nil
            return
        }
        guard url != loadedURL else { return }
        isLoading = true
        defer { isLoading = false }
        do {
            let data = try await apiClient.fetchData(from: url)
            if !Task.isCancelled, let image = UIImage(data: data) {
                loadedImage = image
                loadedURL = url
            }
        } catch {
            // Leave the previous image or placeholder visible.
        }
    }
}

/// Authenticated `WKWebView` bridge for hosting Narratron's declarative game renderer,
/// 3D Three.js avatar packages, and optional full OBS stage mode with session cookies/Bearer token.
struct AuthenticatedWebView: UIViewRepresentable {
    let url: URL
    let bearerToken: String?
    let serverOrigin: URL
    var isInteractive: Bool = true
    var avatar: RemoteAvatarStatus? = nil

    final class Coordinator: NSObject, WKNavigationDelegate {
        var requestedURL: URL?
        var requestedToken: String?
        var loadTask: Task<Void, Never>?
        var navigation: WKNavigation?
        var pageLoaded = false
        var avatar: RemoteAvatarStatus?

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            guard let navigation, navigation === self.navigation else { return }
            pageLoaded = true
            syncAvatar(in: webView)
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            guard avatar != nil, webView.url == requestedURL else { return }
            pageLoaded = false
            navigation = webView.reload()
        }

        func syncAvatar(in webView: WKWebView) {
            guard pageLoaded, webView.url == requestedURL, let avatar else { return }
            webView.callAsyncJavaScript(
                "window.setNarratronAvatarAction?.(action, sequence)",
                arguments: ["action": avatar.action ?? "", "sequence": avatar.sequence],
                in: nil,
                in: .page,
                completionHandler: nil
            )
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        let webView = WKWebView(frame: .zero, configuration: config)
        if avatar != nil {
            webView.navigationDelegate = context.coordinator
            webView.scrollView.isScrollEnabled = false
        }
        webView.isOpaque = false
        webView.backgroundColor = .clear
        webView.scrollView.backgroundColor = .clear
        webView.isUserInteractionEnabled = isInteractive
        return webView
    }

    func updateUIView(_ webView: WKWebView, context: Context) {
        webView.isUserInteractionEnabled = isInteractive
        let coordinator = context.coordinator
        let avatarChanged = coordinator.avatar != avatar
        coordinator.avatar = avatar
        guard coordinator.requestedURL != url || coordinator.requestedToken != bearerToken else {
            if avatarChanged { coordinator.syncAvatar(in: webView) }
            return
        }
        coordinator.requestedURL = url
        coordinator.requestedToken = bearerToken
        coordinator.navigation = nil
        coordinator.pageLoaded = false
        coordinator.loadTask?.cancel()
        webView.stopLoading()
        let environment = ServerEnvironment(baseURL: serverOrigin)
        guard environment.matchesOrigin(of: url) else { return }
        var request = URLRequest(url: url)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        let secure = url.scheme == "https" ? "; Secure" : ""
        var cookies = HTTPCookieStorage.shared.cookies(for: url)?.filter { $0.name == "canvas_access" } ?? []
        if let bearerToken, !bearerToken.isEmpty {
            request.setValue("Bearer \(bearerToken)", forHTTPHeaderField: "Authorization")
            cookies += HTTPCookie.cookies(withResponseHeaderFields: [
                "Set-Cookie": "auth_token=\(bearerToken); Path=/; HttpOnly; SameSite=Lax\(secure)",
            ], for: serverOrigin)
        }
        coordinator.loadTask = Task { @MainActor [weak webView] in
            guard let webView else { return }
            let cookieStore = webView.configuration.websiteDataStore.httpCookieStore
            for cookie in await cookieStore.allCookies() where cookie.name == "auth_token" {
                guard !Task.isCancelled else { return }
                await cookieStore.deleteCookie(cookie)
            }
            for cookie in cookies {
                guard !Task.isCancelled else { return }
                await cookieStore.setCookie(cookie)
            }
            if !Task.isCancelled { coordinator.navigation = webView.load(request) }
        }
    }

    static func dismantleUIView(_ webView: WKWebView, coordinator: Coordinator) {
        coordinator.loadTask?.cancel()
        webView.navigationDelegate = nil
        webView.stopLoading()
    }
}

/// Full-screen native clip preview with Save to Photos and Share Sheet.
struct ClipPreviewSheet: View {
    let clipURL: URL
    let onDismiss: () -> Void
    @State private var player: AVPlayer?
    @State private var saveStatus: String?

    var body: some View {
        NavigationStack {
            ZStack {
                Color.black.ignoresSafeArea()
                if let player {
                    VideoPlayer(player: player)
                        .ignoresSafeArea(edges: .bottom)
                }
            }
            .navigationTitle("Recorded Clip")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") {
                        player?.pause()
                        onDismiss()
                    }
                }
                ToolbarItemGroup(placement: .primaryAction) {
                    Button {
                        saveToPhotos()
                    } label: {
                        Label("Save", systemImage: "square.and.arrow.down")
                    }
                    ShareLink(item: clipURL) {
                        Label("Share", systemImage: "square.and.arrow.up")
                    }
                }
            }
            .safeAreaInset(edge: .bottom) {
                if let saveStatus {
                    Text(saveStatus)
                        .font(.footnote.weight(.medium))
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                        .background(.ultraThinMaterial, in: Capsule())
                        .padding(.bottom, 12)
                }
            }
            .onAppear {
                let avPlayer = AVPlayer(url: clipURL)
                self.player = avPlayer
                avPlayer.play()
            }
            .onDisappear {
                player?.pause()
            }
        }
    }

    private func saveToPhotos() {
        PHPhotoLibrary.requestAuthorization(for: .addOnly) { status in
            guard status == .authorized || status == .limited else {
                Task { @MainActor in
                    saveStatus = "Photos permission denied."
                }
                return
            }
            PHPhotoLibrary.shared().performChanges({
                PHAssetChangeRequest.creationRequestForAssetFromVideo(atFileURL: clipURL)
            }) { success, error in
                Task { @MainActor in
                    saveStatus = success
                        ? "Saved to Photos!"
                        : (error?.localizedDescription ?? "Could not save video.")
                }
            }
        }
    }
}

enum AIDataConsentSheetMode {
    case prompt(action: AIDataSharingAction, onAllow: () -> Void, onDecline: () -> Void)
    case manage(onRevoked: (() -> Void)? = nil)
}

/// Explicit third-party AI data sharing disclosure and affirmative consent modal
/// required by Apple App Review Guidelines 5.1.1(i) and 5.1.2(i).
struct AIDataConsentSheet: View {
    @Environment(\.dismiss) private var dismiss
    @Bindable var consentStore: AIDataSharingConsentStore
    let mode: AIDataConsentSheetMode

    @State private var didResolvePrompt = false

    private var isPromptMode: Bool {
        if case .prompt = mode { return true }
        return false
    }

    var body: some View {
        NavigationStack {
            ZStack {
                NarratronTheme.backgroundGradient
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        headerCard
                        dataCategoriesCard
                        providersCard
                        privacyNoticeCard
                    }
                    .padding(16)
                }
            }
            .navigationTitle(AIDataSharingDisclosure.title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    if isPromptMode {
                        Button("Not Now") {
                            declinePrompt()
                        }
                    } else {
                        Button("Done") {
                            dismiss()
                        }
                    }
                }
            }
            .safeAreaInset(edge: .bottom) {
                actionFooter
            }
            .onDisappear {
                if case .prompt(_, _, let onDecline) = mode, !didResolvePrompt {
                    didResolvePrompt = true
                    onDecline()
                }
            }
        }
        .presentationDetents([.large])
    }

    private var headerCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Image(systemName: "hand.raised.square.fill")
                    .font(.title2)
                    .foregroundStyle(NarratronTheme.goldAccent)
                VStack(alignment: .leading, spacing: 2) {
                    Text(AIDataSharingDisclosure.title)
                        .font(.headline)
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Text("Status: \(consentStore.statusLabel)")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(
                            consentStore.hasConsent
                                ? NarratronTheme.collabAccent
                                : NarratronTheme.goldAccent
                        )
                }
                Spacer()
            }

            if case .prompt(let action, _, _) = mode {
                Text(action.promptContextText)
                    .font(.subheadline)
                    .foregroundStyle(NarratronTheme.textPrimary)
            } else {
                Text(AIDataSharingDisclosure.summary)
                    .font(.subheadline)
                    .foregroundStyle(NarratronTheme.textPrimary)
            }

            if consentStore.needsReconsentForNewVersion {
                Text("Our AI provider disclosures have been updated. Please review and re-confirm your choice.")
                    .font(.caption.weight(.medium))
                    .foregroundStyle(NarratronTheme.goldAccent)
            }

            if let updatedAt = consentStore.record?.updatedAt {
                Text("Last updated \(updatedAt.formatted(date: .abbreviated, time: .shortened))")
                    .font(.caption2)
                    .foregroundStyle(NarratronTheme.textMuted)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .narratronCard(borderColor: NarratronTheme.goldAccent.opacity(0.45))
    }

    private var dataCategoriesCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("What Data Is Sent to AI Providers")
                .font(.headline)
                .foregroundStyle(NarratronTheme.goldAccent)

            ForEach(AIDataSharingDisclosure.dataCategories) { category in
                HStack(alignment: .top, spacing: 10) {
                    Image(systemName: category.systemImage)
                        .font(.subheadline)
                        .foregroundStyle(NarratronTheme.sceneAccent)
                        .frame(width: 22, alignment: .center)
                        .padding(.top, 2)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(category.title)
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(NarratronTheme.textPrimary)
                        Text(category.detail)
                            .font(.caption)
                            .foregroundStyle(NarratronTheme.textMuted)
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .narratronCard()
    }

    private var providersCard: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Third-Party AI Providers")
                .font(.headline)
                .foregroundStyle(NarratronTheme.goldAccent)

            ForEach(AIDataSharingDisclosure.providers) { provider in
                VStack(alignment: .leading, spacing: 6) {
                    Text(provider.name)
                        .font(.subheadline.weight(.bold))
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Text("Used for: \(provider.purpose)")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                    Text("Data shared: \(provider.dataShared)")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                    HStack(spacing: 14) {
                        Link(destination: provider.privacyPolicyURL) {
                            Label("Privacy Policy", systemImage: "arrow.up.right")
                                .font(.caption.weight(.semibold))
                        }
                        if let termsURL = provider.termsURL {
                            Link(destination: termsURL) {
                                Label("API Terms", systemImage: "arrow.up.right")
                                    .font(.caption.weight(.semibold))
                            }
                        }
                    }
                    .foregroundStyle(NarratronTheme.goldAccent)
                    .padding(.top, 2)
                }
                if provider.id != AIDataSharingDisclosure.providers.last?.id {
                    Divider().overlay(NarratronTheme.border)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .narratronCard()
    }

    private var privacyNoticeCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Privacy & Control")
                .font(.headline)
                .foregroundStyle(NarratronTheme.goldAccent)
            Text(AIDataSharingDisclosure.termsNotice)
                .font(.caption)
                .foregroundStyle(NarratronTheme.textMuted)
            Text(AIDataSharingDisclosure.revocationNotice)
                .font(.caption)
                .foregroundStyle(NarratronTheme.textMuted)
            HStack(spacing: 16) {
                Link(destination: AIDataSharingDisclosure.privacyPolicyURL()) {
                    Label("Privacy Policy", systemImage: "hand.raised")
                        .font(.footnote.weight(.semibold))
                }
                Link(destination: AIDataSharingDisclosure.termsOfUseURL()) {
                    Label("Terms of Use", systemImage: "doc.text")
                        .font(.footnote.weight(.semibold))
                }
            }
            .foregroundStyle(NarratronTheme.goldAccent)
            .padding(.top, 4)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .narratronCard()
    }

    private var actionFooter: some View {
        VStack(spacing: 10) {
            switch mode {
            case .prompt(_, let onAllow, _):
                Button {
                    didResolvePrompt = true
                    consentStore.grantConsent()
                    dismiss()
                    onAllow()
                } label: {
                    Text("Allow AI Data Sharing")
                        .font(.headline)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 6)
                }
                .buttonStyle(.borderedProminent)
                .tint(NarratronTheme.goldAccent)
                .foregroundStyle(.black)

                Button {
                    declinePrompt()
                } label: {
                    Text("Not Now")
                        .font(.subheadline.weight(.semibold))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 4)
                }
                .buttonStyle(.bordered)
                .foregroundStyle(NarratronTheme.textPrimary)

            case .manage(let onRevoked):
                if consentStore.hasConsent {
                    Button(role: .destructive) {
                        consentStore.revokeConsent()
                        onRevoked?()
                    } label: {
                        Text("Revoke AI Data Sharing")
                            .font(.headline)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 6)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(NarratronTheme.dangerAccent)
                } else {
                    Button {
                        consentStore.grantConsent()
                    } label: {
                        Text("Allow AI Data Sharing")
                            .font(.headline)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 6)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(NarratronTheme.goldAccent)
                    .foregroundStyle(.black)
                }
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(NarratronTheme.surface.opacity(0.96))
        .overlay(alignment: .top) {
            Divider().overlay(NarratronTheme.border)
        }
    }

    private func declinePrompt() {
        guard case .prompt(_, _, let onDecline) = mode else {
            dismiss()
            return
        }
        if !didResolvePrompt {
            didResolvePrompt = true
            onDecline()
        }
        dismiss()
    }
}

/// Manages blocked accounts from either the Lobby account section or an active theater's Party tab.
struct BlockedUsersSheet: View {
    @Environment(\.dismiss) private var dismiss

    let blockedUsers: [BlockedUser]
    let isLoading: Bool
    let onRefresh: () async -> Void
    let onBlockUsername: (String) async throws -> Void
    let onUnblockUsername: (String) async throws -> Void

    @State private var usernameInput = ""
    @State private var isSubmitting = false
    @State private var unblockingUsernames: Set<String> = []
    @State private var errorMessage: String?

    private var trimmedUsername: String {
        usernameInput.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    HStack(spacing: 8) {
                        TextField("Username to block", text: $usernameInput)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .disabled(isSubmitting)
                        Button("Block") {
                            Task { await blockInputUser() }
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(NarratronTheme.dangerAccent)
                        .disabled(isSubmitting || trimmedUsername.isEmpty)
                    }
                } header: {
                    Text("Block a User")
                } footer: {
                    Text("Blocked users' chat messages and suggestions are hidden immediately, and they cannot join theaters you own.")
                }

                if let errorMessage {
                    Section {
                        Text(errorMessage)
                            .font(.footnote)
                            .foregroundStyle(NarratronTheme.dangerAccent)
                    }
                }

                Section("Blocked Users") {
                    if isLoading && blockedUsers.isEmpty {
                        ProgressView("Loading blocked users…")
                    } else if blockedUsers.isEmpty {
                        Text("You have not blocked any users.")
                            .font(.footnote)
                            .foregroundStyle(NarratronTheme.textMuted)
                    } else {
                        ForEach(blockedUsers) { user in
                            HStack {
                                Label("@\(user.username)", systemImage: "person.slash")
                                    .font(.subheadline)
                                Spacer()
                                Button("Unblock") {
                                    Task { await unblock(user.username) }
                                }
                                .font(.caption.bold())
                                .buttonStyle(.bordered)
                                .disabled(unblockingUsernames.contains(user.username))
                            }
                        }
                    }
                }
            }
            .navigationTitle("Blocked Users")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .refreshable {
                await onRefresh()
            }
            .task {
                await onRefresh()
            }
        }
    }

    private func blockInputUser() async {
        let target = trimmedUsername
        guard !target.isEmpty, !isSubmitting else { return }
        isSubmitting = true
        errorMessage = nil
        defer { isSubmitting = false }
        do {
            try await onBlockUsername(target)
            usernameInput = ""
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func unblock(_ username: String) async {
        guard !unblockingUsernames.contains(username) else { return }
        unblockingUsernames.insert(username)
        errorMessage = nil
        defer { unblockingUsernames.remove(username) }
        do {
            try await onUnblockUsername(username)
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}

/// Natural-language theater.yaml configuration assistant for theater owners.
struct TheaterConfigAssistantSheet: View {
    @Bindable var store: TheaterRemoteStore
    var onBeforeSubmit: (() -> Void)? = nil
    let onCreditsUpdated: (Double) -> Void
    @Environment(\.dismiss) private var dismiss

    @State private var promptText = ""
    @State private var isUpdating = false
    @State private var errorMessage: String?
    @State private var lastResult: TheaterConfigUpdateResponse?
    @State private var showRawYAML = false

    private let examplePrompts: [String] = [
        "Switch visuals to gothic watercolor and cycle every 12 seconds",
        "Enable character voicing and narration voicing",
        "Turn off AI image generation and make the narrator more serious",
    ]

    private var trimmedPrompt: String {
        promptText.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("Describe the settings you want to change")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(NarratronTheme.textPrimary)
                        Text("Uses AI to update, validate, and save theater.yaml (0.1 credits when changes are saved). The agent is stopped and restarted automatically to apply changes.")
                            .font(.caption)
                            .foregroundStyle(NarratronTheme.textMuted)
                    }

                    TextEditor(text: $promptText)
                        .frame(minHeight: 110)
                        .padding(8)
                        .scrollContentBackground(.hidden)
                        .background(NarratronTheme.surfaceElevated, in: RoundedRectangle(cornerRadius: 10))
                        .overlay(
                            RoundedRectangle(cornerRadius: 10)
                                .stroke(NarratronTheme.border, lineWidth: 1)
                        )
                        .disabled(isUpdating)

                    VStack(alignment: .leading, spacing: 6) {
                        Text("Examples")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(NarratronTheme.textMuted)
                        ForEach(examplePrompts, id: \.self) { sample in
                            Button {
                                promptText = sample
                            } label: {
                                Text(sample)
                                    .font(.caption)
                                    .multilineTextAlignment(.leading)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(.horizontal, 10)
                                    .padding(.vertical, 7)
                                    .background(NarratronTheme.surfaceElevated, in: RoundedRectangle(cornerRadius: 8))
                                    .overlay(
                                        RoundedRectangle(cornerRadius: 8)
                                            .stroke(NarratronTheme.border, lineWidth: 1)
                                    )
                            }
                            .buttonStyle(.plain)
                            .foregroundStyle(NarratronTheme.textPrimary)
                            .disabled(isUpdating)
                        }
                    }

                    Button {
                        Task { await submitUpdate() }
                    } label: {
                        HStack(spacing: 8) {
                            if isUpdating {
                                ProgressView()
                                    .tint(.black)
                            } else {
                                Image(systemName: "wand.and.stars")
                            }
                            Text(isUpdating ? "Updating & Restarting…" : "Update & Save Config")
                                .font(.subheadline.weight(.semibold))
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 10)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(NarratronTheme.goldAccent)
                    .foregroundStyle(.black)
                    .disabled(isUpdating || trimmedPrompt.isEmpty)

                    if let errorMessage {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(NarratronTheme.dangerAccent)
                            Text(errorMessage)
                                .font(.footnote)
                                .foregroundStyle(NarratronTheme.dangerAccent)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .narratronCard(borderColor: NarratronTheme.dangerAccent.opacity(0.45))
                    }

                    if let result = lastResult {
                        resultCard(result)
                    }
                }
                .padding(16)
            }
            .background(NarratronTheme.backgroundGradient)
            .navigationTitle("Theater Config")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
    }

    @ViewBuilder
    private func resultCard(_ result: TheaterConfigUpdateResponse) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: result.changed ? "checkmark.circle.fill" : "info.circle.fill")
                    .foregroundStyle(result.changed ? NarratronTheme.collabAccent : NarratronTheme.goldAccent)
                Text(result.changed ? "Saved to Theater" : "No Changes Needed")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(NarratronTheme.textPrimary)
                Spacer()
                if result.creditsCharged > 0 {
                    Text("-\(result.creditsCharged.formatted(.number.precision(.fractionLength(0...2)))) cr")
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }

            Text(result.summary)
                .font(.footnote)
                .foregroundStyle(NarratronTheme.textPrimary)

            if !result.changes.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(result.changes) { change in
                        VStack(alignment: .leading, spacing: 2) {
                            Text(change.path)
                                .font(.caption.monospaced().weight(.semibold))
                                .foregroundStyle(NarratronTheme.goldAccent)
                            Text("\(change.oldValue?.displayString ?? "unset") → \(change.newValue?.displayString ?? "removed")")
                                .font(.caption2.monospaced())
                                .foregroundStyle(NarratronTheme.textMuted)
                                .lineLimit(3)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(8)
                        .background(NarratronTheme.surfaceElevated, in: RoundedRectangle(cornerRadius: 8))
                    }
                }
            }

            DisclosureGroup("View Saved YAML", isExpanded: $showRawYAML) {
                ScrollView(.horizontal, showsIndicators: true) {
                    Text(result.configYAML)
                        .font(.caption2.monospaced())
                        .foregroundStyle(NarratronTheme.textMuted)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.top, 6)
                }
            }
            .font(.caption.weight(.semibold))
            .tint(NarratronTheme.goldAccent)
        }
        .narratronCard(
            borderColor: (result.changed ? NarratronTheme.collabAccent : NarratronTheme.goldAccent).opacity(0.45)
        )
    }

    private func submitUpdate() async {
        guard !trimmedPrompt.isEmpty, !isUpdating else { return }
        isUpdating = true
        errorMessage = nil
        onBeforeSubmit?()
        defer { isUpdating = false }
        do {
            if let response = try await store.updateTheaterConfig(prompt: trimmedPrompt) {
                lastResult = response
                if response.changed {
                    promptText = ""
                    onCreditsUpdated(response.credits)
                }
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}
