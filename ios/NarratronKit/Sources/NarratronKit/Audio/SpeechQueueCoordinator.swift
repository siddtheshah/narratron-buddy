import Foundation

public struct QueuedSpeechClip: Equatable, Sendable {
    public let audioURL: String
    public let speechGeneration: Int

    public init(audioURL: String, speechGeneration: Int) {
        self.audioURL = audioURL
        self.speechGeneration = speechGeneration
    }
}

public struct WatchAudioDirectives: Equatable, Sendable {
    public let shouldPlayMusic: Bool
    public let musicTrackPath: String?
    public let resetMusicTrack: Bool
    public let speechPathToPlay: String?
    public let stopCurrentSpeech: Bool

    public init(
        shouldPlayMusic: Bool,
        musicTrackPath: String?,
        resetMusicTrack: Bool,
        speechPathToPlay: String?,
        stopCurrentSpeech: Bool
    ) {
        self.shouldPlayMusic = shouldPlayMusic
        self.musicTrackPath = musicTrackPath
        self.resetMusicTrack = resetMusicTrack
        self.speechPathToPlay = speechPathToPlay
        self.stopCurrentSpeech = stopCurrentSpeech
    }
}

/// Pure-Swift audio state coordinator matching `frontend/remote/remote-audio.ts`:
/// shuffles playlist tracks without immediate repeats and gates narration speech clips
/// by `committed_scene_speech_generation`.
public struct SpeechQueueCoordinator: Sendable {
    public private(set) var isActive: Bool = false
    public private(set) var currentPlaylistID: String?
    public private(set) var currentTracks: [String] = []
    public private(set) var remainingTracks: [String] = []
    public private(set) var currentTrackPath: String?
    public private(set) var musicPaused: Bool = false
    public private(set) var committedSpeechGeneration: Int?
    public private(set) var playingSpeechGeneration: Int?
    public private(set) var speechQueue: [QueuedSpeechClip] = []

    public init() {}

    public mutating func update(
        music: RemoteMusicStatus?,
        committedSpeechGeneration: Int?,
        active: Bool,
        pickIndex: (Int) -> Int = { Int.random(in: 0..<$0) }
    ) -> WatchAudioDirectives {
        self.isActive = active
        guard active else {
            speechQueue.removeAll()
            let hadSpeech = playingSpeechGeneration != nil
            playingSpeechGeneration = nil
            return WatchAudioDirectives(
                shouldPlayMusic: false,
                musicTrackPath: currentTrackPath,
                resetMusicTrack: false,
                speechPathToPlay: nil,
                stopCurrentSpeech: hadSpeech
            )
        }

        var stopSpeech = false
        if let gen = committedSpeechGeneration, gen != self.committedSpeechGeneration {
            self.committedSpeechGeneration = gen
            if let playing = playingSpeechGeneration, playing != gen {
                playingSpeechGeneration = nil
                stopSpeech = true
            }
        }

        let nextSpeech = popNextEligibleSpeech()

        let nextPlaylistID = music?.musicID
        let nextTracks = music?.tracks ?? []
        let paused = music?.paused ?? false
        self.musicPaused = paused

        var resetMusic = false
        if nextPlaylistID != currentPlaylistID || nextTracks != currentTracks {
            currentPlaylistID = nextPlaylistID
            currentTracks = nextTracks
            remainingTracks = []
            currentTrackPath = nil
            resetMusic = true
            if let nextPlaylistID, !nextPlaylistID.isEmpty, !nextTracks.isEmpty {
                currentTrackPath = selectNextTrack(pickIndex: pickIndex)
            }
        }

        let shouldPlayMusic = (currentPlaylistID != nil)
            && !(currentPlaylistID ?? "").isEmpty
            && !currentTracks.isEmpty
            && !paused

        return WatchAudioDirectives(
            shouldPlayMusic: shouldPlayMusic,
            musicTrackPath: currentTrackPath,
            resetMusicTrack: resetMusic,
            speechPathToPlay: nextSpeech?.audioURL,
            stopCurrentSpeech: stopSpeech
        )
    }

    public mutating func enqueueSpeech(audioURL: String, speechGeneration: Int) -> QueuedSpeechClip? {
        guard isActive, !audioURL.isEmpty else { return nil }
        if let committed = committedSpeechGeneration, speechGeneration < committed {
            return nil
        }
        speechQueue.append(QueuedSpeechClip(audioURL: audioURL, speechGeneration: speechGeneration))
        if speechQueue.count > 32 {
            speechQueue.removeFirst(speechQueue.count - 32)
        }
        return popNextEligibleSpeech()
    }

    public mutating func speechDidFinish() -> QueuedSpeechClip? {
        playingSpeechGeneration = nil
        return popNextEligibleSpeech()
    }

    public mutating func musicTrackDidFinish(
        pickIndex: (Int) -> Int = { Int.random(in: 0..<$0) }
    ) -> String? {
        guard isActive, !musicPaused, currentPlaylistID != nil, !currentTracks.isEmpty else {
            return nil
        }
        currentTrackPath = selectNextTrack(pickIndex: pickIndex)
        return currentTrackPath
    }

    private mutating func popNextEligibleSpeech() -> QueuedSpeechClip? {
        guard isActive, playingSpeechGeneration == nil, let committed = committedSpeechGeneration else {
            return nil
        }
        speechQueue.removeAll { $0.speechGeneration < committed }
        guard let idx = speechQueue.firstIndex(where: { $0.speechGeneration == committed }) else {
            return nil
        }
        let clip = speechQueue.remove(at: idx)
        playingSpeechGeneration = clip.speechGeneration
        return clip
    }

    private mutating func selectNextTrack(pickIndex: (Int) -> Int) -> String? {
        guard !currentTracks.isEmpty else { return nil }
        if remainingTracks.isEmpty {
            remainingTracks = currentTracks
        }
        let idx = max(0, min(remainingTracks.count - 1, pickIndex(remainingTracks.count)))
        return remainingTracks.remove(at: idx)
    }
}
