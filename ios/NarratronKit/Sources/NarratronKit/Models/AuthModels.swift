import Foundation

public struct AuthUser: Codable, Equatable, Identifiable, Sendable {
    public let id: Int
    public let username: String
    public let displayName: String?
    public let email: String?
    public let credits: Double?
    public let profileColor: String?
    public let micSensitivity: Double?

    public var effectiveDisplayName: String {
        let trimmed = displayName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return trimmed.isEmpty ? username : trimmed
    }

    enum CodingKeys: String, CodingKey {
        case id
        case username
        case displayName = "display_name"
        case email
        case credits
        case profileColor = "profile_color"
        case micSensitivity = "mic_sensitivity"
    }

    public init(
        id: Int,
        username: String,
        displayName: String? = nil,
        email: String? = nil,
        credits: Double? = nil,
        profileColor: String? = nil,
        micSensitivity: Double? = nil
    ) {
        self.id = id
        self.username = username
        self.displayName = displayName
        self.email = email
        self.credits = credits
        self.profileColor = profileColor
        self.micSensitivity = micSensitivity
    }
}

public struct AuthMeResponse: Codable, Equatable, Sendable {
    public let authenticated: Bool
    public let user: AuthUser?
    public let useRicky0123VAD: Bool?
    public let testingUseLocal: Bool?
    public let serverRunID: String?

    enum CodingKeys: String, CodingKey {
        case authenticated
        case user
        case useRicky0123VAD = "use_ricky0123_vad"
        case testingUseLocal = "testing_use_local"
        case serverRunID = "server_run_id"
    }
}

public struct AuthSessionResponse: Codable, Equatable, Sendable {
    public let status: String
    public let user: AuthUser
    public let authToken: String?

    enum CodingKeys: String, CodingKey {
        case status
        case user
        case authToken = "auth_token"
    }
}

public struct LoginPayload: Codable, Sendable {
    public let usernameOrEmail: String
    public let password: String

    enum CodingKeys: String, CodingKey {
        case usernameOrEmail = "username_or_email"
        case password
    }

    public init(usernameOrEmail: String, password: String) {
        self.usernameOrEmail = usernameOrEmail
        self.password = password
    }
}

public struct RegisterPayload: Codable, Sendable {
    public let username: String
    public let email: String
    public let password: String
    public let ageAttested: Bool

    enum CodingKeys: String, CodingKey {
        case username
        case email
        case password
        case ageAttested = "age_attested"
    }

    public init(username: String, email: String, password: String, ageAttested: Bool) {
        self.username = username
        self.email = email
        self.password = password
        self.ageAttested = ageAttested
    }
}

public struct ForgotPasswordResponse: Codable, Equatable, Sendable {
    public let status: String
    public let message: String
}

public struct MicSensitivityResponse: Codable, Equatable, Sendable {
    public let status: String
    public let authenticated: Bool
    public let micSensitivity: Double

    enum CodingKeys: String, CodingKey {
        case status
        case authenticated
        case micSensitivity = "mic_sensitivity"
    }
}
