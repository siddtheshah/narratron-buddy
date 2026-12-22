import Foundation

public enum VoiceActivityDecision: Equatable, Sendable {
    /// Silence while idle: skip encoding and transmission.
    case idle
    /// Speech onset: emit `activity_start` before sending this buffer's audio.
    case speechStarted
    /// Active speech (or brief pause below silence timeout): send this buffer's audio.
    case speaking
    /// Trailing silence exceeded timeout after minimum speech duration:
    /// send this buffer's audio, flush the encoder, and emit `activity_end`.
    case speechEnded
}

/// RMS voice activity detector matching the web client's speech-boundary semantics
/// (`DEFAULT_VAD_THRESHOLD = 0.01`, `DEFAULT_SILENCE_MS = 1200`, `DEFAULT_MIN_SPEECH_MS = 250`).
public struct VoiceActivityDetector: Sendable {
    public static let defaultThreshold: Float = 0.01
    public static let defaultSilenceDuration: TimeInterval = 1.2
    public static let defaultMinSpeechDuration: TimeInterval = 0.25

    public var threshold: Float
    public let silenceDuration: TimeInterval
    public let minSpeechDuration: TimeInterval

    /// Matches the web client's sensitivity-to-threshold curve:
    /// `0.01 * pow(10, (0.5 - s) * 2)` where `s = percent / 100`.
    /// 50% -> 0.01, 0% -> 0.1 (strict noise), 100% -> 0.001 (whisper).
    public static func threshold(forSensitivityPercent percent: Int) -> Float {
        let clamped = max(0, min(100, percent))
        let normalized = Double(clamped) / 100.0
        return Float(Double(defaultThreshold) * pow(10.0, (0.5 - normalized) * 2.0))
    }

    public static func sensitivityPercent(forNormalized value: Double) -> Int {
        let clamped = max(0.0, min(1.0, value))
        return Int((clamped * 100.0).rounded())
    }

    public private(set) var isSpeaking: Bool = false
    private var speechStartTime: TimeInterval?
    private var silenceStartTime: TimeInterval?

    public init(
        threshold: Float = VoiceActivityDetector.defaultThreshold,
        silenceDuration: TimeInterval = VoiceActivityDetector.defaultSilenceDuration,
        minSpeechDuration: TimeInterval = VoiceActivityDetector.defaultMinSpeechDuration
    ) {
        self.threshold = threshold
        self.silenceDuration = silenceDuration
        self.minSpeechDuration = minSpeechDuration
    }

    public mutating func process(rms: Float, now: TimeInterval) -> VoiceActivityDecision {
        if rms >= threshold {
            silenceStartTime = nil
            if !isSpeaking {
                isSpeaking = true
                speechStartTime = now
                return .speechStarted
            }
            return .speaking
        }

        guard isSpeaking else { return .idle }

        if silenceStartTime == nil {
            silenceStartTime = now
        }

        if let speechStart = speechStartTime,
           let silenceStart = silenceStartTime,
           now - speechStart >= minSpeechDuration,
           now - silenceStart >= silenceDuration {
            reset()
            return .speechEnded
        }

        return .speaking
    }

    /// Ends an active speech segment immediately (e.g. on push-to-talk release or mute).
    /// Returns `true` if speech was active and the caller should flush and send `activity_end`.
    @discardableResult
    public mutating func finish() -> Bool {
        let wasSpeaking = isSpeaking
        reset()
        return wasSpeaking
    }

    public mutating func reset() {
        isSpeaking = false
        speechStartTime = nil
        silenceStartTime = nil
    }
}
