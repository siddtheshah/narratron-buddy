import AVFoundation
import Foundation
import Testing
@testable import NarratronKit

@Suite("MicrophoneSettingsAndTestAudio")
struct MicrophoneSettingsAndTestAudioTests {
    @Test("Sensitivity curve matches web canvas RMS threshold formula")
    func sensitivityCurveMatchesWeb() {
        #expect(abs(VoiceActivityDetector.threshold(forSensitivityPercent: 50) - 0.01) < 0.0001)
        #expect(abs(VoiceActivityDetector.threshold(forSensitivityPercent: 0) - 0.1) < 0.0001)
        #expect(abs(VoiceActivityDetector.threshold(forSensitivityPercent: 100) - 0.001) < 0.0001)
        // Clamping out-of-range inputs
        #expect(abs(VoiceActivityDetector.threshold(forSensitivityPercent: -25) - 0.1) < 0.0001)
        #expect(abs(VoiceActivityDetector.threshold(forSensitivityPercent: 150) - 0.001) < 0.0001)
        #expect(VoiceActivityDetector.sensitivityPercent(forNormalized: 0.72) == 72)
        #expect(VoiceActivityDetector.sensitivityPercent(forNormalized: -0.5) == 0)
        #expect(VoiceActivityDetector.sensitivityPercent(forNormalized: 1.5) == 100)
    }

    @MainActor
    @Test("MicrophoneSettingsStore persists preferences, syncs user sensitivity, and posts to backend")
    func settingsStorePersistenceAndSync() async throws {
        let suiteName = "MicrophoneSettingsStoreTests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let store = MicrophoneSettingsStore(userDefaults: defaults)
        #expect(store.pushToTalkEnabled == false)
        #expect(store.sensitivityPercent == 50)
        #expect(store.preferredInputUID == nil)

        store.pushToTalkEnabled = true
        store.sensitivityPercent = 75
        store.preferredInputUID = "BuiltInMic"

        let reloaded = MicrophoneSettingsStore(userDefaults: defaults)
        #expect(reloaded.pushToTalkEnabled == true)
        #expect(reloaded.sensitivityPercent == 75)
        #expect(reloaded.preferredInputUID == "BuiltInMic")

        reloaded.syncFromUser(AuthUser(id: 1, username: "orator", micSensitivity: 0.35))
        #expect(reloaded.sensitivityPercent == 35)

        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(
            environment: ServerEnvironment(baseURL: URL(string: "https://narratron.test")!),
            transport: transport,
            tokenStore: InMemoryTokenStore()
        )
        await client.setToken("tok_123")
        transport.handler = { req in
            let url = try #require(req.url)
            #expect(req.httpMethod == "POST")
            #expect(url.path == "/api/auth/mic-sensitivity")
            let bodyData = try #require(req.httpBody)
            let payload = try JSONDecoder().decode([String: Double].self, from: bodyData)
            #expect(abs((payload["mic_sensitivity"] ?? -1) - 0.35) < 0.0001)
            let responseBody = #"{"status":"ok","authenticated":true,"mic_sensitivity":0.35}"#
            let resp = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(responseBody.utf8), resp)
        }

        let sessionStore = NarratronSessionStore(apiClient: client, userDefaults: defaults)
        sessionStore.currentUser = AuthUser(id: 1, username: "orator", micSensitivity: 0.5)

        let synced = await reloaded.persistSensitivityToServer(apiClient: client, sessionStore: sessionStore)
        #expect(synced == true)
        #expect(sessionStore.currentUser?.micSensitivity == 0.35)
    }

    @Test("MicrophoneTestPCMBuffer resamples 48 kHz input and encodes a valid 16 kHz mono WAV")
    func testPCMBufferResamplesAndEncodesWAV() throws {
        let format = try #require(
            AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 1, interleaved: false)
        )
        let frameCount: AVAudioFrameCount = 4_800 // 100 ms at 48 kHz -> ~1,600 samples at 16 kHz
        let pcm = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frameCount))
        pcm.frameLength = frameCount
        let channel = try #require(pcm.floatChannelData?[0])
        for i in 0..<Int(frameCount) {
            channel[i] = 0.25 * sin(2 * .pi * 440 * Float(i) / 48_000)
        }

        let recorder = MicrophoneTestPCMBuffer()
        #expect(recorder.isEmpty)
        let reachedLimit = recorder.append(buffer: pcm)
        #expect(!reachedLimit)
        #expect(recorder.sampleCount >= 1_280 && recorder.sampleCount <= 1_700)
        #expect(recorder.durationSeconds > 0.075 && recorder.durationSeconds < 0.12)

        let wav = try #require(recorder.makeWAVData())
        #expect(wav.count == 44 + recorder.sampleCount * 2)
        #expect(String(decoding: wav[0..<4], as: UTF8.self) == "RIFF")
        #expect(String(decoding: wav[8..<12], as: UTF8.self) == "WAVE")
        #expect(String(decoding: wav[12..<16], as: UTF8.self) == "fmt ")
        #expect(String(decoding: wav[36..<40], as: UTF8.self) == "data")

        recorder.reset()
        #expect(recorder.isEmpty)
        #expect(recorder.makeWAVData() == nil)
    }
}
