import Foundation
import NarratronKit

/// Connects `NarratronKit`'s `NarratronIntentBridge` to the active in-process
/// `LiveVoiceController` and `TheaterRemoteStore` so App Intents, Action Button,
/// Live Activities, and Control Center widgets drive the active session.
@MainActor
public final class NarratronCommandRouter {
    public static let shared = NarratronCommandRouter()

    public weak var activeVoiceController: LiveVoiceController? {
        didSet { installBridgeHandlers() }
    }

    public weak var activeRemoteStore: TheaterRemoteStore? {
        didSet { installBridgeHandlers() }
    }

    private init() {
        installBridgeHandlers()
    }

    private func installBridgeHandlers() {
        let bridge = NarratronIntentBridge.shared
        bridge.onToggleMic = { [weak self] in
            guard let voice = self?.activeVoiceController else {
                return "Open a Narratron theater first."
            }
            await voice.toggleMicrophone(reason: "app_intent")
            return voice.isTransmitting ? "Narratron mic listening." : "Narratron mic muted."
        }
        bridge.onSetMicListening = { [weak self] listening in
            guard let voice = self?.activeVoiceController else {
                return "Open a Narratron theater first."
            }
            if listening {
                await voice.startTransmitting(reason: "app_intent")
                return voice.isTransmitting ? "Narratron mic listening." : "Narratron mic could not start."
            } else {
                await voice.stopTransmitting(reason: "app_intent")
                return "Narratron mic muted."
            }
        }
        bridge.onEndVoiceSession = { [weak self] in
            self?.activeVoiceController?.endVoiceSession(reason: "live_activity_end")
            return "Narratron voice session ended."
        }
        bridge.onOratorAction = { [weak self] action in
            guard let store = self?.activeRemoteStore else {
                return "Open a Narratron theater first."
            }
            await store.triggerOratorAction(action)
            return "Sent \(action.rawValue)."
        }
    }
}
