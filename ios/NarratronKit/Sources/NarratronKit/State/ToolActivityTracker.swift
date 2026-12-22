import Foundation

public enum DiceRollTier: String, Equatable, Sendable {
    case low
    case middle
    case high
}

public enum ToolActivityIndicatorKind: String, CaseIterable, Equatable, Identifiable, Sendable {
    case drawing
    case writing
    case music
    case soundEffect
    case dice
    case reference

    public var id: String { rawValue }
}

public struct ToolActivityIndicator: Equatable, Identifiable, Sendable {
    public let kind: ToolActivityIndicatorKind
    public let shortLabel: String
    public let accessibilityLabel: String
    public let diceTier: DiceRollTier?

    public var id: ToolActivityIndicatorKind { kind }

    public init(
        kind: ToolActivityIndicatorKind,
        shortLabel: String,
        accessibilityLabel: String,
        diceTier: DiceRollTier? = nil
    ) {
        self.kind = kind
        self.shortLabel = shortLabel
        self.accessibilityLabel = accessibilityLabel
        self.diceTier = diceTier
    }
}

/// Tracks per-tool activity heartbeats and stale/max timeouts, mirroring
/// `frontend/canvas/agent-activity.ts` so stuck or failed tool calls expire cleanly.
public struct ToolActivityTracker: Sendable {
    public enum ActivityField: CaseIterable, Hashable, Sendable {
        case imageGenerating
        case animationGenerating
        case userActionProcessing
        case musicGenerating
        case soundEffectGenerating
        case diceRolling
        case referenceGenerating
    }

    private struct ActivityTiming: Sendable {
        var startedAt: Date
        var confirmedAt: Date
        var timedOut: Bool
    }

    public static let defaultStaleInterval: TimeInterval = 30
    public static let defaultMaxInterval: TimeInterval = 10 * 60

    public let staleInterval: TimeInterval
    public let maxInterval: TimeInterval

    private var timings: [ActivityField: ActivityTiming] = [:]
    private var activeFields: Set<ActivityField> = []
    private var latestDiceResult: RemoteDiceResult?

    public init(
        staleInterval: TimeInterval = ToolActivityTracker.defaultStaleInterval,
        maxInterval: TimeInterval = ToolActivityTracker.defaultMaxInterval
    ) {
        self.staleInterval = staleInterval
        self.maxInterval = maxInterval
    }

    public mutating func reset() {
        timings.removeAll()
        activeFields.removeAll()
        latestDiceResult = nil
    }

    @discardableResult
    public mutating func update(
        with snapshot: RemoteToolActivity? = nil,
        now: Date = Date()
    ) -> [ToolActivityIndicator] {
        if let snapshot {
            latestDiceResult = snapshot.diceResult
        }

        for field in ActivityField.allCases {
            let incomingValue = snapshot.map { value(for: field, in: $0) }
            var timing = timings[field]

            if incomingValue == false {
                timings.removeValue(forKey: field)
                activeFields.remove(field)
                continue
            } else if incomingValue == true {
                if timing == nil {
                    timing = ActivityTiming(startedAt: now, confirmedAt: now, timedOut: false)
                }
                timing?.confirmedAt = now
                if let timing {
                    timings[field] = timing
                }
            }

            if var existing = timings[field] {
                if now.timeIntervalSince(existing.startedAt) >= maxInterval {
                    existing.timedOut = true
                }
                timings[field] = existing
                let isAlive = !existing.timedOut && now.timeIntervalSince(existing.confirmedAt) < staleInterval
                if isAlive {
                    activeFields.insert(field)
                } else {
                    activeFields.remove(field)
                }
            }
        }

        return currentIndicators()
    }

    public func currentIndicators() -> [ToolActivityIndicator] {
        var indicators: [ToolActivityIndicator] = []

        let isGeneratingImage = activeFields.contains(.imageGenerating)
        let isGeneratingAnimation = activeFields.contains(.animationGenerating)
        if isGeneratingImage || isGeneratingAnimation {
            let animationOnly = isGeneratingAnimation && !isGeneratingImage
            indicators.append(
                ToolActivityIndicator(
                    kind: .drawing,
                    shortLabel: animationOnly ? "Animating" : "Painting",
                    accessibilityLabel: animationOnly
                        ? "Agent is generating an animation"
                        : "Agent is painting a scene"
                )
            )
        }

        if activeFields.contains(.userActionProcessing) {
            indicators.append(
                ToolActivityIndicator(
                    kind: .writing,
                    shortLabel: "Writing",
                    accessibilityLabel: "Agent is writing the next chapter"
                )
            )
        }

        if activeFields.contains(.musicGenerating) {
            indicators.append(
                ToolActivityIndicator(
                    kind: .music,
                    shortLabel: "Music",
                    accessibilityLabel: "Agent is creating music"
                )
            )
        }

        if activeFields.contains(.soundEffectGenerating) {
            indicators.append(
                ToolActivityIndicator(
                    kind: .soundEffect,
                    shortLabel: "SFX",
                    accessibilityLabel: "Agent is creating a sound effect"
                )
            )
        }

        if activeFields.contains(.diceRolling) {
            let dice = latestDiceResult
            let tier = dice?.tier.flatMap { DiceRollTier(rawValue: $0.lowercased()) }
            let label: String
            let shortLabel: String
            if let notation = dice?.notation, !notation.isEmpty, let total = dice?.total, !total.isEmpty {
                label = "Rolled \(notation): \(total)"
                shortLabel = "\(notation): \(total)"
            } else {
                label = "The story is rolling the dice"
                shortLabel = "Rolling"
            }
            indicators.append(
                ToolActivityIndicator(
                    kind: .dice,
                    shortLabel: shortLabel,
                    accessibilityLabel: label,
                    diceTier: tier
                )
            )
        }

        if activeFields.contains(.referenceGenerating) {
            indicators.append(
                ToolActivityIndicator(
                    kind: .reference,
                    shortLabel: "Reference",
                    accessibilityLabel: "Agent is generating reference assets"
                )
            )
        }

        return indicators
    }

    private func value(for field: ActivityField, in snapshot: RemoteToolActivity) -> Bool {
        switch field {
        case .imageGenerating: return snapshot.imageGenerating
        case .animationGenerating: return snapshot.animationGenerating
        case .userActionProcessing: return snapshot.userActionProcessing
        case .musicGenerating: return snapshot.musicGenerating
        case .soundEffectGenerating: return snapshot.soundEffectGenerating
        case .diceRolling: return snapshot.diceRolling
        case .referenceGenerating: return snapshot.referenceGenerating
        }
    }
}
