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
