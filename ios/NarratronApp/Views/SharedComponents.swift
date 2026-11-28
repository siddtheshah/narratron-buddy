import AVKit
import NarratronKit
import Photos
import SwiftUI
import UIKit
import WebKit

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

/// Loads authenticated Narratron images (attaching Bearer token) and surfaces the decoded `UIImage`
/// so Picture-in-Picture and external stage views stay in sync.
struct AuthenticatedImageView: View {
    let url: URL?
    let apiClient: NarratronAPIClient
    var contentMode: ContentMode = .fit
    var onImageLoaded: ((UIImage) -> Void)?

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
            if let image = UIImage(data: data) {
                loadedImage = image
                loadedURL = url
                onImageLoaded?(image)
            }
        } catch {
            // Leave previous image or placeholder visible; next status poll retries.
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

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        let webView = WKWebView(frame: .zero, configuration: config)
        webView.isOpaque = false
        webView.backgroundColor = .clear
        webView.scrollView.backgroundColor = .clear
        webView.isUserInteractionEnabled = isInteractive
        loadAuthenticatedURL(in: webView)
        return webView
    }

    func updateUIView(_ webView: WKWebView, context: Context) {
        webView.isUserInteractionEnabled = isInteractive
        if webView.url?.absoluteString != url.absoluteString {
            loadAuthenticatedURL(in: webView)
        }
    }

    private func loadAuthenticatedURL(in webView: WKWebView) {
        var request = URLRequest(url: url)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        if let bearerToken, !bearerToken.isEmpty {
            request.setValue("Bearer \(bearerToken)", forHTTPHeaderField: "Authorization")
            if let host = serverOrigin.host,
               let cookie = HTTPCookie(properties: [
                   .domain: host,
                   .path: "/",
                   .name: "auth_token",
                   .value: bearerToken,
                   .secure: serverOrigin.scheme?.lowercased() == "https",
               ]) {
                webView.configuration.websiteDataStore.httpCookieStore.setCookie(cookie) {
                    webView.load(request)
                }
                return
            }
        }
        webView.load(request)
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
