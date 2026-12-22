import Foundation
import Testing
@testable import NarratronKit

@Suite("ToolActivityTracker")
struct ToolActivityTrackerTests {
    @Test("RemoteStatus decodes tool_activity including numeric dice totals and defaults cleanly when omitted")
    func remoteStatusToolActivityDecoding() throws {
        let withActivity = Data(
            """
            {
              "theater_id": "stage",
              "agent_running": true,
              "pinned": false,
              "music_pinned": false,
              "viewer_collab_enabled": false,
              "music": {"music_id": null, "tracks": [], "paused": false},
              "committed_scene_speech_generation": 0,
              "tool_activity": {
                "image_generating": true,
                "music_generating": true,
                "dice_rolling": true,
                "dice_result": {"tier": "high", "notation": "1d20+4", "total": 22}
              }
            }
            """.utf8
        )
        let decoded = try JSONDecoder().decode(RemoteStatus.self, from: withActivity)
        #expect(decoded.toolActivity.imageGenerating == true)
        #expect(decoded.toolActivity.musicGenerating == true)
        #expect(decoded.toolActivity.diceRolling == true)
        #expect(decoded.toolActivity.diceResult == RemoteDiceResult(tier: "high", notation: "1d20+4", total: "22"))
        #expect(decoded.toolActivity.referenceGenerating == false)

        let legacyWithoutActivity = Data(
            """
            {
              "theater_id": "stage",
              "agent_running": false,
              "pinned": false,
              "music_pinned": false,
              "viewer_collab_enabled": false,
              "music": {"music_id": null, "tracks": [], "paused": false},
              "committed_scene_speech_generation": 0
            }
            """.utf8
        )
        let legacyDecoded = try JSONDecoder().decode(RemoteStatus.self, from: legacyWithoutActivity)
        #expect(legacyDecoded.toolActivity == RemoteToolActivity())
    }

    @Test("Tracker renders active indicators, animation vs painting labels, and dice tiers")
    func trackerIndicatorsAndLabels() {
        var tracker = ToolActivityTracker(staleInterval: 30, maxInterval: 600)
        let t0 = Date(timeIntervalSince1970: 1_000)

        let indicators = tracker.update(
            with: RemoteToolActivity(
                imageGenerating: false,
                animationGenerating: true,
                userActionProcessing: true,
                musicGenerating: true,
                soundEffectGenerating: true,
                diceRolling: true,
                referenceGenerating: true,
                diceResult: RemoteDiceResult(tier: "low", notation: "1d20", total: "2")
            ),
            now: t0
        )

        #expect(indicators.map(\.kind) == [.drawing, .writing, .music, .soundEffect, .dice, .reference])
        #expect(indicators[0].shortLabel == "Animating")
        #expect(indicators[0].accessibilityLabel == "Agent is generating an animation")
        #expect(indicators[4].diceTier == .low)
        #expect(indicators[4].accessibilityLabel == "Rolled 1d20: 2")

        let painting = tracker.update(
            with: RemoteToolActivity(imageGenerating: true, animationGenerating: true),
            now: t0.addingTimeInterval(2)
        )
        #expect(painting.count == 1)
        #expect(painting[0].shortLabel == "Painting")
        #expect(painting[0].accessibilityLabel == "Agent is painting a scene")
    }

    @Test("Tracker expires stale indicators and latches max timeout until explicitly cleared")
    func trackerStaleAndMaxTimeouts() {
        var tracker = ToolActivityTracker(staleInterval: 30, maxInterval: 100)
        let t0 = Date(timeIntervalSince1970: 1_000)

        let active = tracker.update(with: RemoteToolActivity(imageGenerating: true), now: t0)
        #expect(active.map(\.kind) == [.drawing])

        // Without any new snapshot for 30s, the indicator expires as stale.
        let expired = tracker.update(with: nil, now: t0.addingTimeInterval(30))
        #expect(expired.isEmpty)

        // Confirming again before maxInterval revives it.
        let revived = tracker.update(with: RemoteToolActivity(imageGenerating: true), now: t0.addingTimeInterval(50))
        #expect(revived.map(\.kind) == [.drawing])

        // Reaching maxInterval latches timedOut even if true keeps arriving.
        let timedOut = tracker.update(with: RemoteToolActivity(imageGenerating: true), now: t0.addingTimeInterval(100))
        #expect(timedOut.isEmpty)

        let stillTimedOut = tracker.update(with: RemoteToolActivity(imageGenerating: true), now: t0.addingTimeInterval(105))
        #expect(stillTimedOut.isEmpty)

        // Clearing with false resets the latch so a new invocation can show again.
        _ = tracker.update(with: RemoteToolActivity(imageGenerating: false), now: t0.addingTimeInterval(106))
        let fresh = tracker.update(with: RemoteToolActivity(imageGenerating: true), now: t0.addingTimeInterval(107))
        #expect(fresh.map(\.kind) == [.drawing])
    }
}
