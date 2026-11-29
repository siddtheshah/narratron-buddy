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
        if mode == .inactive {
            await end()
            return
        }
        guard ActivityAuthorizationInfo().areActivitiesEnabled else { return }

        let state = NarratronVoiceAttributes.ContentState(
            isListening: mode == .transmitting,
            isAgentRunning: agentRunning,
            statusText: mode == .transmitting ? "Listening…" : "Mic Muted (Armed)",
            activeRoute: route
        )

        if let activityID = currentActivityID {
            if await Self.updateActivity(id: activityID, state: state) { return }
            guard currentActivityID == activityID else { return }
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

    private func end() async {
        guard let activityID = currentActivityID else { return }
        currentActivityID = nil
        await Self.endActivity(id: activityID)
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

    private nonisolated static func endActivity(id: String) async {
        for activity in Activity<NarratronVoiceAttributes>.activities where activity.id == id {
            await activity.end(nil, dismissalPolicy: .immediate)
            return
        }
    }
}
