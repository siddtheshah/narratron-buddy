import Foundation

public struct ServerEnvironment: Equatable, Hashable, Codable, Sendable {
    public var baseURL: URL

    public static let production = ServerEnvironment(baseURL: URL(string: "https://narratron.app")!)
    public static let localDefault = ServerEnvironment(baseURL: URL(string: "http://127.0.0.1:8000")!)

    public init(baseURL: URL) {
        self.baseURL = Self.normalizedOrigin(baseURL)
    }

    public static func parse(_ rawValue: String) -> ServerEnvironment? {
        let trimmed = rawValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let candidate: String
        if trimmed.contains("://") {
            candidate = trimmed
        } else {
            let defaultScheme = Self.isLikelyLocalAddress(trimmed) ? "http" : "https"
            candidate = "\(defaultScheme)://\(trimmed)"
        }
        guard var components = URLComponents(string: candidate),
              let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              let host = components.host,
              !host.isEmpty,
              components.user == nil, components.password == nil else {
            return nil
        }
        components.scheme = scheme
        components.path = ""
        components.query = nil
        components.fragment = nil
        guard let url = components.url else { return nil }
        return ServerEnvironment(baseURL: url)
    }

    private static func isLikelyLocalAddress(_ rawHostAndPath: String) -> Bool {
        guard let host = URLComponents(string: "http://\(rawHostAndPath)")?.host?.lowercased() else {
            return false
        }
        if host == "localhost"
            || host == "::1"
            || host == "0.0.0.0"
            || host.hasSuffix(".local")
            || host.hasSuffix(".localhost")
        {
            return true
        }
        let octets = host.split(separator: ".").compactMap { Int($0) }
        guard octets.count == 4 else { return false }
        if octets[0] == 127 || octets[0] == 10 {
            return true
        }
        if octets[0] == 192 && octets[1] == 168 {
            return true
        }
        if octets[0] == 172 && (16...31).contains(octets[1]) {
            return true
        }
        return false
    }

    public func apiURL(path: String, queryItems: [URLQueryItem] = []) -> URL {
        var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false)!
        components.path = path.hasPrefix("/") ? path : "/\(path)"
        components.queryItems = queryItems.isEmpty ? nil : queryItems
        return components.url!
    }

    public var privacyPolicyURL: URL {
        apiURL(path: "/privacy")
    }

    public var termsOfUseURL: URL {
        apiURL(path: "/terms")
    }

    public var supportURL: URL {
        apiURL(path: "/support")
    }

    public func webSocketURL(path: String, queryItems: [URLQueryItem] = []) -> URL {
        var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false)!
        components.scheme = (baseURL.scheme?.lowercased() == "https") ? "wss" : "ws"
        components.path = path.hasPrefix("/") ? path : "/\(path)"
        components.queryItems = queryItems.isEmpty ? nil : queryItems
        return components.url!
    }

    public func resolveMediaURL(_ rawPath: String?) -> URL? {
        guard let rawPath, !rawPath.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return nil
        }
        guard let url = URL(string: rawPath, relativeTo: baseURL)?.absoluteURL,
              let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
              url.host != nil, url.user == nil, url.password == nil else { return nil }
        return url
    }

    public func matchesOrigin(of url: URL) -> Bool {
        guard let scheme = baseURL.scheme?.lowercased(), scheme == "http" || scheme == "https",
              let host = baseURL.host?.lowercased(),
              url.scheme?.lowercased() == scheme, url.host?.lowercased() == host,
              url.user == nil, url.password == nil else { return false }
        let defaultPort = scheme == "https" ? 443 : 80
        return (url.port ?? defaultPort) == (baseURL.port ?? defaultPort)
    }

    public func requestHeaders(for url: URL, bearerToken: String?) -> [String: String] {
        guard matchesOrigin(of: url) else { return [:] }
        var headers = ["X-Narratron-Client": "native"]
        if let bearerToken, !bearerToken.isEmpty {
            headers["Authorization"] = "Bearer \(bearerToken)"
        }
        return headers
    }

    private static func normalizedOrigin(_ url: URL) -> URL {
        guard var components = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return url
        }
        components.path = ""
        components.query = nil
        components.fragment = nil
        return components.url ?? url
    }
}

public struct DeepLinkDestination: Equatable, Sendable {
    public let theaterID: String
    public let joinKey: String?
    public let server: ServerEnvironment?

    public init(theaterID: String, joinKey: String? = nil, server: ServerEnvironment? = nil) {
        self.theaterID = theaterID
        self.joinKey = joinKey
        self.server = server
    }

    public static func parse(_ url: URL) -> DeepLinkDestination? {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return nil
        }
        let queryItems = components.queryItems ?? []
        let queryValue: (String) -> String? = { name in
            queryItems.first(where: { $0.name == name })?.value?.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let joinKey = queryValue("join_key") ?? queryValue("key")

        if components.scheme?.lowercased() == "narratron" {
            // narratron://theater/<id>?join_key=... or narratron://remote?theater_id=<id>
            if let qTheater = queryValue("theater_id"), Self.isValidTheaterID(qTheater) {
                return DeepLinkDestination(theaterID: qTheater, joinKey: joinKey, server: nil)
            }
            let pathParts = components.path.split(separator: "/").map(String.init)
            if components.host == "theater", let first = pathParts.first, Self.isValidTheaterID(first) {
                return DeepLinkDestination(theaterID: first, joinKey: joinKey, server: nil)
            }
            return nil
        }

        if let server = ServerEnvironment.parse(url.absoluteString),
           let qTheater = queryValue("theater_id"), Self.isValidTheaterID(qTheater) {
            return DeepLinkDestination(theaterID: qTheater, joinKey: joinKey, server: server)
        }
        return nil
    }

    public static func isValidTheaterID(_ value: String) -> Bool {
        !value.isEmpty && value.range(of: #"^[a-zA-Z0-9_-]+$"#, options: .regularExpression) != nil
    }
}
