import Foundation

public struct TheaterSummary: Codable, Equatable, Identifiable, Sendable {
    public let theaterID: String
    public let name: String
    public let status: String
    public let joinKey: String
    public let createdAt: String
    public let lastUsedAt: String
    public let isOwner: Bool

    public var id: String { theaterID }

    enum CodingKeys: String, CodingKey {
        case theaterID = "theater_id"
        case name
        case status
        case joinKey = "join_key"
        case createdAt = "created_at"
        case lastUsedAt = "last_used_at"
        case isOwner = "is_owner"
    }

    public init(
        theaterID: String,
        name: String,
        status: String = "created",
        joinKey: String = "",
        createdAt: String = "",
        lastUsedAt: String = "",
        isOwner: Bool = true
    ) {
        self.theaterID = theaterID
        self.name = name
        self.status = status
        self.joinKey = joinKey
        self.createdAt = createdAt
        self.lastUsedAt = lastUsedAt
        self.isOwner = isOwner
    }
}

public struct FriendTheater: Codable, Equatable, Identifiable, Sendable {
    public let theaterID: String
    public let name: String
    public let ownerUsername: String?
    public let joinKey: String?
    public let agentRunning: Bool?

    public var id: String { theaterID }

    enum CodingKeys: String, CodingKey {
        case theaterID = "theater_id"
        case name
        case ownerUsername = "owner_username"
        case joinKey = "join_key"
        case agentRunning = "agent_running"
    }
}

public struct ResolveJoinKeyResponse: Codable, Equatable, Sendable {
    public let status: String
    public let theaterID: String
    public let name: String
    public let userID: Int?

    enum CodingKeys: String, CodingKey {
        case status
        case theaterID = "theater_id"
        case name
        case userID = "user_id"
    }
}

public struct AdventureSummary: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let description: String?
    public let coverURL: String?

    enum CodingKeys: String, CodingKey {
        case id
        case name
        case title
        case adventureID = "adventure_id"
        case description
        case coverURL = "cover_url"
    }

    public init(id: String, name: String, description: String? = nil, coverURL: String? = nil) {
        self.id = id
        self.name = name
        self.description = description
        self.coverURL = coverURL
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let resolvedID = try container.decodeIfPresent(String.self, forKey: .id)
            ?? container.decodeIfPresent(String.self, forKey: .adventureID)
            ?? UUID().uuidString
        let resolvedName = try container.decodeIfPresent(String.self, forKey: .name)
            ?? container.decodeIfPresent(String.self, forKey: .title)
            ?? resolvedID
        self.id = resolvedID
        self.name = resolvedName
        self.description = try container.decodeIfPresent(String.self, forKey: .description)
        self.coverURL = try container.decodeIfPresent(String.self, forKey: .coverURL)
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(id, forKey: .id)
        try container.encode(name, forKey: .name)
        try container.encodeIfPresent(description, forKey: .description)
        try container.encodeIfPresent(coverURL, forKey: .coverURL)
    }
}

public struct DeployAdventureResponse: Codable, Equatable, Sendable {
    public let theaterID: String
    public let name: String?
    public let joinKey: String?

    enum CodingKeys: String, CodingKey {
        case theaterID = "theater_id"
        case name
        case joinKey = "join_key"
    }
}
