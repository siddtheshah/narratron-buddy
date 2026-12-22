import Foundation
import Testing
@testable import NarratronKit

@Suite("VoiceActivityDetector")
struct VoiceActivityDetectorTests {
    @Test("Stays idle during silence and triggers start/end boundaries around speech")
    func detectsSpeechStartAndEnd() {
        var vad = VoiceActivityDetector(threshold: 0.01, silenceDuration: 1.2, minSpeechDuration: 0.25)

        // Quiet background stays idle
        #expect(vad.process(rms: 0.002, now: 0.0) == .idle)
        #expect(vad.process(rms: 0.009, now: 0.5) == .idle)
        #expect(!vad.isSpeaking)

        // Speech starts
        #expect(vad.process(rms: 0.05, now: 1.0) == .speechStarted)
        #expect(vad.isSpeaking)
        #expect(vad.process(rms: 0.04, now: 1.2) == .speaking)

        // Brief pause (< 1.2s) stays speaking
        #expect(vad.process(rms: 0.001, now: 1.5) == .speaking)
        #expect(vad.process(rms: 0.001, now: 2.6) == .speaking)

        // Silence reaches 1.2s (1.5 -> 2.7) and total speech >= 0.25s -> speechEnded
        #expect(vad.process(rms: 0.001, now: 2.7) == .speechEnded)
        #expect(!vad.isSpeaking)

        // Subsequent silence is idle again
        #expect(vad.process(rms: 0.001, now: 2.8) == .idle)
    }

    @Test("Resets silence timer when speech resumes mid-pause")
    func resetsSilenceTimerOnResumedSpeech() {
        var vad = VoiceActivityDetector(threshold: 0.01, silenceDuration: 1.2, minSpeechDuration: 0.25)

        #expect(vad.process(rms: 0.05, now: 0.0) == .speechStarted)
        #expect(vad.process(rms: 0.001, now: 0.5) == .speaking)
        #expect(vad.process(rms: 0.001, now: 1.5) == .speaking)
        // Resume speaking before 1.2s silence elapsed
        #expect(vad.process(rms: 0.03, now: 1.6) == .speaking)
        // New silence starts at 1.7
        #expect(vad.process(rms: 0.001, now: 1.7) == .speaking)
        #expect(vad.process(rms: 0.001, now: 2.8) == .speaking)
        #expect(vad.process(rms: 0.001, now: 2.95) == .speechEnded)
    }

    @Test("Finish ends active speech immediately and is a no-op when idle")
    func finishBehavior() {
        var vad = VoiceActivityDetector()
        #expect(vad.finish() == false)

        #expect(vad.process(rms: 0.05, now: 10.0) == .speechStarted)
        #expect(vad.finish() == true)
        #expect(!vad.isSpeaking)
        #expect(vad.finish() == false)
    }
}
