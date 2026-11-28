import Foundation

#if canImport(AppIntents) && os(iOS)
import AppIntents

@MainActor
public final class NarratronIntentBridge {
    public static let shared = NarratronIntentBridge()

    public var onToggleMic: (@MainActor () async -> String)?
    public var onSetMicListening: (@MainActor (Bool) async -> String)?
    public var onEndVoiceSession: (@MainActor () -> String)?
    public var onOratorAction: (@MainActor (OratorActionKind) async -> String)?

    private init() {}

    public func toggleMic() async -> String {
        guard let onToggleMic else { return "Open a Narratron theater first." }
        return await onToggleMic()
    }

    public func setMicListening(_ listening: Bool) async -> String {
        guard let onSetMicListening else { return "Open a Narratron theater first." }
        return await onSetMicListening(listening)
    }

    public func endVoiceSession() -> String {
        onEndVoiceSession?() ?? "No active voice session."
    }

    public func triggerOratorAction(_ action: OratorActionKind) async -> String {
        guard let onOratorAction else { return "Open a Narratron theater first." }
        return await onOratorAction(action)
    }
}

public struct ToggleNarratronMicIntent: AudioPlaybackIntent, LiveActivityIntent {
    public static let title: LocalizedStringResource = "Toggle Narratron Microphone"
    public static let description = IntentDescription(
        "Start or mute live voice transmission to Narratron. Assignable to the iPhone Action Button."
    )
    public static let openAppWhenRun: Bool = false

    public init() {}

    public func perform() async throws -> some IntentResult & ProvidesDialog {
        let message = await NarratronIntentBridge.shared.toggleMic()
        return .result(dialog: IntentDialog(stringLiteral: message))
    }
}

public struct StartSpeakingIntent: AudioPlaybackIntent {
    public static let title: LocalizedStringResource = "Start Narratron Voice"
    public static let description = IntentDescription("Unmute and transmit voice to Narratron.")
    public static let openAppWhenRun: Bool = false

    public init() {}

    public func perform() async throws -> some IntentResult & ProvidesDialog {
        let message = await NarratronIntentBridge.shared.setMicListening(true)
        return .result(dialog: IntentDialog(stringLiteral: message))
    }
}

public struct StopSpeakingIntent: AudioPlaybackIntent {
    public static let title: LocalizedStringResource = "Mute Narratron Voice"
    public static let description = IntentDescription("Mute live microphone transmission to Narratron.")
    public static let openAppWhenRun: Bool = false

    public init() {}

    public func perform() async throws -> some IntentResult & ProvidesDialog {
        let message = await NarratronIntentBridge.shared.setMicListening(false)
        return .result(dialog: IntentDialog(stringLiteral: message))
    }
}

public struct EndVoiceSessionIntent: LiveActivityIntent {
    public static let title: LocalizedStringResource = "End Narratron Voice Session"
    public static let description = IntentDescription("Disconnect the background voice session.")
    public static let openAppWhenRun: Bool = false

    public init() {}

    public func perform() async throws -> some IntentResult {
        _ = await NarratronIntentBridge.shared.endVoiceSession()
        return .result()
    }
}

public struct NextSceneIntent: AppIntent {
    public static let title: LocalizedStringResource = "Next Narratron Scene"
    public static let description = IntentDescription("Advance to the next scene on the active Narratron canvas.")
    public static let openAppWhenRun: Bool = false

    public init() {}

    public func perform() async throws -> some IntentResult & ProvidesDialog {
        let message = await NarratronIntentBridge.shared.triggerOratorAction(.nextImage)
        return .result(dialog: IntentDialog(stringLiteral: message))
    }
}

public struct GenerateSceneIntent: AppIntent {
    public static let title: LocalizedStringResource = "Generate New Narratron Scene"
    public static let description = IntentDescription("Ask Narratron to generate a fresh scene image.")
    public static let openAppWhenRun: Bool = false

    public init() {}

    public func perform() async throws -> some IntentResult & ProvidesDialog {
        let message = await NarratronIntentBridge.shared.triggerOratorAction(.newImage)
        return .result(dialog: IntentDialog(stringLiteral: message))
    }
}

public struct NarratronShortcutsProvider: AppShortcutsProvider {
    public static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: ToggleNarratronMicIntent(),
            phrases: [
                "Toggle mic in \(.applicationName)",
                "Talk to \(.applicationName)",
            ],
            shortTitle: "Toggle Mic",
            systemImageName: "mic.fill"
        )
        AppShortcut(
            intent: GenerateSceneIntent(),
            phrases: [
                "New scene in \(.applicationName)",
            ],
            shortTitle: "New Scene",
            systemImageName: "sparkles"
        )
        AppShortcut(
            intent: NextSceneIntent(),
            phrases: [
                "Next scene in \(.applicationName)",
            ],
            shortTitle: "Next Scene",
            systemImageName: "arrow.right.circle"
        )
    }
}
#endif
