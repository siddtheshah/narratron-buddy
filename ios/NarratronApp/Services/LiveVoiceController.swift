import AVFoundation
import Foundation
import NarratronKit
import Observation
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

    public var onToast: ((String, RemoteToast.Kind) -> Void)?
    public var onStateChanged: ((VoiceSessionMode) -> Void)?

    private let agentSocket = AgentLiveSocketClient()
    private var audioEngine: AVAudioEngine?
    private var opusEncoder: OpusStreamEncoder?
    private var activeTheaterID: String?
    private var activeTheaterName: String = ""
    private var activeEnvironment: ServerEnvironment = .production
    private var activeToken: String?
    private var wasTransmittingBeforeInterruption: Bool = false
    private let impactMedium = UIImpactFeedbackGenerator(style: .medium)
    private let impactLight = UIImpactFeedbackGenerator(style: .light)

    @ObservationIgnored private nonisolated(unsafe) var interruptionObserver: NSObjectProtocol?
    @ObservationIgnored private nonisolated(unsafe) var routeObserver: NSObjectProtocol?
    @ObservationIgnored private nonisolated(unsafe) var muteStateObserver: NSObjectProtocol?
    private var isUpdatingMuteProgrammatically: Bool = false

    public init() {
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

    public func configure(
        theaterID: String,
        theaterName: String,
        environment: ServerEnvironment,
        bearerToken: String?
    ) {
        self.activeTheaterID = theaterID
        self.activeTheaterName = theaterName
        self.activeEnvironment = environment
        self.activeToken = bearerToken
    }

    public func toggleMicrophone(reason: String = "user_toggle") async {
        if isTransmitting {
            await stopTransmitting(reason: reason)
        } else {
            await startTransmitting(reason: reason)
        }
    }

    /// Arms or disarms continuous background voice so the user can minimize Narratron or lock the
    /// screen while keeping the WebSocket + audio unit alive and toggling speech via AirPods,
    /// Action Button, Lock Screen Live Activity, or Control Center.
    public func setBackgroundVoiceArmed(_ armed: Bool) async {
        isBackgroundVoiceArmed = armed
        if armed {
            if mode == .inactive {
                do {
                    try await startEngineAndSocket(startMuted: true)
                    mode = .armedMuted
                    setSystemInputMuted(true)
                    onStateChanged?(mode)
                    onToast?("Background voice armed. You can minimize the app and toggle mic via AirPods, Action Button, or Lock Screen.", .info)
                } catch {
                    isBackgroundVoiceArmed = false
                    statusError = error.localizedDescription
                    onToast?(error.localizedDescription, .error)
                }
            }
        } else if mode == .armedMuted {
            endVoiceSession(reason: "background_disarmed")
        }
    }

    public func startTransmitting(reason: String = "ios_mic") async {
        guard activeTheaterID != nil else {
            onToast?("Open a theater before using the microphone.", .error)
            return
        }
        statusError = nil
        impactMedium.impactOccurred()

        do {
            if mode == .inactive {
                try await startEngineAndSocket(startMuted: false)
            } else {
                setSystemInputMuted(false)
            }
            mode = .transmitting
            agentSocket.sendActivityStart(reason: reason)
            onStateChanged?(mode)
        } catch {
            endVoiceSession(reason: "start_failed")
            statusError = error.localizedDescription
            onToast?(error.localizedDescription, .error)
        }
    }

    public func stopTransmitting(reason: String = "user_stop") async {
        guard mode == .transmitting else { return }
        impactLight.impactOccurred()

        if let encoder = opusEncoder, let tailPackets = try? encoder.flush() {
            for packet in tailPackets {
                agentSocket.sendOpusPacket(packet)
            }
        }
        agentSocket.sendActivityEnd(reason: reason)
        inputLevel = 0

        if isBackgroundVoiceArmed {
            // Keep AVAudioEngine + AVAudioSession running with system input muted so iOS keeps
            // the app & WebSocket alive in the background while transmitting zero audio.
            setSystemInputMuted(true)
            mode = .armedMuted
            onStateChanged?(mode)
        } else {
            endVoiceSession(reason: reason)
        }
    }

    public func endVoiceSession(reason: String = "session_ended") {
        if mode == .transmitting {
            if let encoder = opusEncoder, let tailPackets = try? encoder.flush() {
                for packet in tailPackets {
                    agentSocket.sendOpusPacket(packet)
                }
            }
            agentSocket.sendActivityEnd(reason: reason)
        }
        isBackgroundVoiceArmed = false
        mode = .inactive
        inputLevel = 0
        teardownAudioEngine()
        agentSocket.disconnect()
        onStateChanged?(mode)
    }

    public func sendScreenFrame(jpegData: Data) {
        guard agentSocket.isConnected else { return }
        agentSocket.sendImageFrame(jpegData: jpegData)
    }

    // MARK: - Audio Engine & Session Setup

    private func requestRecordPermission() async -> Bool {
        await withCheckedContinuation { continuation in
            AVAudioApplication.requestRecordPermission { granted in
                continuation.resume(returning: granted)
            }
        }
    }

    private func startEngineAndSocket(startMuted: Bool) async throws {
        let granted = await requestRecordPermission()
        guard granted else {
            throw NSError(
                domain: "NarratronVoice",
                code: 1,
                userInfo: [NSLocalizedDescriptionKey: "Microphone permission denied. Enable Microphone access in Settings."]
            )
        }
        guard let theaterID = activeTheaterID else {
            throw NSError(
                domain: "NarratronVoice",
                code: 2,
                userInfo: [NSLocalizedDescriptionKey: "No active theater selected."]
            )
        }

        let audioSession = AVAudioSession.sharedInstance()
        try audioSession.setCategory(
            .playAndRecord,
            mode: .voiceChat,
            options: [.allowBluetoothHFP, .allowBluetoothA2DP, .defaultToSpeaker, .mixWithOthers]
        )
        try audioSession.setPreferredSampleRate(16_000)
        try audioSession.setPreferredIOBufferDuration(0.020)
        try audioSession.setActive(true, options: [])
        updateActiveRouteDescription()

        let encoder = try OpusStreamEncoder()
        self.opusEncoder = encoder

        agentSocket.connect(
            environment: activeEnvironment,
            theaterID: theaterID,
            bearerToken: activeToken
        ) { [weak self] event in
            Task { @MainActor in
                self?.handleAgentSocketEvent(event)
            }
        }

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

        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: hwFormat) { [weak self] buffer, _ in
            guard let self else { return }
            self.processCapturedBuffer(buffer, encoder: encoder)
        }

        engine.prepare()
        try engine.start()
        self.audioEngine = engine
        setSystemInputMuted(startMuted)
    }

    private nonisolated func processCapturedBuffer(_ buffer: AVAudioPCMBuffer, encoder: OpusStreamEncoder) {
        // Check mode on MainActor asynchronously only for UI meter; gate packets via atomic mute state.
        if AVAudioApplication.shared.isInputMuted {
            Task { @MainActor in
                if self.inputLevel != 0 { self.inputLevel = 0 }
            }
            return
        }
        guard let batch = try? encoder.encode(buffer: buffer) else { return }
        let rms = min(1.0, batch.rmsLevel * 6.0)
        Task { @MainActor in
            guard self.mode == .transmitting else { return }
            self.inputLevel = rms
            for packet in batch.packets {
                self.agentSocket.sendOpusPacket(packet)
            }
        }
    }

    private func teardownAudioEngine() {
        if let engine = audioEngine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            audioEngine = nil
        }
        opusEncoder?.reset()
        opusEncoder = nil
        setSystemInputMuted(false)
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    private func handleAgentSocketEvent(_ event: LiveAgentSocketEvent) {
        switch event {
        case .connected, .setupComplete:
            break
        case .insufficientCredits(let detail):
            endVoiceSession(reason: "insufficient_credits")
            onToast?(detail, .error)
        case .agentFailed:
            endVoiceSession(reason: "agent_failed")
            onToast?("Agent session failed.", .error)
        case .disconnected:
            if mode != .inactive {
                endVoiceSession(reason: "connection_closed")
            }
        }
    }

    // MARK: - AirPods Stem / Headset Hardware Mute Gesture (iOS 17+)

    private func setSystemInputMuted(_ muted: Bool) {
        isUpdatingMuteProgrammatically = true
        try? AVAudioApplication.shared.setInputMuted(muted)
        Task { @MainActor in
            self.isUpdatingMuteProgrammatically = false
        }
    }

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
                guard let self, !self.isUpdatingMuteProgrammatically, self.mode != .inactive else { return }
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
            wasTransmittingBeforeInterruption = (mode == .transmitting)
            if mode == .transmitting {
                agentSocket.sendActivityEnd(reason: "audio_interruption")
                mode = isBackgroundVoiceArmed ? .armedMuted : .inactive
                inputLevel = 0
                onStateChanged?(mode)
            }
        case .ended:
            if options.contains(.shouldResume) {
                if wasTransmittingBeforeInterruption {
                    wasTransmittingBeforeInterruption = false
                    await startTransmitting(reason: "interruption_resumed")
                } else if isBackgroundVoiceArmed {
                    try? AVAudioSession.sharedInstance().setActive(true)
                    try? audioEngine?.start()
                }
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
