import Foundation
import Observation

/// Persists and synchronizes microphone input preferences (push-to-talk mode,
/// preferred audio input UID, and VAD sensitivity) to match the web canvas's
/// Input Configuration modal.
@MainActor
@Observable
public final class MicrophoneSettingsStore {
    public static let defaultSensitivityPercent: Int = 50

    private static let pushToTalkKey = "narratron.ios.mic.push_to_talk"
    private static let sensitivityPercentKey = "narratron.ios.mic.sensitivity_percent"
    private static let preferredInputUIDKey = "narratron.ios.mic.preferred_input_uid"

    public var pushToTalkEnabled: Bool {
        didSet {
            userDefaults.set(pushToTalkEnabled, forKey: Self.pushToTalkKey)
        }
    }

    public var sensitivityPercent: Int {
        didSet {
            let clamped = max(0, min(100, sensitivityPercent))
            if sensitivityPercent != clamped {
                sensitivityPercent = clamped
                return
            }
            userDefaults.set(clamped, forKey: Self.sensitivityPercentKey)
        }
    }

    /// `nil` means "System default microphone".
    public var preferredInputUID: String? {
        didSet {
            let normalized = preferredInputUID?.trimmingCharacters(in: .whitespacesAndNewlines)
            if let normalized, !normalized.isEmpty {
                userDefaults.set(normalized, forKey: Self.preferredInputUIDKey)
            } else {
                userDefaults.removeObject(forKey: Self.preferredInputUIDKey)
            }
        }
    }

    public private(set) var isSyncingSensitivity = false

    private let userDefaults: UserDefaults

    public init(userDefaults: UserDefaults = .standard) {
        self.userDefaults = userDefaults
        self.pushToTalkEnabled = userDefaults.bool(forKey: Self.pushToTalkKey)
        if userDefaults.object(forKey: Self.sensitivityPercentKey) != nil {
            self.sensitivityPercent = max(0, min(100, userDefaults.integer(forKey: Self.sensitivityPercentKey)))
        } else {
            self.sensitivityPercent = Self.defaultSensitivityPercent
        }
        let savedUID = userDefaults.string(forKey: Self.preferredInputUIDKey)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        self.preferredInputUID = (savedUID?.isEmpty == false) ? savedUID : nil
    }

    public var normalizedSensitivity: Double {
        Double(sensitivityPercent) / 100.0
    }

    public var vadThreshold: Float {
        VoiceActivityDetector.threshold(forSensitivityPercent: sensitivityPercent)
    }

    /// Applies the authenticated user's server-saved `mic_sensitivity` if present.
    public func syncFromUser(_ user: AuthUser?) {
        guard let serverSensitivity = user?.micSensitivity else { return }
        let percent = VoiceActivityDetector.sensitivityPercent(forNormalized: serverSensitivity)
        if sensitivityPercent != percent {
            sensitivityPercent = percent
        }
    }

    @discardableResult
    public func persistSensitivityToServer(
        apiClient: NarratronAPIClient,
        sessionStore: NarratronSessionStore? = nil
    ) async -> Bool {
        let normalized = normalizedSensitivity
        isSyncingSensitivity = true
        defer { isSyncingSensitivity = false }
        do {
            let response = try await apiClient.updateMicSensitivity(normalized)
            sessionStore?.updateLocalMicSensitivity(response.micSensitivity)
            return true
        } catch {
            return false
        }
    }
}
