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

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let theaterID = try container.decode(String.self, forKey: .theaterID)
        self.init(
            theaterID: theaterID,
            name: try container.decodeIfPresent(String.self, forKey: .name) ?? theaterID,
            status: try container.decodeIfPresent(String.self, forKey: .status) ?? "created",
            joinKey: try container.decodeIfPresent(String.self, forKey: .joinKey) ?? "",
            createdAt: try container.decodeIfPresent(String.self, forKey: .createdAt) ?? "",
            lastUsedAt: try container.decodeIfPresent(String.self, forKey: .lastUsedAt) ?? "",
            isOwner: try container.decodeIfPresent(Bool.self, forKey: .isOwner) ?? true
        )
    }
}

public struct FriendTheater: Codable, Equatable, Identifiable, Sendable {
    public let theaterID: String
    public let name: String
    public let ownerUsername: String?
    public let ownerDisplayName: String?
    public let joinKey: String?
    public let online: Bool?

    public var id: String { theaterID }

    public var effectiveOwnerDisplayName: String? {
        let trimmed = ownerDisplayName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !trimmed.isEmpty {
            return trimmed
        }
        return ownerUsername
    }

    enum CodingKeys: String, CodingKey {
        case theaterID = "theater_id"
        case name
        case ownerUsername = "username"
        case ownerDisplayName = "display_name"
        case joinKey = "join_key"
        case online
    }
}

public struct JoinFriendTheaterResponse: Decodable, Sendable {
    public let theaterID: String

    enum CodingKeys: String, CodingKey {
        case theaterID = "theater_id"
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

public enum AdventureVote: String, Codable, Sendable {
    case up, down
}

public struct AdventureScore: Codable, Equatable, Sendable {
    public let score: Int
    public let myVote: Int

    enum CodingKeys: String, CodingKey {
        case score
        case myVote = "my_vote"
    }
}

public struct AdventureSummary: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let description: String?
    public let coverURL: String?
    public let ageRating: Int
    public let iosRecommended: Bool
    public var votes = AdventureScore(score: 0, myVote: 0)
    public let tags: [String]

    public var ageRatingBadgeText: String {
        "\(ageRating)+"
    }

    public var isRecommendedForIOS: Bool {
        iosRecommended || tags.contains("ios_recommended")
    }

    enum CodingKeys: String, CodingKey {
        case id
        case name
        case title
        case adventureID = "adventure_id"
        case description
        case coverURL = "cover_url"
        case ageRating = "age_rating"
        case iosRecommended = "ios_recommended"
        case score
        case myVote = "my_vote"
        case tags
    }

    public init(
        id: String,
        name: String,
        description: String? = nil,
        coverURL: String? = nil,
        ageRating: Int = 13,
        iosRecommended: Bool = false,
        tags: [String] = []
    ) {
        self.id = id
        self.name = name
        self.description = description
        self.coverURL = coverURL
        self.ageRating = ageRating
        self.iosRecommended = iosRecommended
        self.tags = tags
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let resolvedID = try container.decodeIfPresent(String.self, forKey: .id)
            ?? container.decodeIfPresent(String.self, forKey: .adventureID)
            ?? UUID().uuidString
        let resolvedName = try container.decodeIfPresent(String.self, forKey: .name)
            ?? container.decodeIfPresent(String.self, forKey: .title)
            ?? resolvedID
        let decodedAgeRating = try container.decode(Int.self, forKey: .ageRating)
        guard decodedAgeRating > 0 else {
            throw DecodingError.dataCorruptedError(
                forKey: .ageRating,
                in: container,
                debugDescription: "age_rating must be a positive integer."
            )
        }
        self.id = resolvedID
        self.name = resolvedName
        self.description = try container.decodeIfPresent(String.self, forKey: .description)
        self.coverURL = try container.decodeIfPresent(String.self, forKey: .coverURL)
        self.ageRating = decodedAgeRating
        self.iosRecommended = try container.decodeIfPresent(Bool.self, forKey: .iosRecommended) ?? false
        self.votes = AdventureScore(
            score: try container.decodeIfPresent(Int.self, forKey: .score) ?? 0,
            myVote: try container.decodeIfPresent(Int.self, forKey: .myVote) ?? 0
        )
        self.tags = try container.decodeIfPresent([String].self, forKey: .tags) ?? []
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(id, forKey: .id)
        try container.encode(name, forKey: .name)
        try container.encodeIfPresent(description, forKey: .description)
        try container.encodeIfPresent(coverURL, forKey: .coverURL)
        try container.encode(ageRating, forKey: .ageRating)
        try container.encode(iosRecommended, forKey: .iosRecommended)
        try container.encode(votes.score, forKey: .score)
        try container.encode(votes.myVote, forKey: .myVote)
        try container.encode(tags, forKey: .tags)
    }
}

public extension Sequence where Element == AdventureSummary {
    var iosRecommendedOnly: [AdventureSummary] {
        filter(\.isRecommendedForIOS)
    }
}

public struct DeployTheaterResponse: Decodable, Equatable, Sendable {
    public let theaterID: String
    public let theater: TheaterSummary?

    enum CodingKeys: String, CodingKey {
        case theaterID = "theater_id"
        case theater
    }
}
