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
/// 3D Three.js avatar packages, and the external theater stage with session cookies/Bearer token.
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
            guard let requestedURL, webView.url == requestedURL else { return }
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
        if avatar != nil || !isInteractive {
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

/// Keeps loaded 3D avatar `WKWebView` instances alive across tab switches, subtab switches,
/// and theater re-entries so each avatar package loads once in the app.
@MainActor
final class AvatarWebViewCache {
    static let shared = AvatarWebViewCache()

    private struct CacheKey: Hashable {
        let url: URL
        let bearerToken: String?
    }

    private let maxEntries = 4
    private var entries: [CacheKey: AvatarWebViewEntry] = [:]
    private var lruOrder: [CacheKey] = []
    private nonisolated(unsafe) var memoryWarningObserver: NSObjectProtocol?

    private init() {
        memoryWarningObserver = NotificationCenter.default.addObserver(
            forName: UIApplication.didReceiveMemoryWarningNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                self?.evictDetached()
            }
        }
    }

    deinit {
        if let memoryWarningObserver {
            NotificationCenter.default.removeObserver(memoryWarningObserver)
        }
    }

    func entry(for url: URL, serverOrigin: URL, bearerToken: String?) -> AvatarWebViewEntry {
        let key = CacheKey(url: url, bearerToken: bearerToken)
        if let existing = entries[key] {
            touch(key)
            existing.reloadIfTerminated()
            return existing
        }
        let created = AvatarWebViewEntry(url: url, serverOrigin: serverOrigin, bearerToken: bearerToken)
        entries[key] = created
        lruOrder.append(key)
        evictOverflowIfNeeded()
        created.loadIfNeeded()
        return created
    }

    func clearAll() {
        for entry in entries.values {
            entry.teardown()
        }
        entries.removeAll()
        lruOrder.removeAll()
    }

    private func touch(_ key: CacheKey) {
        if let index = lruOrder.firstIndex(of: key) {
            lruOrder.remove(at: index)
        }
        lruOrder.append(key)
    }

    private func evictOverflowIfNeeded() {
        guard entries.count > maxEntries else { return }
        for key in lruOrder where entries.count > maxEntries {
            guard let entry = entries[key], entry.webView.superview == nil else { continue }
            entry.teardown()
            entries.removeValue(forKey: key)
            lruOrder.removeAll { $0 == key }
        }
    }

    private func evictDetached() {
        let detachedKeys = lruOrder.filter { key in
            guard let entry = entries[key] else { return true }
            return entry.webView.superview == nil
        }
        for key in detachedKeys {
            entries.removeValue(forKey: key)?.teardown()
            lruOrder.removeAll { $0 == key }
        }
    }
}

@MainActor
final class AvatarWebViewEntry: NSObject, WKNavigationDelegate {
    let url: URL
    let serverOrigin: URL
    let bearerToken: String?
    let webView: WKWebView

    private var loadTask: Task<Void, Never>?
    private var navigation: WKNavigation?
    private var hasStartedLoad = false
    private var pageLoaded = false
    private var terminatedWhileDetached = false
    private var latestAvatar: RemoteAvatarStatus?
    private var syncedAvatar: RemoteAvatarStatus?

    init(url: URL, serverOrigin: URL, bearerToken: String?) {
        self.url = url
        self.serverOrigin = serverOrigin
        self.bearerToken = bearerToken

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        let webView = WKWebView(frame: .zero, configuration: config)
        webView.scrollView.isScrollEnabled = false
        webView.isOpaque = false
        webView.backgroundColor = .clear
        webView.scrollView.backgroundColor = .clear
        webView.isUserInteractionEnabled = true
        webView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        self.webView = webView

        super.init()
        webView.navigationDelegate = self
    }

    func loadIfNeeded() {
        guard !hasStartedLoad else { return }
        hasStartedLoad = true
        startLoad()
    }

    func reloadIfTerminated() {
        guard terminatedWhileDetached else { return }
        terminatedWhileDetached = false
        pageLoaded = false
        syncedAvatar = nil
        startLoad()
    }

    func syncAvatar(_ avatar: RemoteAvatarStatus) {
        let changed = latestAvatar != avatar
        latestAvatar = avatar
        if changed || syncedAvatar != avatar {
            applyLatestAvatar()
        }
    }

    func teardown() {
        loadTask?.cancel()
        loadTask = nil
        navigation = nil
        pageLoaded = false
        webView.navigationDelegate = nil
        webView.stopLoading()
        webView.removeFromSuperview()
    }

    private func startLoad() {
        loadTask?.cancel()
        navigation = nil
        pageLoaded = false
        webView.stopLoading()

        let environment = ServerEnvironment(baseURL: serverOrigin)
        guard environment.matchesOrigin(of: url) else { return }

        var request = URLRequest(url: url)
        let secure = url.scheme == "https" ? "; Secure" : ""
        var cookies = HTTPCookieStorage.shared.cookies(for: url)?.filter { $0.name == "canvas_access" } ?? []
        if let bearerToken, !bearerToken.isEmpty {
            request.setValue("Bearer \(bearerToken)", forHTTPHeaderField: "Authorization")
            cookies += HTTPCookie.cookies(withResponseHeaderFields: [
                "Set-Cookie": "auth_token=\(bearerToken); Path=/; HttpOnly; SameSite=Lax\(secure)",
            ], for: serverOrigin)
        }

        loadTask = Task { @MainActor [weak self] in
            guard let self else { return }
            let cookieStore = self.webView.configuration.websiteDataStore.httpCookieStore
            for cookie in await cookieStore.allCookies() where cookie.name == "auth_token" {
                guard !Task.isCancelled else { return }
                await cookieStore.deleteCookie(cookie)
            }
            for cookie in cookies {
                guard !Task.isCancelled else { return }
                await cookieStore.setCookie(cookie)
            }
            if !Task.isCancelled {
                self.navigation = self.webView.load(request)
            }
        }
    }

    private func applyLatestAvatar() {
        guard pageLoaded, webView.url == url, let avatar = latestAvatar else { return }
        syncedAvatar = avatar
        webView.callAsyncJavaScript(
            "window.setNarratronAvatarAction?.(action, sequence)",
            arguments: ["action": avatar.action ?? "", "sequence": avatar.sequence],
            in: nil,
            in: .page,
            completionHandler: nil
        )
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard let navigation, navigation === self.navigation else { return }
        pageLoaded = true
        applyLatestAvatar()
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        pageLoaded = false
        syncedAvatar = nil
        if webView.window != nil {
            startLoad()
        } else {
            terminatedWhileDetached = true
        }
    }
}

/// Hosts a cached `AvatarWebViewEntry` inside a lightweight container so detaching this
/// SwiftUI view preserves the loaded Three.js avatar scene instead of reloading it.
struct CachedAvatarWebView: UIViewRepresentable {
    let url: URL
    let bearerToken: String?
    let serverOrigin: URL
    let avatar: RemoteAvatarStatus

    final class Coordinator {
        var currentEntry: AvatarWebViewEntry?
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> UIView {
        let container = UIView(frame: .zero)
        container.backgroundColor = .clear
        container.isOpaque = false
        return container
    }

    func updateUIView(_ container: UIView, context: Context) {
        let entry = AvatarWebViewCache.shared.entry(
            for: url,
            serverOrigin: serverOrigin,
            bearerToken: bearerToken
        )
        if context.coordinator.currentEntry !== entry {
            if let previous = context.coordinator.currentEntry?.webView, previous.superview === container {
                previous.removeFromSuperview()
            }
            context.coordinator.currentEntry = entry
        }
        if entry.webView.superview !== container {
            entry.webView.removeFromSuperview()
            entry.webView.frame = container.bounds
            container.addSubview(entry.webView)
        }
        entry.syncAvatar(avatar)
    }

    static func dismantleUIView(_ container: UIView, coordinator: Coordinator) {
        if let webView = coordinator.currentEntry?.webView, webView.superview === container {
            webView.removeFromSuperview()
        }
        coordinator.currentEntry = nil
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
    case prompt(context: String, onAllow: () -> Void = {})
    case manage
}

/// Explicit third-party AI data sharing disclosure and affirmative consent modal
/// required by Apple App Review Guidelines 5.1.1(i) and 5.1.2(i).
struct AIDataConsentSheet: View {
    @Environment(\.dismiss) private var dismiss
    @Bindable var consentStore: AIDataSharingConsentStore
    let mode: AIDataConsentSheetMode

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
                            dismiss()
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

            Text(context)
                .font(.subheadline)
                .foregroundStyle(NarratronTheme.textPrimary)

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

    private var context: String {
        if case .prompt(let context, _) = mode { return context }
        return AIDataSharingDisclosure.summary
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
            case .prompt(_, let onAllow):
                Button {
                    consentStore.grantConsent()
                    onAllow()
                    dismiss()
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
                    dismiss()
                } label: {
                    Text("Not Now")
                        .font(.subheadline.weight(.semibold))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 4)
                }
                .buttonStyle(.bordered)
                .foregroundStyle(NarratronTheme.textPrimary)

            case .manage:
                if consentStore.hasConsent {
                    Button(role: .destructive) {
                        consentStore.revokeConsent()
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

struct TheaterSettingsSheet: View {
    let apiClient: NarratronAPIClient
    let theaterID: String

    @Environment(\.dismiss) private var dismiss
    @FocusState private var searchFocused: Bool
    @State private var query = ""
    @State private var selectedGroup: String?
    @State private var settings: [TheaterSetting] = []
    @State private var drafts: [String: String] = [:]
    @State private var pendingValues: [String: JSONValue] = [:]
    @State private var saveMessages: [String: String] = [:]
    @State private var saved: Set<String> = []
    @State private var isLoading = true
    @State private var loadError: String?

    private var allGroups: [String] {
        var groups: Set<String> = []
        return settings.map(\.group).filter { groups.insert($0).inserted }
    }

    private var matchingSettings: [TheaterSetting] {
        settings.filter { setting in
            (selectedGroup == nil || setting.group == selectedGroup) && setting.matches(query)
        }
    }

    private var matchingGroups: [String] {
        var groups: Set<String> = []
        return matchingSettings.map(\.group).filter { groups.insert($0).inserted }
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                searchField
                    .padding(.horizontal, 16)
                    .padding(.top, 12)
                    .padding(.bottom, 10)
                if !isLoading && loadError == nil && !allGroups.isEmpty {
                    groupChipsBar
                }
                if isLoading {
                    ProgressView("Loading settings…")
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else if let loadError {
                    ContentUnavailableView {
                        Label("Couldn’t Load Settings", systemImage: "exclamationmark.circle")
                    } description: {
                        Text(loadError)
                    } actions: {
                        Button("Retry") { Task { await loadSettings() } }
                    }
                } else if matchingSettings.isEmpty {
                    if let selectedGroup, !query.isEmpty {
                        ContentUnavailableView {
                            Label("No Results in \(selectedGroup)", systemImage: "magnifyingglass")
                        } description: {
                            Text("No settings in \(selectedGroup) match “\(query)”.")
                        } actions: {
                            Button("Search All Sections") {
                                self.selectedGroup = nil
                            }
                        }
                    } else {
                        ContentUnavailableView.search(text: query)
                    }
                } else {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 10) {
                            ForEach(matchingGroups, id: \.self) { group in
                                Text(group)
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundStyle(NarratronTheme.goldAccent)
                                    .accessibilityAddTraits(.isHeader)
                                    .padding(.top, 6)
                                ForEach(matchingSettings.filter { $0.group == group }) { setting in
                                    settingRow(setting)
                                }
                            }
                            Text("Agent settings take effect the next time the agent starts.")
                                .font(.footnote)
                                .foregroundStyle(NarratronTheme.textMuted)
                                .padding(.top, 6)
                        }
                        .padding(.horizontal, 16)
                        .padding(.bottom, 18)
                    }
                    .scrollDismissesKeyboard(.interactively)
                }
            }
            .background(NarratronTheme.backgroundGradient)
            .navigationTitle("Theater Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                        .disabled(!pendingValues.isEmpty)
                }
                ToolbarItem(placement: .primaryAction) {
                    Button("Reload settings", systemImage: "arrow.clockwise") {
                        Task { await loadSettings() }
                    }
                    .disabled(isLoading || !pendingValues.isEmpty)
                }
            }
            .task { await loadSettings() }
        }
        .interactiveDismissDisabled(!pendingValues.isEmpty)
    }

    private var searchField: some View {
        HStack(spacing: 8) {
            Image(systemName: "magnifyingglass")
                .foregroundStyle(NarratronTheme.textMuted)
                .accessibilityHidden(true)
            TextField("Search settings", text: $query)
                .focused($searchFocused)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .submitLabel(.search)
                .onSubmit { searchFocused = false }
            if !query.isEmpty {
                Button("Clear search", systemImage: "xmark.circle.fill") { query = "" }
                    .labelStyle(.iconOnly)
                    .foregroundStyle(NarratronTheme.textMuted)
            }
        }
        .padding(12)
        .background(NarratronTheme.surfaceElevated, in: RoundedRectangle(cornerRadius: 10))
        .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(NarratronTheme.border))
    }

    private var groupChipsBar: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                groupChip(title: "All", isSelected: selectedGroup == nil) {
                    selectedGroup = nil
                    searchFocused = false
                }
                ForEach(allGroups, id: \.self) { group in
                    groupChip(title: group, isSelected: selectedGroup == group) {
                        selectedGroup = selectedGroup == group ? nil : group
                        searchFocused = false
                    }
                }
            }
            .padding(.horizontal, 16)
            .padding(.bottom, 10)
        }
    }

    private func groupChip(title: String, isSelected: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title)
                .font(.footnote.weight(.semibold))
                .foregroundStyle(isSelected ? Color.black : NarratronTheme.textPrimary)
                .padding(.horizontal, 12)
                .padding(.vertical, 7)
                .background(
                    isSelected ? NarratronTheme.goldAccent : NarratronTheme.surfaceElevated,
                    in: Capsule()
                )
                .overlay(
                    Capsule()
                        .strokeBorder(
                            isSelected ? NarratronTheme.goldAccent : NarratronTheme.border,
                            lineWidth: 1
                        )
                )
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }

    private func settingRow(_ setting: TheaterSetting) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            if setting.kind == .toggle {
                Toggle(isOn: Binding(
                    get: { (pendingValues[setting.id] ?? setting.value) == .bool(true) },
                    set: { save(setting, value: .bool($0)) }
                )) {
                    rowLabel(setting)
                }
                .tint(NarratronTheme.collabAccent)
                .disabled(pendingValues[setting.id] != nil)
            } else {
                rowLabel(setting)
                if setting.kind == .choice {
                    Menu {
                        Button("Automatic") { save(setting, value: .null) }
                        ForEach(setting.choices, id: \.self) { choice in
                            Button(choice.capitalized) { save(setting, value: .string(choice)) }
                        }
                    } label: {
                        let value = pendingValues[setting.id] ?? setting.value
                        Label(value == .null ? "Automatic" : value.displayString.capitalized, systemImage: "chevron.up.chevron.down")
                            .font(.subheadline.weight(.medium))
                    }
                    .accessibilityLabel("\(setting.title) selection")
                    .disabled(pendingValues[setting.id] != nil)
                } else {
                    editor(setting)
                }
            }
            if pendingValues[setting.id] != nil {
                ProgressView("Saving…")
                    .font(.caption)
            } else if let message = saveMessages[setting.id] {
                Label(message, systemImage: "exclamationmark.circle")
                    .font(.footnote)
                    .foregroundStyle(NarratronTheme.dangerAccent)
            } else if saved.contains(setting.id) {
                Label("Saved", systemImage: "checkmark.circle")
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.collabAccent)
            }
        }
        .narratronCard()
    }

    private func rowLabel(_ setting: TheaterSetting) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(setting.title)
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(NarratronTheme.textPrimary)
            if !setting.description.isEmpty {
                Text(setting.description)
                    .font(.footnote)
                    .foregroundStyle(NarratronTheme.textMuted)
            }
        }
    }

    private func editor(_ setting: TheaterSetting) -> some View {
        let original = editorText(setting.value)
        let draft = Binding(
            get: { drafts[setting.id] ?? original },
            set: { drafts[setting.id] = $0 }
        )
        return HStack(alignment: .bottom, spacing: 10) {
            TextField(setting.kind == .number ? "Value" : setting.title, text: draft, axis: .vertical)
                .lineLimit(setting.kind == .multiline ? 3...6 : 1...3)
                .keyboardType(setting.kind == .number ? .decimalPad : .default)
                .accessibilityLabel(setting.title)
                .padding(9)
                .background(NarratronTheme.surfaceElevated, in: RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(NarratronTheme.border))
            Button("Save") {
                if setting.kind == .number {
                    let separator = Locale.current.decimalSeparator ?? "."
                    let text = draft.wrappedValue.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard let number = Double(text.replacingOccurrences(of: separator, with: ".")), number.isFinite else {
                        saveMessages[setting.id] = "Enter a number."
                        return
                    }
                    save(setting, value: .number(number))
                } else {
                    save(setting, value: .string(draft.wrappedValue))
                }
            }
            .buttonStyle(.borderedProminent)
            .tint(NarratronTheme.goldAccent)
            .foregroundStyle(.black)
            .accessibilityLabel("Save \(setting.title)")
            .disabled(draft.wrappedValue == original)
        }
        .disabled(pendingValues[setting.id] != nil)
    }

    private func editorText(_ value: JSONValue) -> String {
        switch value {
        case .null:
            return ""
        case .number(let number):
            let raw = String(number)
            let text = raw.hasSuffix(".0") ? String(raw.dropLast(2)) : raw
            return text.replacingOccurrences(of: ".", with: Locale.current.decimalSeparator ?? ".")
        default:
            return value.displayString
        }
    }

    private func loadSettings() async {
        isLoading = true
        loadError = nil
        defer { isLoading = false }
        do {
            settings = try await apiClient.fetchTheaterSettings(theaterID: theaterID)
            if let current = selectedGroup, !allGroups.contains(current) {
                selectedGroup = nil
            }
            saveMessages = [:]
            saved = []
        } catch {
            loadError = error.localizedDescription
        }
    }

    private func save(_ setting: TheaterSetting, value: JSONValue) {
        guard pendingValues[setting.id] == nil else { return }
        pendingValues[setting.id] = value
        saveMessages[setting.id] = nil
        saved.remove(setting.id)
        Task {
            defer { pendingValues[setting.id] = nil }
            do {
                let updated = try await apiClient.saveTheaterSetting(theaterID: theaterID, setting: setting, value: value)
                if let index = settings.firstIndex(where: { $0.id == updated.id }) {
                    settings[index] = updated
                }
                drafts[setting.id] = nil
                saved.insert(setting.id)
            } catch {
                saveMessages[setting.id] = error.localizedDescription
            }
        }
    }
}
