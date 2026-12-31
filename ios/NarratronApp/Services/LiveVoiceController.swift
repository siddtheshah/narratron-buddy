import AVFoundation
import Foundation
import NarratronKit
import Observation
import os
import UIKit

public enum VoiceSessionMode: String, Sendable {
    case inactive
    case armedMuted
    case transmitting
}

/// Manages live 16 kHz Opus voice streaming to `/ws/{theater_id}/agent` with:
/// - Background/screen-locked voice persistence (`UIBackgroundModes: audio` + armed input mute)
/// - AirPods / headset hardware mute button (`AVAudioApplication.setInputMuteStateChangeHandler`)
/// - Interruption (phone call / Siri) and route-change recovery
/// - Tactile Core Haptics feedback and live RMS VU meter
@MainActor
@Observable
public final class LiveVoiceController {
    public private(set) var mode: VoiceSessionMode = .inactive
    public private(set) var inputLevel: Float = 0
    public private(set) var isBackgroundVoiceArmed: Bool = false
    public private(set) var activeRouteDescription: String = "iPhone Microphone"
    public private(set) var statusError: String?

    public var isTransmitting: Bool { mode == .transmitting }
    public var isSessionOpen: Bool { mode != .inactive }
    public var hasAIDataSharingConsent: Bool { aiConsentStore?.hasConsent == true }

    public var onToast: ((String, RemoteToast.Kind) -> Void)?
    public var onStateChanged: ((VoiceSessionMode) -> Void)?
    public var canStartVoice: (() -> Bool)?
    public var onAIDataSharingConsentRequired: ((AIDataSharingAction) -> Void)?

    private let agentSocket = AgentLiveSocketClient()
    private let externalDisplay: ExternalDisplayManager
    private var aiConsentStore: AIDataSharingConsentStore?
    private var consentRevocationObserverID: UUID?
    private var audioEngine: AVAudioEngine?
    private var sinkNode: AVAudioSinkNode?
    private var opusEncoder: OpusStreamEncoder?
    private var activeTheaterID: String?
    private var activeEnvironment: ServerEnvironment = .production
    private var activeToken: String?
    private var preferredInputUID: String?
    private struct CaptureState: Sendable {
        var captureID: UUID?
        var isInputMuted = false
        var lastLevelUpdateTime: TimeInterval = 0
        var vad = VoiceActivityDetector()
    }

    private struct SendablePCMBuffer: @unchecked Sendable {
        let buffer: AVAudioPCMBuffer
    }

    private var pendingStart: UUID?
    private var preparingToTransmit = false
    private var ownsAudioSession = false
    private var shouldKeepSocketWarm = false
    private var reconnectTask: Task<Void, Never>?
    private let captureQueue = DispatchQueue(label: "app.narratron.voice.capture", qos: .userInteractive)
    private let captureState = OSAllocatedUnfairLock(initialState: CaptureState())
    private let impactMedium = UIImpactFeedbackGenerator(style: .medium)
    private let impactLight = UIImpactFeedbackGenerator(style: .light)

    @ObservationIgnored private nonisolated(unsafe) var interruptionObserver: NSObjectProtocol?
    @ObservationIgnored private nonisolated(unsafe) var routeObserver: NSObjectProtocol?
    @ObservationIgnored private nonisolated(unsafe) var muteStateObserver: NSObjectProtocol?

    public init(externalDisplay: ExternalDisplayManager) {
        self.externalDisplay = externalDisplay
        registerAudioSessionNotifications()
        registerAirPodsMuteGestureHandler()
    }

    deinit {
        if let interruptionObserver {
            NotificationCenter.default.removeObserver(interruptionObserver)
        }
        if let routeObserver {
            NotificationCenter.default.removeObserver(routeObserver)
        }
        if let muteStateObserver {
            NotificationCenter.default.removeObserver(muteStateObserver)
        }
    }

    public func updateExternalStageAudioCategory() {
        guard !ownsAudioSession else { return }

        let session = AVAudioSession.sharedInstance()
        // Another workspace can still own the microphone session.
        guard session.category != .playAndRecord else { return }
        let category: AVAudioSession.Category = externalDisplay.isPresentingStage ? .playback : .soloAmbient
        guard session.category != category else { return }
        do {
            try session.setCategory(category, mode: .default, options: category == .playback ? .mixWithOthers : [])
        } catch {
            Logger().error("Could not configure external stage audio: \(error.localizedDescription)")
        }
    }

    public func configure(
        theaterID: String,
        environment: ServerEnvironment,
        bearerToken: String?,
        aiConsentStore: AIDataSharingConsentStore? = nil
    ) {
        clearConsentObserver()
        self.activeTheaterID = theaterID
        self.activeEnvironment = environment
        self.activeToken = bearerToken
        self.aiConsentStore = aiConsentStore
        if let aiConsentStore {
            consentRevocationObserverID = aiConsentStore.addRevocationObserver { [weak self] in
                self?.endVoiceSession(reason: "ai_consent_revoked")
            }
        }
    }

    public func clearConsentObserver() {
        if let observerID = consentRevocationObserverID {
            aiConsentStore?.removeRevocationObserver(observerID)
            consentRevocationObserverID = nil
        }
    }

    public func applyMicrophoneSettings(vadThreshold: Float, preferredInputUID: String?) {
        self.preferredInputUID = preferredInputUID
        captureState.withLock { $0.vad.threshold = vadThreshold }
        if ownsAudioSession {
            applyPreferredInput(to: AVAudioSession.sharedInstance())
            updateActiveRouteDescription()
        }
    }

    private func applyPreferredInput(to session: AVAudioSession) {
        if let uid = preferredInputUID,
           let port = session.availableInputs?.first(where: { $0.uid == uid }) {
            try? session.setPreferredInput(port)
        } else {
            try? session.setPreferredInput(nil)
        }
    }

    /// Keeps `/ws/{theater_id}/agent` connected while the live agent is running so
    /// pressing the mic avoids per-utterance TCP/TLS/WebSocket handshake latency.
    public func syncWarmAgentConnection(shouldStayWarm: Bool) {
        shouldKeepSocketWarm = shouldStayWarm
        if shouldStayWarm {
            guard hasAIDataSharingConsent, canStartVoice?() == true else { return }
            ensureAgentSocketConnected()
        } else {
            reconnectTask?.cancel()
            reconnectTask = nil
            if mode == .inactive && pendingStart == nil && !isBackgroundVoiceArmed {
                agentSocket.disconnect()
            }
        }
    }

    private func ensureAgentSocketConnected() {
        guard hasAIDataSharingConsent, let theaterID = activeTheaterID else { return }
        guard !agentSocket.hasActiveConnection else { return }
        reconnectTask?.cancel()
        reconnectTask = nil
        agentSocket.connect(environment: activeEnvironment, theaterID: theaterID, bearerToken: activeToken) { [weak self] event in
            self?.handleAgentSocketEvent(event)
        }
    }

    private func scheduleWarmReconnect() {
        guard shouldKeepSocketWarm, hasAIDataSharingConsent, canStartVoice?() == true else { return }
        guard reconnectTask == nil else { return }
        reconnectTask = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(2))
            guard !Task.isCancelled, let self else { return }
            self.reconnectTask = nil
            guard self.shouldKeepSocketWarm, self.hasAIDataSharingConsent, self.canStartVoice?() == true else { return }
            self.ensureAgentSocketConnected()
        }
    }

    private func requireAIDataSharingConsent(for action: AIDataSharingAction) -> Bool {
        guard hasAIDataSharingConsent else {
            if let handler = onAIDataSharingConsentRequired {
                handler(action)
            } else {
                onToast?("Allow third-party AI data sharing before using live voice.", .error)
            }
            return false
        }
        return true
    }

    public func toggleMicrophone(reason: String = "user_toggle") async {
        if isTransmitting || preparingToTransmit {
            await stopTransmitting(reason: reason)
        } else {
            await startTransmitting(reason: reason)
        }
    }

    /// Arms or disarms continuous background voice so the user can minimize Narratron or lock the
    /// screen while keeping the WebSocket + audio unit alive and toggling speech via AirPods,
    /// Action Button, Lock Screen Live Activity, or Control Center.
    public func setBackgroundVoiceArmed(_ armed: Bool) async {
        guard armed != isBackgroundVoiceArmed else { return }
        if !armed {
            isBackgroundVoiceArmed = false
            if mode != .transmitting {
                endVoiceSession(reason: "background_disarmed")
            }
            return
        }
        guard pendingStart == nil, canStartVoice?() == true else { return }
        guard requireAIDataSharingConsent(for: .backgroundVoice) else { return }
        isBackgroundVoiceArmed = true
        if mode == .inactive, await openVoiceSession(startMuted: true) {
            mode = .armedMuted
            onStateChanged?(mode)
            onToast?("Background voice armed. You can minimize the app and toggle mic via AirPods, Action Button, or Lock Screen.", .info)
        }
    }

    public func startTransmitting(reason: String = "ios_mic") async {
        guard mode != .transmitting, pendingStart == nil, canStartVoice?() == true else { return }
        guard requireAIDataSharingConsent(for: .liveVoice) else { return }
        statusError = nil

        if mode == .inactive {
            guard await openVoiceSession(startMuted: false) else { return }
        } else {
            ensureAgentSocketConnected()
            do {
                if audioEngine?.isRunning == false {
                    try AVAudioSession.sharedInstance().setActive(true)
                    try audioEngine?.start()
                }
                try AVAudioApplication.shared.setInputMuted(false)
                captureState.withLock { $0.isInputMuted = false }
            } catch {
                failVoiceSession(error)
                return
            }
        }
        mode = .transmitting
        captureState.withLock {
            $0.vad.reset()
            $0.isInputMuted = false
            $0.lastLevelUpdateTime = 0
            $0.captureID = UUID()
        }
        impactMedium.impactOccurred()
        onStateChanged?(mode)
    }

    public func stopTransmitting(reason: String = "user_stop") async {
        if preparingToTransmit {
            pendingStart = nil
            preparingToTransmit = false
            if !shouldKeepSocketWarm {
                endVoiceSession(reason: reason)
            }
            return
        }
        guard mode == .transmitting else { return }
        impactLight.impactOccurred()

        if isBackgroundVoiceArmed {
            _ = finishTransmission(reason: reason)
            do {
                try AVAudioApplication.shared.setInputMuted(true)
                captureState.withLock { $0.isInputMuted = true }
                mode = .armedMuted
                onStateChanged?(mode)
            } catch {
                mode = .armedMuted
                failVoiceSession(error)
            }
        } else if shouldKeepSocketWarm {
            _ = finishTransmission(reason: reason)
            mode = .inactive
            teardownAudioEngine()
            onStateChanged?(mode)
        } else {
            endVoiceSession(reason: reason)
        }
    }

    public func endVoiceSession(reason: String = "session_ended") {
        reconnectTask?.cancel()
        reconnectTask = nil
        let hadConnection = agentSocket.hasActiveConnection
        guard pendingStart != nil || mode != .inactive || isBackgroundVoiceArmed || ownsAudioSession || hadConnection else { return }
        let wasTransmitting = mode == .transmitting
        let finishedSpeech = wasTransmitting ? finishTransmission(reason: reason) : false
        pendingStart = nil
        preparingToTransmit = false
        isBackgroundVoiceArmed = false
        mode = .inactive
        teardownAudioEngine()
        agentSocket.disconnect(finishSending: finishedSpeech)
        onStateChanged?(mode)
    }

    private func finishTransmission(reason: String) -> Bool {
        let wasSpeaking = captureState.withLock { state -> Bool in
            state.captureID = nil
            return state.vad.finish()
        }
        if wasSpeaking {
            if let packets = try? opusEncoder?.flush() {
                for packet in packets { agentSocket.sendOpusPacket(packet) }
            }
            agentSocket.sendActivityEnd(reason: reason)
        }
        opusEncoder?.reset()
        inputLevel = 0
        return wasSpeaking
    }

    private func failVoiceSession(_ error: Error) {
        endVoiceSession(reason: "audio_failed")
        statusError = error.localizedDescription
        onToast?(error.localizedDescription, .error)
    }

    public func sendScreenFrame(jpegData: Data) {
        guard hasAIDataSharingConsent, agentSocket.isConnected else { return }
        agentSocket.sendImageFrame(jpegData: jpegData)
    }

    // MARK: - Audio Engine & Session Setup

    private nonisolated func requestRecordPermission() async -> Bool {
        await AVAudioApplication.requestRecordPermission()
    }

    private func openVoiceSession(startMuted: Bool) async -> Bool {
        guard hasAIDataSharingConsent else {
            isBackgroundVoiceArmed = false
            return false
        }
        let granted: Bool
        switch AVAudioApplication.shared.recordPermission {
        case .granted:
            granted = true
        case .denied:
            granted = false
        case .undetermined:
            let start = UUID()
            pendingStart = start
            preparingToTransmit = !startMuted
            let result = await requestRecordPermission()
            guard pendingStart == start else { return false }
            pendingStart = nil
            preparingToTransmit = false
            granted = result
        @unknown default:
            granted = await requestRecordPermission()
        }
        guard !Task.isCancelled, hasAIDataSharingConsent, canStartVoice?() == true, let theaterID = activeTheaterID else {
            isBackgroundVoiceArmed = false
            return false
        }
        do {
            guard granted else {
                throw NSError(
                    domain: "NarratronVoice",
                    code: 1,
                    userInfo: [NSLocalizedDescriptionKey: "Microphone permission denied. Enable Microphone access in Settings."]
                )
            }
            try startEngineAndSocket(theaterID: theaterID, startMuted: startMuted)
            return true
        } catch {
            failVoiceSession(error)
            return false
        }
    }

    private func startEngineAndSocket(theaterID: String, startMuted: Bool) throws {
        let audioSession = AVAudioSession.sharedInstance()
        // Video chat retains mirrored AirPlay while the microphone is in use.
        try audioSession.setCategory(
            .playAndRecord,
            mode: .videoChat,
            options: [.narratronBluetoothHFP, .allowBluetoothA2DP, .allowAirPlay, .mixWithOthers]
        )
        try audioSession.setPreferredSampleRate(16_000)
        try audioSession.setPreferredIOBufferDuration(0.020)
        applyPreferredInput(to: audioSession)
        try audioSession.setActive(true, options: [])
        ownsAudioSession = true
        try AVAudioApplication.shared.setInputMuted(startMuted)
        captureState.withLock { $0.isInputMuted = startMuted }
        updateActiveRouteDescription()

        let encoder = try OpusStreamEncoder()
        self.opusEncoder = encoder

        let engine = AVAudioEngine()
        let inputNode = engine.inputNode
        let hwFormat = inputNode.outputFormat(forBus: 0)
        guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0 else {
            throw NSError(
                domain: "NarratronVoice",
                code: 3,
                userInfo: [NSLocalizedDescriptionKey: "Audio input hardware is unavailable."]
            )
        }

        // Use AVAudioSinkNode instead of installTap so buffers arrive at the hardware
        // IO cadence (~20ms) rather than installTap's ~100-400ms internal buffering.
        // Build the sink in a nonisolated helper so Swift 6 does not bind the real-time
        // CoreAudio receiver block to @MainActor (which traps on the audio IO thread).
        let sink = Self.makeSinkNode(
            format: hwFormat,
            captureQueue: captureQueue
        ) { [weak self] buffer in
            self?.processCapturedBuffer(buffer, encoder: encoder)
        }
        engine.attach(sink)
        engine.connect(inputNode, to: sink, format: hwFormat)
        self.sinkNode = sink

        self.audioEngine = engine
        engine.prepare()
        try engine.start()
        ensureAgentSocketConnected()
    }

    private nonisolated static func makeSinkNode(
        format: AVAudioFormat,
        captureQueue: DispatchQueue,
        onBuffer: @escaping @Sendable (AVAudioPCMBuffer) -> Void
    ) -> AVAudioSinkNode {
        AVAudioSinkNode { _, frameCount, audioBufferList in
            guard frameCount > 0 else { return noErr }
            guard let copy = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frameCount) else {
                return noErr
            }
            copy.frameLength = frameCount
            let srcList = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: audioBufferList))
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
            return noErr
        }
    }

    private nonisolated func processCapturedBuffer(_ buffer: AVAudioPCMBuffer, encoder: OpusStreamEncoder) {
        let rawRMS = OpusStreamEncoder.rmsLevel(of: buffer)
        let now = ProcessInfo.processInfo.systemUptime
        let transition = captureState.withLock { state -> (UUID, VoiceActivityDecision, Bool)? in
            guard let captureID = state.captureID, !state.isInputMuted else {
                return nil
            }
            let decision = state.vad.process(rms: rawRMS, now: now)
            let shouldUpdateLevel = (now - state.lastLevelUpdateTime) >= 0.05
            if shouldUpdateLevel {
                state.lastLevelUpdateTime = now
            }
            return (captureID, decision, shouldUpdateLevel)
        }
        guard let (captureID, decision, shouldUpdateLevel) = transition else { return }

        if shouldUpdateLevel {
            let displayRMS = min(1.0, rawRMS * 6.0)
            Task { @MainActor [weak self] in
                guard let self, self.captureState.withLock({ $0.captureID == captureID }) else { return }
                self.inputLevel = displayRMS
            }
        }

        guard decision != .idle else { return }

        let batch = try? encoder.encode(buffer: buffer)
        guard captureState.withLock({ $0.captureID == captureID }) else { return }

        if decision == .speechStarted {
            agentSocket.sendActivityStart(reason: "speech_start")
        }
        if let packets = batch?.packets {
            for packet in packets {
                agentSocket.sendOpusPacket(packet)
            }
        }
        if decision == .speechEnded {
            if let flushed = try? encoder.flush() {
                for packet in flushed {
                    agentSocket.sendOpusPacket(packet)
                }
            }
            encoder.reset()
            agentSocket.sendActivityEnd(reason: "speech_end")
        }
    }

    private func teardownAudioEngine() {
        if let engine = audioEngine {
            engine.stop()
            if let sink = sinkNode {
                engine.detach(sink)
                sinkNode = nil
            }
            audioEngine = nil
        }
        opusEncoder?.reset()
        opusEncoder = nil
        if ownsAudioSession {
            ownsAudioSession = false
            try? AVAudioApplication.shared.setInputMuted(false)
            captureState.withLock { $0.isInputMuted = false }
            let session = AVAudioSession.sharedInstance()
            do {
                if externalDisplay.isPresentingStage {
                    try session.setCategory(.playback, mode: .default, options: .mixWithOthers)
                } else {
                    try session.setActive(false, options: .notifyOthersOnDeactivation)
                    try session.setCategory(.soloAmbient, mode: .default)
                }
            } catch {
                Logger().error("Could not release live voice audio: \(error.localizedDescription)")
            }
        }
    }

    private func handleAgentSocketEvent(_ event: LiveAgentSocketEvent) {
        switch event {
        case .setupComplete:
            break
        case .insufficientCredits(let detail):
            shouldKeepSocketWarm = false
            endVoiceSession(reason: "insufficient_credits")
            onToast?(detail, .error)
        case .agentFailed:
            shouldKeepSocketWarm = false
            endVoiceSession(reason: "agent_failed")
            onToast?("Agent session failed.", .error)
        case .disconnected(let detail):
            if mode != .inactive {
                endVoiceSession(reason: "connection_closed")
                onToast?(detail ?? "Narratron voice disconnected.", .error)
            }
            scheduleWarmReconnect()
        }
    }

    // MARK: - AirPods Stem / Headset Hardware Mute Gesture (iOS 17+)

    private func registerAirPodsMuteGestureHandler() {
        muteStateObserver = NotificationCenter.default.addObserver(
            forName: AVAudioApplication.inputMuteStateChangeNotification,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            guard let muted = notification.userInfo?[AVAudioApplication.muteStateKey] as? Bool else {
                return
            }
            Task { @MainActor in
                guard let self, muted == AVAudioApplication.shared.isInputMuted else { return }
                self.captureState.withLock { $0.isInputMuted = muted }
                if muted && self.mode == .transmitting {
                    await self.stopTransmitting(reason: "headset_mute_button")
                } else if !muted && self.mode == .armedMuted {
                    await self.startTransmitting(reason: "headset_unmute_button")
                }
            }
        }
    }

    // MARK: - Interruptions & Route Changes

    private func registerAudioSessionNotifications() {
        interruptionObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            guard let info = notification.userInfo,
                  let rawType = info[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: rawType) else {
                return
            }
            let rawOptions = info[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
            let options = AVAudioSession.InterruptionOptions(rawValue: rawOptions)
            Task { @MainActor in
                await self?.handleInterruption(type: type, options: options)
            }
        }

        routeObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                self?.updateActiveRouteDescription()
            }
        }
    }

    private func handleInterruption(
        type: AVAudioSession.InterruptionType,
        options: AVAudioSession.InterruptionOptions
    ) async {
        switch type {
        case .began:
            await stopTransmitting(reason: "audio_interruption")
        case .ended:
            guard options.contains(.shouldResume), mode == .armedMuted else { return }
            do {
                try AVAudioSession.sharedInstance().setActive(true)
                try AVAudioApplication.shared.setInputMuted(true)
                captureState.withLock { $0.isInputMuted = true }
                try audioEngine?.start()
            } catch {
                failVoiceSession(error)
            }
        @unknown default:
            break
        }
    }

    private func updateActiveRouteDescription() {
        let route = AVAudioSession.sharedInstance().currentRoute
        if let input = route.inputs.first {
            activeRouteDescription = input.portName
        } else {
            activeRouteDescription = "iPhone Microphone"
        }
    }
}

extension AVAudioSession.CategoryOptions {
    /// Bluetooth Hands-Free Profile option compatible with both Xcode 16 (iOS 18 SDK)
    /// and Xcode 26+ (iOS 26+ SDK).
    static var narratronBluetoothHFP: AVAudioSession.CategoryOptions {
        #if compiler(>=6.2)
        return .allowBluetoothHFP
        #else
        return .allowBluetooth
        #endif
    }
}
