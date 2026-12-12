import Foundation

public struct BlockedUser: Codable, Equatable, Identifiable, Sendable {
    public let userID: Int
    public let username: String
    public let displayName: String?
    public let blockedAt: String

    public var id: Int { userID }

    public var effectiveDisplayName: String {
        let trimmed = displayName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return trimmed.isEmpty ? username : trimmed
    }

    enum CodingKeys: String, CodingKey {
        case userID = "user_id"
        case username
        case displayName = "display_name"
        case blockedAt = "blocked_at"
    }

    public init(userID: Int, username: String, displayName: String? = nil, blockedAt: String) {
        self.userID = userID
        self.username = username
        self.displayName = displayName
        self.blockedAt = blockedAt
    }
}

public struct BlockedUsersResponse: Codable, Equatable, Sendable {
    public let blockedUsers: [BlockedUser]

    enum CodingKeys: String, CodingKey {
        case blockedUsers = "blocked_users"
    }

    public init(blockedUsers: [BlockedUser]) {
        self.blockedUsers = blockedUsers
    }
}

public struct BlockUserResponse: Codable, Equatable, Sendable {
    public let status: String
    public let blockedUser: BlockedUser

    enum CodingKeys: String, CodingKey {
        case status
        case blockedUser = "blocked_user"
    }

    public init(status: String, blockedUser: BlockedUser) {
        self.status = status
        self.blockedUser = blockedUser
    }
}

public extension ChatMessageItem {
    /// Returns true if the message was authored by any lowercased username in `blockedUsernames`.
    func isFromBlockedUser(_ blockedUsernames: Set<String>) -> Bool {
        guard !blockedUsernames.isEmpty else { return false }
        if let profileUsername,
           !profileUsername.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
           blockedUsernames.contains(profileUsername.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()) {
            return true
        }
        let normalizedAuthor = author.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return !normalizedAuthor.isEmpty && blockedUsernames.contains(normalizedAuthor)
    }

    /// Returns the authenticated username that can be blocked from this chat message, if applicable.
    func blockableUsername(currentUsername: String?) -> String? {
        guard type != "user_help" else { return nil }
        let candidate = (profileUsername ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !candidate.isEmpty else { return nil }
        let lowered = candidate.lowercased()
        if lowered == "narratron" || lowered == "agent" {
            return nil
        }
        if let current = currentUsername?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           lowered == current {
            return nil
        }
        return candidate
    }
}
