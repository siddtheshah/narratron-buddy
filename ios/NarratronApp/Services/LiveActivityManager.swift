import ActivityKit
import Foundation
import NarratronKit

/// Publishes and updates the Dynamic Island & Lock Screen Live Activity while a
/// Narratron voice session is open or armed in the background.
@MainActor
public final class LiveActivityManager {
    private var currentActivity: Activity<NarratronVoiceAttributes>?

    public init() {}

    public func sync(
        theaterID: String,
        theaterName: String,
        mode: VoiceSessionMode,
        agentRunning: Bool,
        route: String
    ) async {
        guard ActivityAuthorizationInfo().areActivitiesEnabled else { return }

        if mode == .inactive {
            await endAll()
            return
        }

        let state = NarratronVoiceAttributes.ContentState(
            isListening: mode == .transmitting,
            isAgentRunning: agentRunning,
            statusText: mode == .transmitting ? "Listening…" : "Mic Muted (Armed)",
            activeRoute: route
        )

        if let activity = currentActivity {
            await activity.update(ActivityContent(state: state, staleDate: nil))
            return
        }

        let attributes = NarratronVoiceAttributes(
            theaterID: theaterID,
            theaterName: theaterName.isEmpty ? theaterID : theaterName
        )
        do {
            currentActivity = try Activity.request(
                attributes: attributes,
                content: ActivityContent(state: state, staleDate: nil),
                pushType: nil
            )
        } catch {
            // Live Activities may be disabled or unsupported on the device.
        }
    }

    public func endAll() async {
        if let activity = currentActivity {
            let finalState = NarratronVoiceAttributes.ContentState(
                isListening: false,
                isAgentRunning: false,
                statusText: "Session Ended",
                activeRoute: ""
            )
            await activity.end(ActivityContent(state: finalState, staleDate: nil), dismissalPolicy: .immediate)
            currentActivity = nil
        }
        for existing in Activity<NarratronVoiceAttributes>.activities {
            await existing.end(nil, dismissalPolicy: .immediate)
        }
    }
}
