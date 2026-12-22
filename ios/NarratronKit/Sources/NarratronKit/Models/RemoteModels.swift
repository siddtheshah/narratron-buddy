import Foundation

public struct RemoteMusicStatus: Codable, Equatable, Sendable {
    public let musicID: String?
    public let tracks: [String]
    public let paused: Bool

    enum CodingKeys: String, CodingKey {
        case musicID = "music_id"
        case tracks
        case paused
    }

    public init(musicID: String? = nil, tracks: [String] = [], paused: Bool = false) {
        self.musicID = musicID
        self.tracks = tracks
        self.paused = paused
    }
}

public struct RemoteAgentThought: Codable, Equatable, Sendable {
    public let text: String
    public let time: Double
    public let highlighted: Bool

    public init(text: String = "", time: Double = 0, highlighted: Bool = false) {
        self.text = text
        self.time = time
        self.highlighted = highlighted
    }

    public var isWandering: Bool {
        text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "wandering"
    }

    public var displayText: String {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            return "Waiting for Narratron to think…"
        }
        if isWandering {
            return "Narratron has wandered away. (Try resummoning?)"
        }
        return trimmed
    }
}

public struct RemoteAvatarStatus: Codable, Equatable, Sendable {
    public let enabled: Bool
    public let package: String
    public let action: String?
    public let sequence: Int
    public let time: Double

    public init(
        enabled: Bool = false,
        package: String = "",
        action: String? = nil,
        sequence: Int = 0,
        time: Double = 0
    ) {
        self.enabled = enabled
        self.package = package
        self.action = action
        self.sequence = sequence
        self.time = time
    }

    public var hasValidPackage: Bool {
        enabled
            && !package.isEmpty
            && package.range(of: #"^[a-z0-9][a-z0-9_-]*$"#, options: [.regularExpression, .caseInsensitive]) != nil
    }
}

public struct RemoteDiceResult: Codable, Equatable, Sendable {
    public let tier: String?
    public let notation: String?
    public let total: String?

    enum CodingKeys: String, CodingKey {
        case tier
        case notation
        case total
    }

    public init(tier: String? = nil, notation: String? = nil, total: String? = nil) {
        self.tier = tier
        self.notation = notation
        self.total = total
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        tier = try c.decodeIfPresent(String.self, forKey: .tier)
        notation = try c.decodeIfPresent(String.self, forKey: .notation)
        if let str = try? c.decodeIfPresent(String.self, forKey: .total) {
            total = str
        } else if let num = try? c.decodeIfPresent(Int.self, forKey: .total) {
            total = String(num)
        } else if let dbl = try? c.decodeIfPresent(Double.self, forKey: .total) {
            total = String(dbl)
        } else {
            total = nil
        }
    }
}

public struct RemoteToolActivity: Codable, Equatable, Sendable {
    public var imageGenerating: Bool
    public var animationGenerating: Bool
    public var userActionProcessing: Bool
    public var musicGenerating: Bool
    public var soundEffectGenerating: Bool
    public var diceRolling: Bool
    public var referenceGenerating: Bool
    public var liveReady: Bool
    public var diceResult: RemoteDiceResult?

    enum CodingKeys: String, CodingKey {
        case imageGenerating = "image_generating"
        case animationGenerating = "animation_generating"
        case userActionProcessing = "user_action_processing"
        case musicGenerating = "music_generating"
        case soundEffectGenerating = "sound_effect_generating"
        case diceRolling = "dice_rolling"
        case referenceGenerating = "reference_generating"
        case liveReady = "live_ready"
        case diceResult = "dice_result"
    }

    public init(
        imageGenerating: Bool = false,
        animationGenerating: Bool = false,
        userActionProcessing: Bool = false,
        musicGenerating: Bool = false,
        soundEffectGenerating: Bool = false,
        diceRolling: Bool = false,
        referenceGenerating: Bool = false,
        liveReady: Bool = false,
        diceResult: RemoteDiceResult? = nil
    ) {
        self.imageGenerating = imageGenerating
        self.animationGenerating = animationGenerating
        self.userActionProcessing = userActionProcessing
        self.musicGenerating = musicGenerating
        self.soundEffectGenerating = soundEffectGenerating
        self.diceRolling = diceRolling
        self.referenceGenerating = referenceGenerating
        self.liveReady = liveReady
        self.diceResult = diceResult
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        imageGenerating = try c.decodeIfPresent(Bool.self, forKey: .imageGenerating) ?? false
        animationGenerating = try c.decodeIfPresent(Bool.self, forKey: .animationGenerating) ?? false
        userActionProcessing = try c.decodeIfPresent(Bool.self, forKey: .userActionProcessing) ?? false
        musicGenerating = try c.decodeIfPresent(Bool.self, forKey: .musicGenerating) ?? false
        soundEffectGenerating = try c.decodeIfPresent(Bool.self, forKey: .soundEffectGenerating) ?? false
        diceRolling = try c.decodeIfPresent(Bool.self, forKey: .diceRolling) ?? false
        referenceGenerating = try c.decodeIfPresent(Bool.self, forKey: .referenceGenerating) ?? false
        liveReady = try c.decodeIfPresent(Bool.self, forKey: .liveReady) ?? false
        diceResult = try c.decodeIfPresent(RemoteDiceResult.self, forKey: .diceResult)
    }
}

public struct RemoteStatus: Codable, Equatable, Sendable {
    public let theaterID: String
    public let joinKey: String?
    public let agentRunning: Bool
    public let pinned: Bool
    public let musicPinned: Bool
    public let viewerCollabEnabled: Bool
    public let isAdventureMode: Bool
    public let previewURL: String?
    public let hasGameState: Bool
    public let music: RemoteMusicStatus
    public let committedSceneSpeechGeneration: Int
    public let agentThought: RemoteAgentThought
    public let avatar: RemoteAvatarStatus
    public let toolActivity: RemoteToolActivity
    public let isContributor: Bool
    public let isOwner: Bool
    public let isOrator: Bool

    enum CodingKeys: String, CodingKey {
        case theaterID = "theater_id"
        case joinKey = "join_key"
        case agentRunning = "agent_running"
        case pinned
        case musicPinned = "music_pinned"
        case viewerCollabEnabled = "viewer_collab_enabled"
        case isAdventureMode = "is_adventure_mode"
        case previewURL = "preview_url"
        case gameState = "game_state"
        case music
        case committedSceneSpeechGeneration = "committed_scene_speech_generation"
        case agentThought = "agent_thought"
        case avatar
        case toolActivity = "tool_activity"
        case isContributor = "is_contributor"
        case isOwner = "is_owner"
        case isOrator = "is_orator"
    }

    public init(
        theaterID: String,
        joinKey: String? = nil,
        agentRunning: Bool = false,
        pinned: Bool = false,
        musicPinned: Bool = false,
        viewerCollabEnabled: Bool = false,
        isAdventureMode: Bool = false,
        previewURL: String? = nil,
        hasGameState: Bool = false,
        music: RemoteMusicStatus = RemoteMusicStatus(),
        committedSceneSpeechGeneration: Int = 0,
        agentThought: RemoteAgentThought = RemoteAgentThought(),
        avatar: RemoteAvatarStatus = RemoteAvatarStatus(),
        toolActivity: RemoteToolActivity = RemoteToolActivity(),
        isContributor: Bool = false,
        isOwner: Bool = false,
        isOrator: Bool = false
    ) {
        self.theaterID = theaterID
        self.joinKey = joinKey
        self.agentRunning = agentRunning
        self.pinned = pinned
        self.musicPinned = musicPinned
        self.viewerCollabEnabled = viewerCollabEnabled
        self.isAdventureMode = isAdventureMode
        self.previewURL = previewURL
        self.hasGameState = hasGameState
        self.music = music
        self.committedSceneSpeechGeneration = committedSceneSpeechGeneration
        self.agentThought = agentThought
        self.avatar = avatar
        self.toolActivity = toolActivity
        self.isContributor = isContributor
        self.isOwner = isOwner
        self.isOrator = isOrator
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        theaterID = try c.decode(String.self, forKey: .theaterID)
        joinKey = try c.decodeIfPresent(String.self, forKey: .joinKey)
        agentRunning = try c.decodeIfPresent(Bool.self, forKey: .agentRunning) ?? false
        pinned = try c.decodeIfPresent(Bool.self, forKey: .pinned) ?? false
        musicPinned = try c.decodeIfPresent(Bool.self, forKey: .musicPinned) ?? false
        viewerCollabEnabled = try c.decodeIfPresent(Bool.self, forKey: .viewerCollabEnabled) ?? false
        isAdventureMode = try c.decodeIfPresent(Bool.self, forKey: .isAdventureMode) ?? false
        previewURL = try c.decodeIfPresent(String.self, forKey: .previewURL)
        hasGameState = (try? c.decodeIfPresent(JSONValue.self, forKey: .gameState)) != nil
            && (try? c.decodeIfPresent(JSONValue.self, forKey: .gameState)) != .null
        music = try c.decodeIfPresent(RemoteMusicStatus.self, forKey: .music) ?? RemoteMusicStatus()
        committedSceneSpeechGeneration = try c.decodeIfPresent(Int.self, forKey: .committedSceneSpeechGeneration) ?? 0
        agentThought = try c.decodeIfPresent(RemoteAgentThought.self, forKey: .agentThought) ?? RemoteAgentThought()
        avatar = try c.decodeIfPresent(RemoteAvatarStatus.self, forKey: .avatar) ?? RemoteAvatarStatus()
        toolActivity = try c.decodeIfPresent(RemoteToolActivity.self, forKey: .toolActivity) ?? RemoteToolActivity()
        isContributor = try c.decodeIfPresent(Bool.self, forKey: .isContributor) ?? false
        isOwner = try c.decodeIfPresent(Bool.self, forKey: .isOwner) ?? false
        isOrator = try c.decodeIfPresent(Bool.self, forKey: .isOrator) ?? false
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(theaterID, forKey: .theaterID)
        try c.encodeIfPresent(joinKey, forKey: .joinKey)
        try c.encode(agentRunning, forKey: .agentRunning)
        try c.encode(pinned, forKey: .pinned)
        try c.encode(musicPinned, forKey: .musicPinned)
        try c.encode(viewerCollabEnabled, forKey: .viewerCollabEnabled)
        try c.encode(isAdventureMode, forKey: .isAdventureMode)
        try c.encodeIfPresent(previewURL, forKey: .previewURL)
        try c.encode(music, forKey: .music)
        try c.encode(committedSceneSpeechGeneration, forKey: .committedSceneSpeechGeneration)
        try c.encode(agentThought, forKey: .agentThought)
        try c.encode(avatar, forKey: .avatar)
        try c.encode(toolActivity, forKey: .toolActivity)
        try c.encode(isContributor, forKey: .isContributor)
        try c.encode(isOwner, forKey: .isOwner)
        try c.encode(isOrator, forKey: .isOrator)
    }
}

public enum OratorActionKind: String, Codable, Sendable {
    case previousImage = "previous_image"
    case nextImage = "next_image"
    case toggleCanvasPin = "toggle_canvas_pin"
    case newImage = "new_image"
    case previousMusic = "previous_music"
    case nextMusic = "next_music"
    case toggleMusicPin = "toggle_music_pin"
    case newMusic = "new_music"
    case updateStory = "update_story"
    case updateUI = "update_ui"

    /// Whether invoking this orator action transmits context/requests to third-party AI providers.
    public var requiresAIDataSharingConsent: Bool {
        switch self {
        case .newImage, .newMusic, .updateStory, .updateUI:
            return true
        case .previousImage, .nextImage, .toggleCanvasPin, .previousMusic, .nextMusic, .toggleMusicPin:
            return false
        }
    }
}

public enum VisualAssetKind: String, CaseIterable, Sendable {
    case scenes
    case characters
    case animations

    public var title: String {
        switch self {
        case .scenes: return "Scenes"
        case .characters: return "Character references"
        case .animations: return "Animations"
        }
    }

    public var pushIDKey: String {
        switch self {
        case .scenes: return "scene_id"
        case .characters: return "character_id"
        case .animations: return "id"
        }
    }

    public var emptyMessage: String {
        switch self {
        case .scenes: return "No scenes available."
        case .characters: return "No character references available."
        case .animations: return "No animations available."
        }
    }
}

public struct RemoteSceneAsset: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let url: String?
    public let imageURL: String?
    public let description: String?

    enum CodingKeys: String, CodingKey {
        case id
        case name
        case url
        case imageURL = "image_url"
        case description
    }

    public var mediaPath: String? {
        url ?? imageURL
    }

    public var isVideo: Bool {
        guard let mediaPath else { return false }
        return mediaPath.range(of: #"\.(mp4|webm)(?:[?#]|$)"#, options: [.regularExpression, .caseInsensitive]) != nil
    }
}

public struct RemoteMusicTrack: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let url: String?
}

public struct RemotePlaylistGroup: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let tracks: [RemoteMusicTrack]

    public init(id: String, name: String, tracks: [RemoteMusicTrack] = []) {
        self.id = id
        self.name = name
        self.tracks = tracks
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        name = try c.decode(String.self, forKey: .name)
        tracks = try c.decodeIfPresent([RemoteMusicTrack].self, forKey: .tracks) ?? []
    }
}

public struct BatonUser: Codable, Equatable, Identifiable, Sendable {
    public let id: Int
    public let username: String?
    public let displayNameField: String?
    public let name: String?

    enum CodingKeys: String, CodingKey {
        case id
        case username
        case displayNameField = "display_name"
        case name
    }

    public var displayName: String {
        let trimmed = displayNameField?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !trimmed.isEmpty {
            return trimmed
        }
        return username ?? name ?? "\(id)"
    }

    public var formattedLabel: String {
        let trimmed = displayNameField?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let handle = username?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !trimmed.isEmpty && trimmed != handle {
            return trimmed
        }
        return "@\(handle.isEmpty ? (name ?? "\(id)") : handle)"
    }

    public init(id: Int, username: String? = nil, displayName: String? = nil, name: String? = nil) {
        self.id = id
        self.username = username
        self.displayNameField = displayName
        self.name = name
    }
}

public struct BatonRequest: Codable, Equatable, Sendable {
    public let targetUserID: Int
    public let targetUsername: String?
    public let timeoutSeconds: Int?
    public let expiresAt: String?

    enum CodingKeys: String, CodingKey {
        case targetUserID = "target_user_id"
        case targetUsername = "target_username"
        case timeoutSeconds = "timeout_seconds"
        case expiresAt = "expires_at"
    }

    public init(targetUserID: Int, targetUsername: String? = nil, timeoutSeconds: Int? = 30, expiresAt: String? = nil) {
        self.targetUserID = targetUserID
        self.targetUsername = targetUsername
        self.timeoutSeconds = timeoutSeconds
        self.expiresAt = expiresAt
    }

    public var expirationDate: Date? {
        guard let expiresAt else { return nil }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = formatter.date(from: expiresAt) { return date }
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.date(from: expiresAt)
    }
}

public struct BatonState: Codable, Equatable, Sendable {
    public let owner: BatonUser?
    public let activeOrator: BatonUser?
    public let contributors: [BatonUser]
    public let activeViewers: [BatonUser]
    public let batonRequest: BatonRequest?
    public let detail: String?

    enum CodingKeys: String, CodingKey {
        case owner
        case activeOrator = "active_orator"
        case contributors
        case activeViewers = "active_viewers"
        case batonRequest = "baton_request"
        case detail
    }

    public init(
        owner: BatonUser? = nil,
        activeOrator: BatonUser? = nil,
        contributors: [BatonUser] = [],
        activeViewers: [BatonUser] = [],
        batonRequest: BatonRequest? = nil,
        detail: String? = nil
    ) {
        self.owner = owner
        self.activeOrator = activeOrator
        self.contributors = contributors
        self.activeViewers = activeViewers
        self.batonRequest = batonRequest
        self.detail = detail
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        owner = try c.decodeIfPresent(BatonUser.self, forKey: .owner)
        activeOrator = try c.decodeIfPresent(BatonUser.self, forKey: .activeOrator)
        contributors = try c.decodeIfPresent([BatonUser].self, forKey: .contributors) ?? []
        activeViewers = try c.decodeIfPresent([BatonUser].self, forKey: .activeViewers) ?? []
        batonRequest = try c.decodeIfPresent(BatonRequest.self, forKey: .batonRequest)
        detail = try c.decodeIfPresent(String.self, forKey: .detail)
    }
}

public struct ChatMessageItem: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let author: String
    public let text: String
    public let type: String?
    public let status: String?
    public let profileColor: String?
    public let profileUsername: String?

    enum CodingKeys: String, CodingKey {
        case author
        case text
        case type
        case status
        case profileColor = "profile_color"
        case profileUsername = "profile_username"
    }

    public init(
        id: String = UUID().uuidString,
        author: String,
        text: String,
        type: String? = nil,
        status: String? = nil,
        profileColor: String? = nil,
        profileUsername: String? = nil
    ) {
        self.id = id
        self.author = author
        self.text = text
        self.type = type
        self.status = status
        self.profileColor = profileColor
        self.profileUsername = profileUsername
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let decodedAuthor = try c.decodeIfPresent(String.self, forKey: .author) ?? "Narratron"
        let decodedText = try c.decodeIfPresent(String.self, forKey: .text) ?? ""
        let decodedType = try c.decodeIfPresent(String.self, forKey: .type)
        let decodedStatus = try c.decodeIfPresent(String.self, forKey: .status)
        self.author = decodedAuthor
        self.text = decodedText
        self.type = decodedType
        self.status = decodedStatus
        self.profileColor = try c.decodeIfPresent(String.self, forKey: .profileColor)
        self.profileUsername = try c.decodeIfPresent(String.self, forKey: .profileUsername)
        self.id = "\(decodedAuthor)|\(decodedType ?? "")|\(decodedStatus ?? "")|\(decodedText)"
    }
}

public struct ChatSuggestionSummary: Codable, Equatable, Identifiable, Sendable {
    public let author: String
    public let text: String?
    public let upvoteCount: Int
    public let upvoters: [String]

    public var id: String { author }

    enum CodingKeys: String, CodingKey {
        case author
        case text
        case upvoteCount = "upvote_count"
        case upvoters
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        author = try c.decode(String.self, forKey: .author)
        text = try c.decodeIfPresent(String.self, forKey: .text)
        upvoteCount = try c.decodeIfPresent(Int.self, forKey: .upvoteCount) ?? 1
        upvoters = try c.decodeIfPresent([String].self, forKey: .upvoters) ?? []
    }
}

public struct StoryLogDieRoll: Codable, Equatable, Sendable {
    public let notation: String?
    public let total: String?
    public let tier: String?
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case notation, total, tier, reason
    }

    public init(notation: String? = nil, total: String? = nil, tier: String? = nil, reason: String? = nil) {
        self.notation = notation
        self.total = total
        self.tier = tier
        self.reason = reason
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        notation = try c.decodeIfPresent(String.self, forKey: .notation)
        if let str = try? c.decodeIfPresent(String.self, forKey: .total) {
            total = str
        } else if let num = try? c.decodeIfPresent(Int.self, forKey: .total) {
            total = String(num)
        } else if let dbl = try? c.decodeIfPresent(Double.self, forKey: .total) {
            total = String(dbl)
        } else {
            total = nil
        }
        tier = try c.decodeIfPresent(String.self, forKey: .tier)
        reason = try c.decodeIfPresent(String.self, forKey: .reason)
    }

    public var formattedSummary: String {
        let base = "🎲 \(notation ?? "Roll"): \(total ?? "")"
        let tierPart = tier.map { " (\($0))" } ?? ""
        let reasonPart = reason.map { " - \($0)" } ?? ""
        return base + tierPart + reasonPart
    }
}

public struct StoryLogDialogueLine: Codable, Equatable, Sendable {
    public let speaker: String?
    public let text: String?
}

public struct StoryLogOutput: Codable, Equatable, Sendable {
    public let dieRolls: [StoryLogDieRoll]
    public let narration: String?
    public let dialogue: [StoryLogDialogueLine]

    enum CodingKeys: String, CodingKey {
        case dieRolls = "die_rolls"
        case narration
        case dialogue
    }

    public init(
        dieRolls: [StoryLogDieRoll] = [],
        narration: String? = nil,
        dialogue: [StoryLogDialogueLine] = []
    ) {
        self.dieRolls = dieRolls
        self.narration = narration
        self.dialogue = dialogue
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        dieRolls = (try? c.decodeIfPresent([StoryLogDieRoll?].self, forKey: .dieRolls))?.compactMap { $0 } ?? []
        narration = try c.decodeIfPresent(String.self, forKey: .narration)
        dialogue = (try? c.decodeIfPresent([StoryLogDialogueLine?].self, forKey: .dialogue))?.compactMap { $0 } ?? []
    }
}

public struct StoryLogEntry: Codable, Equatable, Sendable {
    public let type: String?
    public let timestamp: String?
    public let action: String?
    public let result: StoryLogDieRoll?
    public let output: StoryLogOutput?

    enum CodingKeys: String, CodingKey {
        case type, timestamp, action, result, output
    }

    public init(
        type: String? = nil,
        timestamp: String? = nil,
        action: String? = nil,
        result: StoryLogDieRoll? = nil,
        output: StoryLogOutput? = nil
    ) {
        self.type = type
        self.timestamp = timestamp
        self.action = action
        self.result = result
        self.output = output
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        type = try c.decodeIfPresent(String.self, forKey: .type)
        if let str = try? c.decodeIfPresent(String.self, forKey: .timestamp) {
            timestamp = str
        } else if let num = try? c.decodeIfPresent(Double.self, forKey: .timestamp) {
            timestamp = String(num)
        } else {
            timestamp = nil
        }
        action = try c.decodeIfPresent(String.self, forKey: .action)
        result = try c.decodeIfPresent(StoryLogDieRoll.self, forKey: .result)
        output = try c.decodeIfPresent(StoryLogOutput.self, forKey: .output)
    }
}

public struct StoryLogTurn: Equatable, Identifiable, Sendable {
    public let id: Int
    public var action: StoryLogEntry?
    public var plan: StoryLogEntry?

    public init(id: Int, action: StoryLogEntry?, plan: StoryLogEntry?) {
        self.id = id
        self.action = action
        self.plan = plan
    }

    public static func parseJSONL(_ rawText: String) -> [StoryLogTurn] {
        let decoder = JSONDecoder()
        let entries: [StoryLogEntry] = rawText
            .split(whereSeparator: \.isNewline)
            .compactMap { line in
                let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty, let data = trimmed.data(using: .utf8) else { return nil }
                return try? decoder.decode(StoryLogEntry.self, from: data)
            }

        var turns: [StoryLogTurn] = []
        for entry in entries {
            if entry.type == "user_action" {
                turns.append(StoryLogTurn(id: turns.count, action: entry, plan: nil))
            } else if let idx = turns.lastIndex(where: { $0.plan == nil && $0.action != nil }) {
                turns[idx].plan = entry
            } else {
                turns.append(StoryLogTurn(id: turns.count, action: nil, plan: entry))
            }
        }
        return turns
    }
}

public struct StageLatestState: Codable, Equatable, Sendable {
    public let latest: String?
    public let narration: String?
    public let sceneDialogue: [StoryLogDialogueLine]
    public let animationURL: String?
    public let animationLoop: Bool
    public let agentRunning: Bool

    enum CodingKeys: String, CodingKey {
        case latest
        case narration
        case sceneDialogue = "scene_dialogue"
        case animation
        case agentRunning = "agent_running"
    }

    struct AnimationPayload: Codable {
        let url: String?
        let loop: Bool?

        enum CodingKeys: String, CodingKey {
            case url = "video_url"
            case loop
        }
    }

    public init(
        latest: String? = nil,
        narration: String? = nil,
        sceneDialogue: [StoryLogDialogueLine] = [],
        animationURL: String? = nil,
        animationLoop: Bool = false,
        agentRunning: Bool = false
    ) {
        self.latest = latest
        self.narration = narration
        self.sceneDialogue = sceneDialogue
        self.animationURL = animationURL
        self.animationLoop = animationLoop
        self.agentRunning = agentRunning
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        latest = try c.decodeIfPresent(String.self, forKey: .latest)
        narration = try c.decodeIfPresent(String.self, forKey: .narration)
        sceneDialogue = try c.decodeIfPresent([StoryLogDialogueLine].self, forKey: .sceneDialogue) ?? []
        let anim = try c.decodeIfPresent(AnimationPayload.self, forKey: .animation)
        animationURL = anim?.url
        animationLoop = anim?.loop ?? false
        agentRunning = try c.decodeIfPresent(Bool.self, forKey: .agentRunning) ?? false
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encodeIfPresent(latest, forKey: .latest)
        try c.encodeIfPresent(narration, forKey: .narration)
        try c.encode(sceneDialogue, forKey: .sceneDialogue)
        if let animationURL {
            try c.encode(AnimationPayload(url: animationURL, loop: animationLoop), forKey: .animation)
        }
        try c.encode(agentRunning, forKey: .agentRunning)
    }
}

public struct CanvasStateSocketEvent: Codable, Equatable, Sendable {
    public let type: String?
    public let domains: [String]?
    public let audioURL: String?
    public let speechGeneration: Int?

    enum CodingKeys: String, CodingKey {
        case type
        case domains
        case audioURL = "audio_url"
        case speechGeneration = "speech_generation"
    }
}

public struct DoodleSocketEvent: Codable, Equatable, Sendable {
    public let type: String?
    public let batonState: BatonState?
    public let activeViewers: [BatonUser]?

    enum CodingKeys: String, CodingKey {
        case type
        case batonState = "baton_state"
        case activeViewers = "active_viewers"
    }
}

public struct AgentSocketEvent: Codable, Equatable, Sendable {
    public let type: String?
    public let detail: String?
    public let setupComplete: Bool?
}

public enum TheaterReportType: String, CaseIterable, Identifiable, Sendable {
    case harmfulContent = "harmful_content"
    case harassment = "harassment"
    case sexualContent = "sexual_content"
    case illegalContent = "illegal_content"
    case other = "other"
    case bug = "bug"
    case suggestion = "suggestion"

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .harmfulContent: return "Harmful content"
        case .harassment: return "Harassment or bullying"
        case .sexualContent: return "Inappropriate sexual content"
        case .illegalContent: return "Illegal content"
        case .other: return "Other"
        case .bug: return "Bug report"
        case .suggestion: return "Improvement suggestion"
        }
    }

    public var isFeedback: Bool {
        self == .bug || self == .suggestion
    }

    public var descriptionText: String {
        isFeedback
            ? "Your feedback will be saved with this theater as context."
            : "Malicious activity reports include a theater snapshot for review."
    }

    public var placeholderText: String {
        switch self {
        case .bug:
            return "Steps to reproduce, what you expected, and what happened instead."
        case .suggestion:
            return "Describe your idea and how it would help."
        default:
            return "Describe the activity you want us to review."
        }
    }

    public static let contentReasons: [TheaterReportType] = [
        .harmfulContent,
        .harassment,
        .sexualContent,
        .illegalContent,
        .other,
    ]

    public static let feedbackCategories: [TheaterReportType] = [
        .bug,
        .suggestion,
    ]
}

public struct TheaterReportResponse: Codable, Equatable, Sendable {
    public let status: String
    public let reportID: Int

    enum CodingKeys: String, CodingKey {
        case status
        case reportID = "report_id"
    }
}

public enum JSONValue: Codable, Equatable, Sendable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case object([String: JSONValue])
    case array([JSONValue])
    case null

    public init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let b = try? container.decode(Bool.self) {
            self = .bool(b)
        } else if let n = try? container.decode(Double.self) {
            self = .number(n)
        } else if let s = try? container.decode(String.self) {
            self = .string(s)
        } else if let arr = try? container.decode([JSONValue].self) {
            self = .array(arr)
        } else if let dict = try? container.decode([String: JSONValue].self) {
            self = .object(dict)
        } else {
            self = .null
        }
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let s): try container.encode(s)
        case .number(let n): try container.encode(n)
        case .bool(let b): try container.encode(b)
        case .object(let d): try container.encode(d)
        case .array(let a): try container.encode(a)
        case .null: try container.encodeNil()
        }
    }

    public var displayString: String {
        switch self {
        case .string(let s):
            return s
        case .number(let n):
            if n.rounded(.towardZero) == n {
                return String(Int(n))
            }
            return String(n)
        case .bool(let b):
            return b ? "true" : "false"
        case .array(let items):
            return "[\(items.map(\.displayString).joined(separator: ", "))]"
        case .object(let dict):
            let pairs = dict.keys.sorted().map { key in
                "\(key): \(dict[key]?.displayString ?? "null")"
            }
            return "{\(pairs.joined(separator: ", "))}"
        case .null:
            return "none"
        }
    }
}

public struct TheaterSetting: Decodable, Equatable, Identifiable, Sendable {
    public enum Kind: String, Decodable, Sendable {
        case toggle, text, multiline, number, choice
    }

    public let path: String
    public let title: String
    public let group: String
    public let kind: Kind
    public let description: String
    public let choices: [String]
    public let value: JSONValue

    public var id: String { path }

    public func matches(_ query: String) -> Bool {
        let terms = query.split(whereSeparator: \.isWhitespace)
        let words = path.replacingOccurrences(of: "_", with: " ").replacingOccurrences(of: ".", with: " ")
        let searchableText = [title, group, description, path, words].joined(separator: " ")
        return terms.allSatisfy { searchableText.localizedStandardContains($0) }
    }
}

public struct TheaterConfigChange: Codable, Equatable, Identifiable, Sendable {
    public let path: String
    public let oldValue: JSONValue?
    public let newValue: JSONValue?

    public var id: String { path }

    enum CodingKeys: String, CodingKey {
        case path
        case oldValue = "old_value"
        case newValue = "new_value"
    }

    public init(path: String, oldValue: JSONValue? = nil, newValue: JSONValue? = nil) {
        self.path = path
        self.oldValue = oldValue
        self.newValue = newValue
    }
}

public struct TheaterConfigUpdateResponse: Codable, Equatable, Sendable {
    public let status: String
    public let theaterID: String
    public let changed: Bool
    public let summary: String
    public let changes: [TheaterConfigChange]
    public let configYAML: String
    public let creditsCharged: Double
    public let credits: Double

    enum CodingKeys: String, CodingKey {
        case status
        case theaterID = "theater_id"
        case changed
        case summary
        case changes
        case configYAML = "config_yaml"
        case creditsCharged = "credits_charged"
        case credits
    }

    public init(
        status: String,
        theaterID: String,
        changed: Bool,
        summary: String,
        changes: [TheaterConfigChange],
        configYAML: String,
        creditsCharged: Double,
        credits: Double
    ) {
        self.status = status
        self.theaterID = theaterID
        self.changed = changed
        self.summary = summary
        self.changes = changes
        self.configYAML = configYAML
        self.creditsCharged = creditsCharged
        self.credits = credits
    }
}
