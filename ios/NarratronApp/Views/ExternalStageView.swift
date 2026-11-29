import AVKit
import NarratronKit
import SwiftUI

/// Clean full-bleed 16:9 Stage view displayed exclusively on an external TV/projector
/// via AirPlay Screen Mirroring or USB-C/HDMI while the iPhone keeps Remote controls private.
struct ExternalStageView: View {
    @Bindable var manager: ExternalDisplayManager

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()

            if let theaterID = manager.activeTheaterID {
                switch manager.displayMode {
                case .nativeCleanStage:
                    nativeCleanStage(theaterID: theaterID)
                case .fullOBSStage:
                    fullOBSStage(theaterID: theaterID)
                }
            } else {
                VStack(spacing: 16) {
                    Image(systemName: "sparkles.tv")
                        .font(.system(size: 72))
                        .foregroundStyle(NarratronTheme.brandGradient)
                    Text("Narratron Theater Stage")
                        .font(.largeTitle.bold())
                        .foregroundStyle(.white)
                    Text("Open a theater on your iPhone to project the live canvas here.")
                        .font(.title3)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }
        }
    }

    private func nativeCleanStage(theaterID: String) -> some View {
        ZStack(alignment: .bottom) {
            if let animationPath = manager.stageLatest?.animationURL,
               let animURL = manager.activeEnvironment.resolveMediaURL(animationPath) {
                StageVideoView(url: animURL, headers: mediaHeaders(for: animURL), loops: manager.stageLatest?.animationLoop == true)
                    .ignoresSafeArea()
            } else if let url = manager.previewImageURL {
                ExternalStageImageView(url: url, headers: mediaHeaders(for: url))
                    .ignoresSafeArea()
                    .transition(.opacity)
                    .animation(.easeInOut(duration: 0.45), value: url)
            } else {
                Text("Waiting for scene…")
                    .font(.title2)
                    .foregroundStyle(NarratronTheme.textMuted)
            }

            if let narration = manager.stageLatest?.narration,
               !narration.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text(narration)
                        .font(.title3.weight(.medium))
                        .foregroundStyle(.white)
                        .shadow(color: .black.opacity(0.8), radius: 4, y: 2)
                }
                .padding(.horizontal, 28)
                .padding(.vertical, 18)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(
                    LinearGradient(
                        colors: [.clear, .black.opacity(0.78)],
                        startPoint: .top,
                        endPoint: .bottom
                    )
                )
            }
        }
        .accessibilityLabel("Narratron External Stage \(theaterID)")
    }

    private func mediaHeaders(for url: URL) -> [String: String] {
        manager.activeEnvironment.requestHeaders(for: url, bearerToken: manager.activeBearerToken)
    }

    private func fullOBSStage(theaterID: String) -> some View {
        var query = [URLQueryItem(name: "theater_id", value: theaterID)]
        if !manager.activeJoinKey.isEmpty {
            query.append(URLQueryItem(name: "join_key", value: manager.activeJoinKey))
        }
        let obsURL = manager.activeEnvironment.apiURL(path: "/obs", queryItems: query)
        return AuthenticatedWebView(
            url: obsURL,
            bearerToken: manager.activeBearerToken,
            serverOrigin: manager.activeEnvironment.baseURL,
            isInteractive: false
        )
        .ignoresSafeArea()
    }
}

private struct ExternalStageImageView: View {
    let url: URL
    let headers: [String: String]
    @State private var image: UIImage?

    var body: some View {
        Group {
            if let image {
                Image(uiImage: image)
                    .resizable()
                    .aspectRatio(contentMode: .fit)
            } else {
                ProgressView()
                    .tint(NarratronTheme.goldAccent)
            }
        }
        .task(id: url) {
            var request = URLRequest(url: url)
            for (key, value) in headers {
                request.setValue(value, forHTTPHeaderField: key)
            }
            if let (data, _) = try? await URLSession.shared.data(for: request),
               !Task.isCancelled,
               let decoded = UIImage(data: data) {
                image = decoded
            }
        }
    }
}

private struct StageVideoView: View {
    let url: URL
    let headers: [String: String]
    let loops: Bool
    @State private var player: AVQueuePlayer?
    @State private var looper: AVPlayerLooper?

    var body: some View {
        Group {
            if let player {
                VideoPlayer(player: player)
                    .disabled(true)
            } else {
                Color.black
            }
        }
        .task(id: url) {
            player?.pause()
            looper = nil
            let asset = AVURLAsset(url: url, options: ["AVURLAssetHTTPHeaderFieldsKey": headers])
            let item = AVPlayerItem(asset: asset)
            let avPlayer = AVQueuePlayer()
            if loops {
                looper = AVPlayerLooper(player: avPlayer, templateItem: item)
            } else {
                avPlayer.insert(item, after: nil)
            }
            avPlayer.isMuted = true
            avPlayer.play()
            player = avPlayer
        }
        .onDisappear {
            player?.pause()
            looper = nil
            player = nil
        }
    }
}
