import Foundation
import Security

public protocol TokenStore: Sendable {
    func saveToken(_ token: String, forServer serverOrigin: String) throws
    func loadToken(forServer serverOrigin: String) -> String?
    func deleteToken(forServer serverOrigin: String)
}

public enum KeychainError: Error, LocalizedError {
    case unexpectedStatus(OSStatus)

    public var errorDescription: String? {
        switch self {
        case .unexpectedStatus(let status):
            return "Keychain operation failed with status \(status)."
        }
    }
}

public final class KeychainTokenStore: TokenStore, @unchecked Sendable {
    private let service: String

    public init(service: String = "app.narratron.mobile.auth") {
        self.service = service
    }

    public func saveToken(_ token: String, forServer serverOrigin: String) throws {
        let data = Data(token.utf8)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: serverOrigin,
        ]
        SecItemDelete(query as CFDictionary)

        var attributes = query
        attributes[kSecValueData as String] = data
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status = SecItemAdd(attributes as CFDictionary, nil)
        guard status == errSecSuccess else {
            throw KeychainError.unexpectedStatus(status)
        }
    }

    public func loadToken(forServer serverOrigin: String) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: serverOrigin,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        guard status == errSecSuccess, let data = result as? Data else {
            return nil
        }
        return String(data: data, encoding: .utf8)
    }

    public func deleteToken(forServer serverOrigin: String) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: serverOrigin,
        ]
        SecItemDelete(query as CFDictionary)
    }
}

public final class InMemoryTokenStore: TokenStore, @unchecked Sendable {
    private let lock = NSLock()
    private var tokens: [String: String] = [:]

    public init() {}

    public func saveToken(_ token: String, forServer serverOrigin: String) throws {
        lock.lock()
        defer { lock.unlock() }
        tokens[serverOrigin] = token
    }

    public func loadToken(forServer serverOrigin: String) -> String? {
        lock.lock()
        defer { lock.unlock() }
        return tokens[serverOrigin]
    }

    public func deleteToken(forServer serverOrigin: String) {
        lock.lock()
        defer { lock.unlock() }
        tokens.removeValue(forKey: serverOrigin)
    }
}
