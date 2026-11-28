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
        let candidate = trimmed.contains("://") ? trimmed : "https://\(trimmed)"
        guard var components = URLComponents(string: candidate),
              let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              let host = components.host,
              !host.isEmpty else {
            return nil
        }
        components.scheme = scheme
        components.path = ""
        components.query = nil
        components.fragment = nil
        guard let url = components.url else { return nil }
        return ServerEnvironment(baseURL: url)
    }

    public func apiURL(path: String, queryItems: [URLQueryItem] = []) -> URL {
        var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false)!
        components.path = path.hasPrefix("/") ? path : "/\(path)"
        components.queryItems = queryItems.isEmpty ? nil : queryItems
        return components.url!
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
        if let absolute = URL(string: rawPath), absolute.scheme != nil {
            return absolute
        }
        return URL(string: rawPath, relativeTo: baseURL)?.absoluteURL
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

        if let qTheater = queryValue("theater_id"), Self.isValidTheaterID(qTheater) {
            let server = ServerEnvironment.parse(url.absoluteString)
            return DeepLinkDestination(theaterID: qTheater, joinKey: joinKey, server: server)
        }
        return nil
    }

    public static func isValidTheaterID(_ value: String) -> Bool {
        !value.isEmpty && value.range(of: #"^[a-zA-Z0-9_-]+$"#, options: .regularExpression) != nil
    }
}
