import ActivityKit
import Foundation
import NarratronKit

/// Publishes and updates the Dynamic Island & Lock Screen Live Activity while a
/// Narratron voice session is open or armed in the background.
@MainActor
public final class LiveActivityManager {
    private var currentActivityID: String?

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

        if let activityID = currentActivityID,
           await Self.updateActivity(id: activityID, state: state)
        {
            return
        }

        let attributes = NarratronVoiceAttributes(
            theaterID: theaterID,
            theaterName: theaterName.isEmpty ? theaterID : theaterName
        )
        do {
            let activity = try Activity.request(
                attributes: attributes,
                content: ActivityContent(state: state, staleDate: nil),
                pushType: nil
            )
            currentActivityID = activity.id
        } catch {
            // Live Activities may be disabled or unsupported on the device.
        }
    }

    public func endAll() async {
        let finalState = NarratronVoiceAttributes.ContentState(
            isListening: false,
            isAgentRunning: false,
            statusText: "Session Ended",
            activeRoute: ""
        )
        let activeID = currentActivityID
        currentActivityID = nil
        await Self.endActivities(currentID: activeID, finalState: finalState)
    }

    private nonisolated static func updateActivity(
        id: String,
        state: NarratronVoiceAttributes.ContentState
    ) async -> Bool {
        for activity in Activity<NarratronVoiceAttributes>.activities where activity.id == id {
            await activity.update(ActivityContent(state: state, staleDate: nil))
            return true
        }
        return false
    }

    private nonisolated static func endActivities(
        currentID: String?,
        finalState: NarratronVoiceAttributes.ContentState
    ) async {
        for existing in Activity<NarratronVoiceAttributes>.activities {
            if existing.id == currentID {
                await existing.end(ActivityContent(state: finalState, staleDate: nil), dismissalPolicy: .immediate)
            } else {
                await existing.end(nil, dismissalPolicy: .immediate)
            }
        }
    }
}
