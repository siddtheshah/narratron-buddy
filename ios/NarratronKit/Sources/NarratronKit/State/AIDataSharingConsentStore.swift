import Foundation
import Observation

public struct AIDataSharingProvider: Identifiable, Equatable, Sendable {
    public let id: String
    public let name: String
    public let purpose: String
    public let dataShared: String
    public let privacyPolicyURL: URL
    public let termsURL: URL?

    public init(
        id: String,
        name: String,
        purpose: String,
        dataShared: String,
        privacyPolicyURL: URL,
        termsURL: URL? = nil
    ) {
        self.id = id
        self.name = name
        self.purpose = purpose
        self.dataShared = dataShared
        self.privacyPolicyURL = privacyPolicyURL
        self.termsURL = termsURL
    }
}

public struct AIDataSharingDataCategory: Identifiable, Equatable, Sendable {
    public let id: String
    public let title: String
    public let detail: String
    public let systemImage: String

    public init(id: String, title: String, detail: String, systemImage: String) {
        self.id = id
        self.title = title
        self.detail = detail
        self.systemImage = systemImage
    }
}

public enum AIDataSharingDisclosure {
    /// Increment whenever third-party AI providers or shared data categories materially change
    /// so existing users are cleanly re-prompted for affirmative consent.
    public static let currentVersion = "2026-11-v1"

    public static let title = "Third-Party AI Data Sharing"

    public static let summary =
        "Narratron relays your live voice, text directions, AI suggestions, and active scene context to third-party AI providers to power real-time storytelling, character speech, imagery, animations, and music."

    public static let dataCategories: [AIDataSharingDataCategory] = [
        AIDataSharingDataCategory(
            id: "voice",
            title: "Live Voice Audio",
            detail: "Microphone audio streamed in real time to the live AI narrator (including while minimized if Background Voice is armed). Narratron does not persistently store raw live microphone audio.",
            systemImage: "mic.fill"
        ),
        AIDataSharingDataCategory(
            id: "directions",
            title: "Text Directions & Prompts",
            detail: "Typed orator instructions, adventure actions, and scene, story, or music generation requests.",
            systemImage: "keyboard"
        ),
        AIDataSharingDataCategory(
            id: "suggestions",
            title: "Audience AI Suggestions",
            detail: "Chat suggestions submitted with the lightbulb button or /suggest for the AI narrator.",
            systemImage: "lightbulb.fill"
        ),
        AIDataSharingDataCategory(
            id: "context",
            title: "Scene, Lore & Canvas Context",
            detail: "Theater lore, narrative history, reference images, and collaborative canvas captures when enabled.",
            systemImage: "photo.on.rectangle.angled"
        ),
    ]

    public static let providers: [AIDataSharingProvider] = [
        AIDataSharingProvider(
            id: "openai",
            name: "OpenAI",
            purpose: "Live conversational voice narration (OpenAI Realtime API), reference and stamp image generation (OpenAI Image APIs), and low-latency decision routing.",
            dataShared: "Live microphone audio streams, text prompts and directions, persona and lore context, viewer suggestions, and reference images.",
            privacyPolicyURL: URL(string: "https://openai.com/policies/privacy-policy")!,
            termsURL: URL(string: "https://openai.com/policies/business-terms")
        ),
        AIDataSharingProvider(
            id: "google",
            name: "Google (Gemini API, Vertex AI & Lyria)",
            purpose: "Story planning, interactive canvas text, animation planning, hybrid scene image generation, music generation (Lyria), text-to-speech (Gemini Flash TTS and Google Cloud Chirp 3 HD), scene suggestions, and optional Gemini Live voice.",
            dataShared: "Text prompts and directions, narrative history, lore context, viewer suggestions, uploaded or generated reference images, and speech scripts.",
            privacyPolicyURL: URL(string: "https://policies.google.com/privacy")!,
            termsURL: URL(string: "https://ai.google.dev/gemini-api/terms")
        ),
        AIDataSharingProvider(
            id: "fal",
            name: "fal.ai (Features & Labels, Inc.)",
            purpose: "Scene image generation and editing (FLUX.3 Klein), layered and video animations (Qwen Layered, MiniMax), music adaptation (Stable Audio), and optional speech synthesis (Seed Speech).",
            dataShared: "Image, video, audio, or speech prompts, uploaded or generated reference images, and source audio tracks when adapting music.",
            privacyPolicyURL: URL(string: "https://fal.ai/legal/privacy-policy")!,
            termsURL: URL(string: "https://fal.ai/legal/terms-of-service")
        ),
    ]

    public static let termsNotice =
        "Narratron LLC connects to these AI providers under each provider’s standard developer API terms and privacy policies (not custom zero-data-retention agreements). We do not include your account email address, password, or billing details in AI model requests; however, any personal information you speak or type into live voice, directions, or AI suggestions is sent to the applicable provider(s)."

    public static let revocationNotice =
        "To review or revoke consent, open AI Data Sharing from the theater lobby. Revoking consent immediately stops active voice transmission and prevents further AI sends until you allow it again."

    public static func privacyPolicyURL(for environment: ServerEnvironment = .production) -> URL {
        environment.apiURL(path: "/privacy")
    }

    public static func termsOfUseURL(for environment: ServerEnvironment = .production) -> URL {
        environment.apiURL(path: "/terms")
    }
}

public enum AIDataSharingAction: Equatable, Identifiable, Sendable {
    case startAgent
    case liveVoice
    case backgroundVoice
    case typedDirection
    case configUpdate
    case chatSuggestion
    case generateMedia(OratorActionKind)

    public var id: String {
        switch self {
        case .startAgent: return "start_agent"
        case .liveVoice: return "live_voice"
        case .backgroundVoice: return "background_voice"
        case .typedDirection: return "typed_direction"
        case .configUpdate: return "config_update"
        case .chatSuggestion: return "chat_suggestion"
        case .generateMedia(let kind): return "generate_media_\(kind.rawValue)"
        }
    }

    public var promptContextText: String {
        switch self {
        case .startAgent:
            return "Before starting the live AI narrator, review how Narratron shares theater inputs with third-party AI providers and choose whether to allow it."
        case .liveVoice:
            return "Before streaming live microphone audio to the AI narrator, review how Narratron shares voice data with third-party AI providers and choose whether to allow it."
        case .backgroundVoice:
            return "Before arming background voice streaming, review how Narratron shares microphone audio with third-party AI providers and choose whether to allow it."
        case .typedDirection:
            return "Before sending typed directions to the AI narrator, review how Narratron shares text prompts with third-party AI providers and choose whether to allow it."
        case .configUpdate:
            return "Before updating theater configuration with natural language, review how Narratron shares your prompt and theater settings with third-party AI providers and choose whether to allow it."
        case .chatSuggestion:
            return "Before submitting an AI suggestion from chat, review how Narratron shares audience suggestions with third-party AI providers and choose whether to allow it."
        case .generateMedia:
            return "Before requesting AI scene, story, or music generation, review how Narratron shares theater context with third-party AI providers and choose whether to allow it."
        }
    }
}

public struct AIDataSharingConsentRecord: Codable, Equatable, Sendable {
    public let version: String
    public let granted: Bool
    public let updatedAt: Date

    public init(version: String, granted: Bool, updatedAt: Date = Date()) {
        self.version = version
        self.granted = granted
        self.updatedAt = updatedAt
    }
}

/// Manages explicit, versioned, per-account+origin user consent for sharing live voice,
/// text directions, AI suggestions, and scene context with third-party AI providers
/// (Apple App Review Guidelines 5.1.1(i) and 5.1.2(i)).
@MainActor
@Observable
public final class AIDataSharingConsentStore {
    public struct Scope: Equatable, Hashable, Sendable {
        public let userID: Int
        public let serverOrigin: String

        public init(userID: Int, serverOrigin: String) {
            self.userID = userID
            self.serverOrigin = serverOrigin
        }

        public init(userID: Int, environment: ServerEnvironment) {
            self.userID = userID
            self.serverOrigin = environment.baseURL.absoluteString
        }
    }

    public let currentVersion: String
    public private(set) var activeScope: Scope?
    public private(set) var record: AIDataSharingConsentRecord?
    public private(set) var consentRevision: Int = 0

    private let userDefaults: UserDefaults
    private let encoder = JSONEncoder()
    private let decoder = JSONDecoder()
    @ObservationIgnored private var revocationObservers: [UUID: @MainActor () -> Void] = [:]

    public init(
        userDefaults: UserDefaults = .standard,
        currentVersion: String = AIDataSharingDisclosure.currentVersion
    ) {
        self.userDefaults = userDefaults
        self.currentVersion = currentVersion
    }

    /// Consent defaults to denied (`false`) until the active account explicitly grants
    /// consent for the current disclosure version.
    public var hasConsent: Bool {
        guard activeScope != nil, let record else { return false }
        return record.granted && record.version == currentVersion
    }

    public var needsReconsentForNewVersion: Bool {
        guard activeScope != nil, let record else { return false }
        return record.granted && record.version != currentVersion
    }

    public var shouldPromptInLobby: Bool {
        activeScope != nil && (record == nil || needsReconsentForNewVersion)
    }

    public var statusLabel: String {
        if hasConsent {
            return "Allowed"
        }
        if needsReconsentForNewVersion {
            return "Update Required"
        }
        if record?.granted == false {
            return "Revoked"
        }
        return "Not Granted"
    }

    public func setActiveAccount(userID: Int?, environment: ServerEnvironment) {
        let nextScope = userID.map { Scope(userID: $0, environment: environment) }
        guard nextScope != activeScope else {
            if let nextScope {
                record = loadRecord(for: nextScope)
            }
            return
        }
        let hadConsentBefore = hasConsent
        activeScope = nextScope
        record = nextScope.flatMap { loadRecord(for: $0) }
        consentRevision += 1
        if hadConsentBefore && !hasConsent {
            notifyRevocationObservers()
        }
    }

    public func grantConsent(at date: Date = Date()) {
        guard let scope = activeScope else { return }
        let next = AIDataSharingConsentRecord(version: currentVersion, granted: true, updatedAt: date)
        saveRecord(next, for: scope)
        record = next
        consentRevision += 1
    }

    public func revokeConsent(at date: Date = Date()) {
        guard let scope = activeScope else { return }
        let next = AIDataSharingConsentRecord(version: currentVersion, granted: false, updatedAt: date)
        saveRecord(next, for: scope)
        record = next
        consentRevision += 1
        notifyRevocationObservers()
    }

    public func clearConsent(userID: Int, environment: ServerEnvironment) {
        let scope = Scope(userID: userID, environment: environment)
        userDefaults.removeObject(forKey: storageKey(for: scope))
        if activeScope == scope {
            let hadConsentBefore = hasConsent
            record = nil
            consentRevision += 1
            if hadConsentBefore {
                notifyRevocationObservers()
            }
        }
    }

    @discardableResult
    public func addRevocationObserver(_ handler: @escaping @MainActor () -> Void) -> UUID {
        let id = UUID()
        revocationObservers[id] = handler
        return id
    }

    public func removeRevocationObserver(_ id: UUID) {
        revocationObservers.removeValue(forKey: id)
    }

    private func notifyRevocationObservers() {
        let handlers = Array(revocationObservers.values)
        for handler in handlers {
            handler()
        }
    }

    private func loadRecord(for scope: Scope) -> AIDataSharingConsentRecord? {
        guard let data = userDefaults.data(forKey: storageKey(for: scope)) else {
            return nil
        }
        return try? decoder.decode(AIDataSharingConsentRecord.self, from: data)
    }

    private func saveRecord(_ record: AIDataSharingConsentRecord, for scope: Scope) {
        if let data = try? encoder.encode(record) {
            userDefaults.set(data, forKey: storageKey(for: scope))
        }
    }

    private func storageKey(for scope: Scope) -> String {
        "narratron.ios.ai_consent.v1.\(scope.serverOrigin).\(scope.userID)"
    }
}
