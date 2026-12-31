import AVFoundation
import Foundation
import NarratronKit
import Observation
import os

struct AudioInputOption: Identifiable, Equatable, Hashable, Sendable {
    let id: String
    let name: String
    let portType: AVAudioSession.Port
}

struct MicrophoneDiagnosticSnapshot: Equatable, Sendable {
    let permission: AVAudioApplication.recordPermission
    let isInputMuted: Bool
    let isInputAvailable: Bool
    let inputGain: Float
    let sessionCategory: String
    let sessionMode: String
    let sessionSampleRate: Double
    let ioBufferDurationMs: Double
    let activeInputRoute: String
    let activeOutputRoute: String
    let availableInputCount: Int
    let engineRunning: Bool
    let hardwareFormatSummary: String
    let callbackCount: Int
    let totalFramesCaptured: Int
    let resampledSampleCount: Int
    let currentRMS: Float
    let peakRMS: Float
    let lastError: String?

    var permissionLabel: String {
        switch permission {
        case .granted: return "Granted"
        case .denied: return "Denied"
        case .undetermined: return "Not Requested"
        @unknown default: return "Unknown"
        }
    }

    var formattedReport: String {
        """
        Permission: \(permissionLabel)
        App Input Muted: \(isInputMuted ? "YES" : "No")
        Input Available: \(isInputAvailable ? "Yes" : "No")
        Input Gain: \(String(format: "%.2f", inputGain))
        Category / Mode: \(sessionCategory) / \(sessionMode)
        Session Rate / IO: \(Int(sessionSampleRate)) Hz / \(String(format: "%.1f", ioBufferDurationMs)) ms
        Active Input: \(activeInputRoute)
        Active Output: \(activeOutputRoute)
        Available Inputs: \(availableInputCount)
        Engine Running: \(engineRunning ? "Yes" : "No")
        Hardware Format: \(hardwareFormatSummary)
        Callbacks: \(callbackCount)
        Frames Captured: \(totalFramesCaptured)
        16kHz Samples: \(resampledSampleCount)
        RMS (Current / Peak): \(String(format: "%.5f / %.5f", currentRMS, peakRMS))
        Last Error: \(lastError ?? "None")
        """
    }
}

/// Handles local 16 kHz PCM microphone test recording, live RMS metering,
/// available audio input enumeration, and local playback inside Input Settings.
@MainActor
@Observable
final class MicrophoneTester {
    private(set) var availableInputs: [AudioInputOption] = []
    private(set) var activeInputName: String = "iPhone Microphone"
    private(set) var isRecording = false
    private(set) var isPlaying = false
    private(set) var hasRecording = false
    private(set) var recordingElapsed: TimeInterval = 0
    private(set) var rawRMS: Float = 0
    private(set) var statusMessage = "Record with pauses to test what the agent will hear."
    private(set) var deviceHint = "Your selection is used when you connect."
    private(set) var diagnostics = MicrophoneDiagnosticSnapshot(
        permission: AVAudioApplication.shared.recordPermission,
        isInputMuted: AVAudioApplication.shared.isInputMuted,
        isInputAvailable: AVAudioSession.sharedInstance().isInputAvailable,
        inputGain: AVAudioSession.sharedInstance().inputGain,
        sessionCategory: AVAudioSession.sharedInstance().category.rawValue,
        sessionMode: AVAudioSession.sharedInstance().mode.rawValue,
        sessionSampleRate: AVAudioSession.sharedInstance().sampleRate,
        ioBufferDurationMs: AVAudioSession.sharedInstance().ioBufferDuration * 1000,
        activeInputRoute: "None",
        activeOutputRoute: "None",
        availableInputCount: 0,
        engineRunning: false,
        hardwareFormatSummary: "Not started",
        callbackCount: 0,
        totalFramesCaptured: 0,
        resampledSampleCount: 0,
        currentRMS: 0,
        peakRMS: 0,
        lastError: nil
    )

    private var audioEngine: AVAudioEngine?
    private var audioPlayer: AVAudioPlayer?
    private var playerDelegate: PlayerDelegate?
    private var ownsAudioSession = false
    private var isStartingRecording = false
    private var activeRecordingID: UUID?
    private var lastHardwareFormatSummary = "Not started"
    private var lastErrorMessage: String?
    private let pcmBuffer = MicrophoneTestPCMBuffer()
    private let captureQueue = DispatchQueue(label: "app.narratron.mic.tester", qos: .userInteractive)

    private struct MeterState: Sendable {
        var recordingID: UUID?
        var lastMeterUpdateTime: TimeInterval = 0
        var callbackCount: Int = 0
        var totalFramesCaptured: Int = 0
        var peakRMS: Float = 0
    }

    private struct SendablePCMBuffer: @unchecked Sendable {
        let buffer: AVAudioPCMBuffer
    }

    private let meterState = OSAllocatedUnfairLock(initialState: MeterState())
    @ObservationIgnored private nonisolated(unsafe) var routeObserver: NSObjectProtocol?

    init() {
        routeObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.syncRouteSnapshot()
            }
        }
        syncRouteSnapshot()
    }

    deinit {
        if let routeObserver {
            NotificationCenter.default.removeObserver(routeObserver)
        }
    }

    /// Maps an RMS value onto `0...1` using a logarithmic curve matching the
    /// sensitivity threshold range (`0.001` at 100% to `0.1` at 0%).
    static func meterPosition(forRMS rms: Float) -> Double {
        let minRMS: Double = 0.0005
        let maxRMS: Double = 0.25
        let clamped = max(minRMS, min(maxRMS, Double(rms)))
        let minLog = log10(minRMS)
        let maxLog = log10(maxRMS)
        return (log10(clamped) - minLog) / (maxLog - minLog)
    }

    var meterLevel: Double {
        isRecording ? Self.meterPosition(forRMS: rawRMS) : 0
    }

    func isVoiceDetected(threshold: Float) -> Bool {
        isRecording && rawRMS >= threshold
    }

    func refreshAvailableInputs(requestPermission: Bool, liveSessionActive: Bool) async {
        if requestPermission {
            let granted = await requestRecordPermission()
            if !granted {
                deviceHint = "Microphone permission denied. Enable Microphone access in Settings."
                return
            }
        }

        let session = AVAudioSession.sharedInstance()
        let previousCategory = session.category
        let previousMode = session.mode
        let previousOptions = session.categoryOptions
        var temporarilyConfigured = false

        if (session.availableInputs ?? []).isEmpty && !liveSessionActive && !isRecording && !isPlaying {
            do {
                try session.setCategory(
                    .playAndRecord,
                    mode: .videoChat,
                    options: [.narratronBluetoothHFP, .allowBluetoothA2DP, .allowAirPlay, .defaultToSpeaker]
                )
                temporarilyConfigured = true
            } catch {
                deviceHint = "Unable to list microphones. Check iOS microphone permissions."
                return
            }
        }

        syncRouteSnapshot()

        if temporarilyConfigured && !ownsAudioSession && !isRecording && !isPlaying {
            try? session.setCategory(previousCategory, mode: previousMode, options: previousOptions)
        }

        if availableInputs.isEmpty {
            deviceHint = "Refresh and allow microphone access to identify devices."
        } else {
            deviceHint = "Your selection is used when you connect."
        }
    }

    func toggleRecording(preferredInputUID: String?, liveSessionActive: Bool) async {
        if isStartingRecording { return }
        if isRecording {
            stopRecording()
            return
        }
        if liveSessionActive {
            statusMessage = "Disconnect the live microphone before running a local mic test."
            return
        }

        stopPlayback(updateStatus: false)
        isStartingRecording = true
        defer { isStartingRecording = false }

        let granted = await requestRecordPermission()
        guard granted else {
            statusMessage = "Microphone permission denied. Enable Microphone access in Settings."
            return
        }

        pcmBuffer.reset()
        hasRecording = false
        recordingElapsed = 0
        rawRMS = 0
        lastErrorMessage = nil

        do {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(
                .playAndRecord,
                mode: .default,
                options: [.narratronBluetoothHFP, .defaultToSpeaker]
            )
            try session.setPreferredSampleRate(MicrophoneTestPCMBuffer.sampleRate)
            try session.setPreferredIOBufferDuration(0.020)
            if let uid = preferredInputUID,
               let port = session.availableInputs?.first(where: { $0.uid == uid }) {
                try? session.setPreferredInput(port)
            } else {
                try? session.setPreferredInput(nil)
            }
            try session.setActive(true, options: [])
            try? AVAudioApplication.shared.setInputMuted(false)
            ownsAudioSession = true
            syncRouteSnapshot()

            let engine = AVAudioEngine()
            let inputNode = engine.inputNode
            let hwFormat = inputNode.outputFormat(forBus: 0)
            lastHardwareFormatSummary = Self.describeFormat(hwFormat)
            guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0 else {
                throw NSError(
                    domain: "NarratronMicTest",
                    code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "Audio input hardware is unavailable."]
                )
            }

            let recordingID = UUID()
            activeRecordingID = recordingID
            meterState.withLock {
                $0.recordingID = recordingID
                $0.lastMeterUpdateTime = 0
                $0.callbackCount = 0
                $0.totalFramesCaptured = 0
                $0.peakRMS = 0
            }

            let bufferStore = pcmBuffer
            Self.installInputTap(on: inputNode, captureQueue: captureQueue) { [weak self] buffer in
                self?.processTestBuffer(buffer, recordingID: recordingID, bufferStore: bufferStore)
            }
            self.audioEngine = engine
            engine.prepare()
            try engine.start()

            isRecording = true
            statusMessage = "Recording from \(activeInputName)… speak now (up to 10 seconds)."
            refreshDiagnostics()
        } catch {
            lastErrorMessage = error.localizedDescription
            teardownRecordingEngine()
            releaseAudioSessionIfOwned()
            statusMessage = "Could not start microphone test: \(error.localizedDescription)"
            refreshDiagnostics()
        }
    }

    func stopRecording(message: String = "Recording ready. Play it back to verify your microphone.") {
        guard isRecording || audioEngine != nil else { return }
        activeRecordingID = nil
        meterState.withLock { $0.recordingID = nil }
        teardownRecordingEngine()
        releaseAudioSessionIfOwned()
        isRecording = false
        rawRMS = 0
        recordingElapsed = pcmBuffer.durationSeconds
        hasRecording = !pcmBuffer.isEmpty
        statusMessage = hasRecording
            ? message
            : "No audio was captured. Check iOS microphone permission and try again."
        refreshDiagnostics()
    }

    func togglePlayback(liveSessionActive: Bool) {
        if isPlaying {
            stopPlayback(updateStatus: true)
            return
        }
        guard !isRecording else { return }
        if liveSessionActive {
            statusMessage = "Disconnect the live microphone before playing back a mic test."
            return
        }
        guard let wavData = pcmBuffer.makeWAVData() else {
            hasRecording = false
            statusMessage = "No audio was captured. Record a test first."
            return
        }

        do {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.playback, mode: .default, options: [])
            try session.setActive(true, options: [])
            ownsAudioSession = true

            let player = try AVAudioPlayer(data: wavData)
            let delegate = PlayerDelegate { [weak self] in
                Task { @MainActor [weak self] in
                    self?.handlePlaybackFinished()
                }
            }
            player.delegate = delegate
            player.prepareToPlay()
            guard player.play() else {
                throw NSError(
                    domain: "NarratronMicTest",
                    code: 2,
                    userInfo: [NSLocalizedDescriptionKey: "Could not start playback."]
                )
            }
            self.audioPlayer = player
            self.playerDelegate = delegate
            self.isPlaying = true
            self.statusMessage = "Playing your 16 kHz PCM microphone test…"
        } catch {
            stopPlayback(updateStatus: false)
            statusMessage = "Could not play microphone test: \(error.localizedDescription)"
        }
    }

    func stopPlayback(updateStatus: Bool = true) {
        audioPlayer?.stop()
        audioPlayer = nil
        playerDelegate = nil
        let wasPlaying = isPlaying
        isPlaying = false
        releaseAudioSessionIfOwned()
        if updateStatus && wasPlaying {
            statusMessage = "Playback stopped. Play it back again or record a new test."
        }
    }

    func stopAll() {
        if isRecording || audioEngine != nil {
            activeRecordingID = nil
            meterState.withLock { $0.recordingID = nil }
            teardownRecordingEngine()
            isRecording = false
            rawRMS = 0
            hasRecording = !pcmBuffer.isEmpty
        }
        if isPlaying || audioPlayer != nil {
            audioPlayer?.stop()
            audioPlayer = nil
            playerDelegate = nil
            isPlaying = false
        }
        releaseAudioSessionIfOwned()
    }

    private func handlePlaybackFinished() {
        audioPlayer = nil
        playerDelegate = nil
        isPlaying = false
        releaseAudioSessionIfOwned()
        statusMessage = "Playback finished. If you heard yourself clearly, your mic and PCM path are working."
    }

    private func teardownRecordingEngine() {
        if let engine = audioEngine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            audioEngine = nil
        }
    }

    private func releaseAudioSessionIfOwned() {
        guard ownsAudioSession else { return }
        ownsAudioSession = false
        let session = AVAudioSession.sharedInstance()
        try? session.setActive(false, options: .notifyOthersOnDeactivation)
        try? session.setCategory(.soloAmbient, mode: .default)
    }

    func requestPermissionOnly() async {
        let granted = await requestRecordPermission()
        if !granted {
            lastErrorMessage = "Microphone permission denied."
        } else {
            lastErrorMessage = nil
        }
        refreshDiagnostics()
    }

    func unmuteInput() {
        do {
            try AVAudioApplication.shared.setInputMuted(false)
            lastErrorMessage = nil
        } catch {
            lastErrorMessage = error.localizedDescription
        }
        refreshDiagnostics()
    }

    func refreshDiagnostics() {
        let session = AVAudioSession.sharedInstance()
        let stats = meterState.withLock { ($0.callbackCount, $0.totalFramesCaptured, $0.peakRMS) }
        let inputRoute = session.currentRoute.inputs.first.map {
            "\($0.portName) (\($0.portType.rawValue))"
        } ?? "None"
        let outputRoute = session.currentRoute.outputs.first.map {
            "\($0.portName) (\($0.portType.rawValue))"
        } ?? "None"

        diagnostics = MicrophoneDiagnosticSnapshot(
            permission: AVAudioApplication.shared.recordPermission,
            isInputMuted: AVAudioApplication.shared.isInputMuted,
            isInputAvailable: session.isInputAvailable,
            inputGain: session.inputGain,
            sessionCategory: Self.shortAudioConstant(session.category.rawValue),
            sessionMode: Self.shortAudioConstant(session.mode.rawValue),
            sessionSampleRate: session.sampleRate,
            ioBufferDurationMs: session.ioBufferDuration * 1000.0,
            activeInputRoute: inputRoute,
            activeOutputRoute: outputRoute,
            availableInputCount: session.availableInputs?.count ?? 0,
            engineRunning: audioEngine?.isRunning ?? false,
            hardwareFormatSummary: lastHardwareFormatSummary,
            callbackCount: stats.0,
            totalFramesCaptured: stats.1,
            resampledSampleCount: pcmBuffer.sampleCount,
            currentRMS: rawRMS,
            peakRMS: stats.2,
            lastError: lastErrorMessage
        )
    }

    private static func shortAudioConstant(_ raw: String) -> String {
        raw
            .replacingOccurrences(of: "AVAudioSessionCategory", with: "")
            .replacingOccurrences(of: "AVAudioSessionMode", with: "")
    }

    private static func describeFormat(_ format: AVAudioFormat) -> String {
        let kind: String
        switch format.commonFormat {
        case .pcmFormatFloat32: kind = "float32"
        case .pcmFormatFloat64: kind = "float64"
        case .pcmFormatInt16: kind = "int16"
        case .pcmFormatInt32: kind = "int32"
        case .otherFormat: kind = "other"
        @unknown default: kind = "unknown"
        }
        let layout = format.isInterleaved ? "interleaved" : "non-interleaved"
        return "\(Int(format.sampleRate)) Hz · \(format.channelCount) ch · \(kind) (\(layout))"
    }

    private func syncRouteSnapshot() {
        let session = AVAudioSession.sharedInstance()
        let ports = session.availableInputs ?? []
        availableInputs = ports.map {
            AudioInputOption(id: $0.uid, name: $0.portName, portType: $0.portType)
        }
        if let current = session.currentRoute.inputs.first {
            activeInputName = current.portName
        } else if let first = ports.first {
            activeInputName = first.portName
        } else {
            activeInputName = "iPhone Microphone"
        }
        refreshDiagnostics()
    }

    private nonisolated func requestRecordPermission() async -> Bool {
        switch AVAudioApplication.shared.recordPermission {
        case .granted:
            return true
        case .denied:
            return false
        case .undetermined:
            return await AVAudioApplication.requestRecordPermission()
        @unknown default:
            return await AVAudioApplication.requestRecordPermission()
        }
    }

    private nonisolated static func installInputTap(
        on inputNode: AVAudioInputNode,
        captureQueue: DispatchQueue,
        onBuffer: @escaping @Sendable (AVAudioPCMBuffer) -> Void
    ) {
        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: nil) { buffer, _ in
            guard buffer.frameLength > 0 else { return }
            guard let copy = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: buffer.frameLength) else {
                return
            }
            copy.frameLength = buffer.frameLength
            let srcList = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: buffer.audioBufferList))
            let dstList = UnsafeMutableAudioBufferListPointer(copy.mutableAudioBufferList)
            let count = min(srcList.count, dstList.count)
            for i in 0..<count {
                if let src = srcList[i].mData, let dst = dstList[i].mData {
                    let bytes = min(Int(srcList[i].mDataByteSize), Int(dstList[i].mDataByteSize))
                    memcpy(dst, src, bytes)
                    dstList[i].mDataByteSize = UInt32(bytes)
                }
            }
            let sendable = SendablePCMBuffer(buffer: copy)
            captureQueue.async {
                onBuffer(sendable.buffer)
            }
        }
    }

    private nonisolated func processTestBuffer(
        _ buffer: AVAudioPCMBuffer,
        recordingID: UUID,
        bufferStore: MicrophoneTestPCMBuffer
    ) {
        let rms = OpusStreamEncoder.rmsLevel(of: buffer)
        let frames = Int(buffer.frameLength)
        let now = ProcessInfo.processInfo.systemUptime
        let shouldContinue = meterState.withLock { state -> (Bool, Bool) in
            guard state.recordingID == recordingID else { return (false, false) }
            state.callbackCount += 1
            state.totalFramesCaptured += frames
            if rms > state.peakRMS {
                state.peakRMS = rms
            }
            let shouldUpdate = (now - state.lastMeterUpdateTime) >= 0.05
            if shouldUpdate {
                state.lastMeterUpdateTime = now
            }
            return (true, shouldUpdate)
        }
        guard shouldContinue.0 else { return }

        let reachedLimit = bufferStore.append(buffer: buffer)
        let elapsed = bufferStore.durationSeconds

        if reachedLimit {
            Task { @MainActor [weak self] in
                guard let self, self.activeRecordingID == recordingID else { return }
                self.recordingElapsed = elapsed
                self.stopRecording(message: "10-second recording ready. Play it back to verify your microphone.")
            }
            return
        }

        if shouldContinue.1 {
            Task { @MainActor [weak self] in
                guard let self, self.activeRecordingID == recordingID else { return }
                self.rawRMS = rms
                self.recordingElapsed = elapsed
                self.refreshDiagnostics()
            }
        }
    }
}

private final class PlayerDelegate: NSObject, AVAudioPlayerDelegate {
    private let onFinish: () -> Void

    init(onFinish: @escaping () -> Void) {
        self.onFinish = onFinish
    }

    func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        onFinish()
    }
}
