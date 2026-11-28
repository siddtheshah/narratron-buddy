import AVFoundation
import Foundation
import NarratronKit
import Observation

/// Native dual-deck `AVPlayer` audio controller for the Watch tab and Second-Screen Stage.
/// Plays shuffled background music playlists and generation-synced scene narration speech.
@MainActor
@Observable
public final class WatchAudioPlayer {
    public private(set) var isMuted: Bool = true
    public private(set) var lastMuteFlashText: String?

    private var coordinator = SpeechQueueCoordinator()
    private let musicPlayer = AVPlayer()
    private let speechPlayer = AVPlayer()
    private var environment: ServerEnvironment = .production
    private var bearerToken: String?
    @ObservationIgnored private nonisolated(unsafe) var musicEndObserver: NSObjectProtocol?
    @ObservationIgnored private nonisolated(unsafe) var speechEndObserver: NSObjectProtocol?
    private var flashTask: Task<Void, Never>?

    public init() {
        musicPlayer.isMuted = true
        speechPlayer.isMuted = true
        musicPlayer.volume = 0.5
        speechPlayer.volume = 1.0
    }

    deinit {
        if let musicEndObserver { NotificationCenter.default.removeObserver(musicEndObserver) }
        if let speechEndObserver { NotificationCenter.default.removeObserver(speechEndObserver) }
    }

    public func configure(environment: ServerEnvironment, bearerToken: String?) {
        self.environment = environment
        self.bearerToken = bearerToken
    }

    public func toggleMute() {
        isMuted.toggle()
        musicPlayer.isMuted = isMuted
        speechPlayer.isMuted = isMuted
        flashMuteIndicator()
        if !isMuted {
            if musicPlayer.currentItem != nil && !coordinator.musicPaused {
                musicPlayer.play()
            }
            if speechPlayer.currentItem != nil {
                speechPlayer.play()
            }
        }
    }

    public func update(status: RemoteStatus?, active: Bool) {
        let directives = coordinator.update(
            music: status?.music,
            committedSpeechGeneration: status?.committedSceneSpeechGeneration,
            active: active
        )

        if directives.stopCurrentSpeech {
            speechPlayer.pause()
            speechPlayer.replaceCurrentItem(with: nil)
        }
        if let speechPath = directives.speechPathToPlay {
            playSpeech(path: speechPath)
        }

        if directives.resetMusicTrack {
            musicPlayer.pause()
            if let trackPath = directives.musicTrackPath {
                loadMusicTrack(path: trackPath, autoplay: directives.shouldPlayMusic)
            } else {
                musicPlayer.replaceCurrentItem(with: nil)
            }
        } else if directives.shouldPlayMusic {
            if musicPlayer.currentItem == nil, let trackPath = directives.musicTrackPath {
                loadMusicTrack(path: trackPath, autoplay: true)
            } else if musicPlayer.timeControlStatus != .playing {
                musicPlayer.play()
            }
        } else {
            musicPlayer.pause()
        }
    }

    public func enqueueSpeech(audioURL: String, speechGeneration: Int) {
        if let next = coordinator.enqueueSpeech(audioURL: audioURL, speechGeneration: speechGeneration) {
            playSpeech(path: next.audioURL)
        }
    }

    public func stopAll() {
        update(status: nil, active: false)
        musicPlayer.replaceCurrentItem(with: nil)
        speechPlayer.replaceCurrentItem(with: nil)
    }

    private func loadMusicTrack(path: String, autoplay: Bool) {
        guard let url = environment.resolveMediaURL(path) else { return }
        let item = makeAuthenticatedItem(url: url)
        if let musicEndObserver { NotificationCenter.default.removeObserver(musicEndObserver) }
        musicEndObserver = NotificationCenter.default.addObserver(
            forName: .AVPlayerItemDidPlayToEndTime,
            object: item,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                if let nextPath = self?.coordinator.musicTrackDidFinish() {
                    self?.loadMusicTrack(path: nextPath, autoplay: true)
                }
            }
        }
        musicPlayer.replaceCurrentItem(with: item)
        musicPlayer.isMuted = isMuted
        if autoplay {
            musicPlayer.play()
        }
    }

    private func playSpeech(path: String) {
        guard let url = environment.resolveMediaURL(path) else { return }
        let item = makeAuthenticatedItem(url: url)
        if let speechEndObserver { NotificationCenter.default.removeObserver(speechEndObserver) }
        speechEndObserver = NotificationCenter.default.addObserver(
            forName: .AVPlayerItemDidPlayToEndTime,
            object: item,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                self?.speechPlayer.replaceCurrentItem(with: nil)
                if let next = self?.coordinator.speechDidFinish() {
                    self?.playSpeech(path: next.audioURL)
                }
            }
        }
        speechPlayer.replaceCurrentItem(with: item)
        speechPlayer.isMuted = isMuted
        speechPlayer.play()
    }

    private func makeAuthenticatedItem(url: URL) -> AVPlayerItem {
        var headers: [String: String] = ["X-Narratron-Client": "native"]
        if let bearerToken, !bearerToken.isEmpty {
            headers["Authorization"] = "Bearer \(bearerToken)"
        }
        let asset = AVURLAsset(url: url, options: ["AVURLAssetHTTPHeaderFieldsKey": headers])
        return AVPlayerItem(asset: asset)
    }

    private func flashMuteIndicator() {
        lastMuteFlashText = isMuted ? "Muted" : "Audio On"
        flashTask?.cancel()
        flashTask = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(900))
            guard !Task.isCancelled else { return }
            self?.lastMuteFlashText = nil
        }
    }
}
