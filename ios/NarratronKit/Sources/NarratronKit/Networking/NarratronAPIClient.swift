import Foundation

public enum NarratronAPIError: Error, LocalizedError, Equatable, Sendable {
    case unauthorized(String)
    case insufficientCredits(String)
    case httpError(statusCode: Int, message: String)
    case invalidResponse
    case network(String)

    public var errorDescription: String? {
        switch self {
        case .unauthorized(let msg): return msg
        case .insufficientCredits(let msg): return msg
        case .httpError(_, let msg): return msg
        case .invalidResponse: return "Invalid server response."
        case .network(let msg): return msg
        }
    }
}

public protocol HTTPTransport: Sendable {
    func data(for request: URLRequest) async throws -> (Data, URLResponse)
}

extension URLSession: HTTPTransport {}

public actor NarratronAPIClient {
    public private(set) var environment: ServerEnvironment
    private let transport: HTTPTransport
    private let tokenStore: TokenStore
    private var cachedToken: String?
    private var sessionRevision = 0
    private let decoder = JSONDecoder()
    private let encoder = JSONEncoder()

    public init(
        environment: ServerEnvironment = .production,
        transport: HTTPTransport = URLSession.shared,
        tokenStore: TokenStore = KeychainTokenStore()
    ) {
        self.environment = environment
        self.transport = transport
        self.tokenStore = tokenStore
        self.cachedToken = tokenStore.loadToken(forServer: environment.baseURL.absoluteString)
    }

    #if DEBUG
    public func updateEnvironment(_ newEnvironment: ServerEnvironment) {
        sessionRevision += 1
        self.environment = newEnvironment
        self.cachedToken = tokenStore.loadToken(forServer: newEnvironment.baseURL.absoluteString)
    }
    #endif

    public func currentToken() -> String? {
        cachedToken
    }

    public func setToken(_ token: String?) {
        let origin = environment.baseURL.absoluteString
        cachedToken = token
        if let token, !token.isEmpty {
            try? tokenStore.saveToken(token, forServer: origin)
        } else {
            tokenStore.deleteToken(forServer: origin)
        }
    }

    public func authorizedHeaders() -> [String: String] {
        var headers: [String: String] = ["X-Narratron-Client": "native"]
        if let token = cachedToken, !token.isEmpty {
            headers["Authorization"] = "Bearer \(token)"
        }
        return headers
    }

    // MARK: - Auth

    public func fetchAuthMe() async throws -> AuthMeResponse {
        try await send(method: "GET", path: "/api/auth/me")
    }

    public func login(usernameOrEmail: String, password: String) async throws -> AuthSessionResponse {
        let revision = beginAuthentication()
        let response: AuthSessionResponse = try await send(
            method: "POST",
            path: "/api/auth/login",
            body: LoginPayload(usernameOrEmail: usernameOrEmail, password: password)
        )
        return try acceptSession(response, revision: revision)
    }

    public func register(
        username: String,
        email: String,
        password: String,
        ageAttested: Bool
    ) async throws -> AuthSessionResponse {
        let revision = beginAuthentication()
        let response: AuthSessionResponse = try await send(
            method: "POST",
            path: "/api/auth/register",
            body: RegisterPayload(
                username: username,
                email: email,
                password: password,
                ageAttested: ageAttested
            )
        )
        return try acceptSession(response, revision: revision)
    }

    #if DEBUG
    public func autoLoginLocal() async throws -> AuthSessionResponse {
        let revision = beginAuthentication()
        let response: AuthSessionResponse = try await send(method: "POST", path: "/api/auth/auto-login")
        return try acceptSession(response, revision: revision)
    }
    #endif

    public func logout() async {
        sessionRevision += 1
        let request = makeRequest(method: "POST", path: "/api/auth/logout", queryItems: [], bodyData: nil)
        setToken(nil)
        _ = try? await perform(request)
    }

    public func deleteAccount() async throws {
        guard let token = cachedToken else {
            throw NarratronAPIError.unauthorized("Sign in to delete your account.")
        }
        let origin = environment.baseURL.absoluteString
        _ = try await sendRaw(method: "DELETE", path: "/api/users/me")
        if environment.baseURL.absoluteString == origin, cachedToken == token {
            setToken(nil)
        } else if tokenStore.loadToken(forServer: origin) == token {
            tokenStore.deleteToken(forServer: origin)
        }
    }

    private func beginAuthentication() -> Int {
        sessionRevision += 1
        return sessionRevision
    }

    private func acceptSession(_ response: AuthSessionResponse, revision: Int) throws -> AuthSessionResponse {
        guard revision == sessionRevision else { throw CancellationError() }
        guard let token = response.authToken, !token.isEmpty else { throw NarratronAPIError.invalidResponse }
        setToken(token)
        return response
    }

    public func forgotPassword(usernameOrEmail: String) async throws -> ForgotPasswordResponse {
        struct Body: Encodable { let username_or_email: String }
        return try await send(
            method: "POST",
            path: "/api/auth/forgot-password",
            body: Body(username_or_email: usernameOrEmail)
        )
    }

    // MARK: - Credits

    func fetchAppStoreCreditCatalog() async throws -> AppStoreCreditCatalog {
        try await send(method: "GET", path: "/api/payments/app-store/catalog")
    }

    func redeemAppStoreCredits(
        signedTransaction: String, environment: AppStorePurchaseEnvironment
    ) async throws -> AppStoreCreditDelivery {
        struct Body: Encodable {
            let signed_transaction: String
            let environment: AppStorePurchaseEnvironment
        }
        return try await send(
            method: "POST",
            path: "/api/payments/app-store/redeem",
            body: Body(signed_transaction: signedTransaction, environment: environment)
        )
    }

    public func listCreditPackages() async throws -> [CreditPackage] {
        try await send(method: "GET", path: "/api/payments/packages")
    }

    public func createCreditCheckout(packageID: String) async throws -> CreditCheckout {
        struct Body: Encodable {
            let package_id: String
            let checkout_source = "ios"
        }
        struct Response: Decodable {
            let mode: String?
            let session_id: String?
            let checkout_url: URL?
            let user: AuthUser?
        }
        let response: Response = try await send(
            method: "POST",
            path: "/api/payments/buy-credits",
            body: Body(package_id: packageID)
        )
        if response.mode == "stripe_checkout" {
            guard let sessionID = response.session_id, !sessionID.isEmpty,
                  let url = response.checkout_url, url.scheme == "https",
                  url.host == "checkout.stripe.com", url.user == nil, url.password == nil else {
                throw NarratronAPIError.invalidResponse
            }
            return .hosted(sessionID: sessionID, url: url)
        }
        if response.mode == nil, let user = response.user {
            return .credited(user)
        }
        throw NarratronAPIError.invalidResponse
    }

    public func verifyCreditCheckout(sessionID: String) async throws -> CreditCheckoutStatus {
        struct Response: Decodable {
            let status: String
            let verified: Bool
            let user: AuthUser?
        }
        let response: Response = try await send(
            method: "GET",
            path: "/api/payments/verify-session",
            queryItems: [URLQueryItem(name: "session_id", value: sessionID)]
        )
        if response.verified, let user = response.user {
            return .credited(user)
        }
        switch response.status {
        case "pending": return .pending
        case "expired": return .expired
        default: throw NarratronAPIError.invalidResponse
        }
    }

    // MARK: - Lobby & Theaters

    public func listTheaters() async throws -> [TheaterSummary] {
        try await send(method: "GET", path: "/api/theaters")
    }

    public func listFriendTheaters() async throws -> [FriendTheater] {
        try await send(method: "GET", path: "/api/friend-theaters")
    }

    public func joinFriendTheater(theaterID: String) async throws -> JoinFriendTheaterResponse {
        let encodedID = encodePathSegment(theaterID)
        return try await send(method: "POST", path: "/api/friend-theaters/\(encodedID)/join")
    }

    public func resolveJoinKey(_ joinKey: String) async throws -> ResolveJoinKeyResponse {
        struct Body: Encodable { let join_key: String }
        return try await send(
            method: "POST",
            path: "/api/theaters/resolve-join-key",
            body: Body(join_key: joinKey.trimmingCharacters(in: .whitespacesAndNewlines))
        )
    }

    public func listAdventures() async throws -> [AdventureSummary] {
        try await send(method: "GET", path: "/api/adventures")
    }

    public func voteOnAdventure(adventureID: String, direction: AdventureVote) async throws -> AdventureScore {
        struct Body: Encodable { let direction: AdventureVote }
        return try await send(
            method: "POST",
            path: "/api/adventures/\(encodePathSegment(adventureID))/vote",
            body: Body(direction: direction)
        )
    }

    public func createAndDeployAdventure(adventureID: String, name: String) async throws -> DeployTheaterResponse {
        try await createAndDeployTheater(formItems: [
            URLQueryItem(name: "name", value: name),
            URLQueryItem(name: "creation_mode", value: "adventure"),
            URLQueryItem(name: "preset_adventure_id", value: adventureID),
            URLQueryItem(name: "enable_adventure_mode", value: "true"),
        ])
    }

    public func createAndDeployBlankTheater(name: String) async throws -> DeployTheaterResponse {
        try await createAndDeployTheater(formItems: [
            URLQueryItem(name: "name", value: name),
            URLQueryItem(name: "creation_mode", value: "blank"),
        ])
    }

    private func createAndDeployTheater(formItems: [URLQueryItem]) async throws -> DeployTheaterResponse {
        var form = URLComponents()
        form.queryItems = formItems
        let body = (form.percentEncodedQuery ?? "").replacingOccurrences(of: "+", with: "%2B")
        let data = try await sendRaw(
            method: "POST",
            path: "/api/theaters/create-and-deploy",
            bodyData: Data(body.utf8),
            contentType: "application/x-www-form-urlencoded"
        )
        return try decode(DeployTheaterResponse.self, from: data)
    }

    // MARK: - Remote Status & Controls

    public func fetchRemoteStatus(theaterID: String, joinKey: String? = nil) async throws -> RemoteStatus {
        var query: [URLQueryItem] = []
        if let joinKey, !joinKey.isEmpty {
            query.append(URLQueryItem(name: "join_key", value: joinKey))
        }
        let encodedID = encodePathSegment(theaterID)
        return try await send(method: "GET", path: "/api/theaters/\(encodedID)/remote", queryItems: query)
    }

    public func fetchLatestStage(theaterID: String, joinKey: String? = nil) async throws -> StageLatestState {
        var query = [URLQueryItem(name: "theater_id", value: theaterID)]
        if let joinKey, !joinKey.isEmpty {
            query.append(URLQueryItem(name: "join_key", value: joinKey))
        }
        return try await send(method: "GET", path: "/api/latest", queryItems: query)
    }

    public func startAgent(theaterID: String) async throws {
        let encodedID = encodePathSegment(theaterID)
        _ = try await sendRaw(method: "POST", path: "/api/theaters/\(encodedID)/agent/start", bodyData: Data("{}".utf8))
    }

    public func stopAgent(theaterID: String) async throws {
        let encodedID = encodePathSegment(theaterID)
        _ = try await sendRaw(method: "POST", path: "/api/theaters/\(encodedID)/agent/stop", bodyData: Data("{}".utf8))
    }

    public func setCollaboration(theaterID: String, enabled: Bool) async throws {
        struct Body: Encodable { let enabled: Bool }
        let encodedID = encodePathSegment(theaterID)
        let data = try encoder.encode(Body(enabled: enabled))
        _ = try await sendRaw(method: "POST", path: "/api/theaters/\(encodedID)/collab", bodyData: data)
    }

    public func triggerOratorAction(theaterID: String, action: OratorActionKind) async throws {
        struct Body: Encodable { let action: String }
        let encodedID = encodePathSegment(theaterID)
        let data = try encoder.encode(Body(action: action.rawValue))
        _ = try await sendRaw(method: "POST", path: "/api/theaters/\(encodedID)/orator-action", bodyData: data)
    }

    public func sendOratorCommand(theaterID: String, text: String) async throws {
        struct Body: Encodable { let text: String }
        let data = try encoder.encode(Body(text: text))
        _ = try await sendRaw(
            method: "POST",
            path: "/api/orator/command",
            queryItems: [URLQueryItem(name: "theater_id", value: theaterID)],
            bodyData: data
        )
    }

    public func updateTheaterConfigNaturalLanguage(
        theaterID: String,
        prompt: String
    ) async throws -> TheaterConfigUpdateResponse {
        struct Body: Encodable { let prompt: String }
        let encodedID = encodePathSegment(theaterID)
        return try await send(
            method: "POST",
            path: "/api/theaters/\(encodedID)/config/natural-language",
            body: Body(prompt: prompt),
            timeoutInterval: 45
        )
    }

    // MARK: - Assets & Playlists

    public func fetchAssets(theaterID: String, kind: VisualAssetKind) async throws -> [RemoteSceneAsset] {
        let encodedID = encodePathSegment(theaterID)
        return try await send(method: "GET", path: "/api/theaters/\(encodedID)/\(kind.rawValue)")
    }

    public func pushAsset(theaterID: String, kind: VisualAssetKind, assetID: String) async throws {
        let encodedID = encodePathSegment(theaterID)
        let data = try JSONSerialization.data(withJSONObject: [kind.pushIDKey: assetID])
        _ = try await sendRaw(
            method: "POST",
            path: "/api/theaters/\(encodedID)/\(kind.rawValue)/push",
            bodyData: data
        )
    }

    public func fetchPlaylists(theaterID: String) async throws -> [RemotePlaylistGroup] {
        let encodedID = encodePathSegment(theaterID)
        return try await send(method: "GET", path: "/api/theaters/\(encodedID)/playlists")
    }

    public func pushPlaylistOrTrack(theaterID: String, id: String) async throws {
        struct Body: Encodable { let id: String }
        let encodedID = encodePathSegment(theaterID)
        let data = try encoder.encode(Body(id: id))
        _ = try await sendRaw(method: "POST", path: "/api/theaters/\(encodedID)/playlists/push", bodyData: data)
    }

    // MARK: - Baton & Party

    public func fetchBatonState(theaterID: String, joinKey: String? = nil) async throws -> BatonState {
        let encodedID = encodePathSegment(theaterID)
        let queryItems = joinKey.flatMap { $0.isEmpty ? nil : URLQueryItem(name: "join_key", value: $0) }
        return try await send(
            method: "GET", path: "/api/theaters/\(encodedID)/baton", queryItems: queryItems.map { [$0] } ?? []
        )
    }

    public func addContributor(theaterID: String, targetUserID: Int) async throws -> BatonState {
        struct Body: Encodable { let target_user_id: Int }
        let encodedID = encodePathSegment(theaterID)
        return try await send(
            method: "POST",
            path: "/api/theaters/\(encodedID)/baton/contributors",
            body: Body(target_user_id: targetUserID)
        )
    }

    public func removeContributor(theaterID: String, targetUserID: Int) async throws -> BatonState {
        let encodedID = encodePathSegment(theaterID)
        return try await send(
            method: "DELETE",
            path: "/api/theaters/\(encodedID)/baton/contributors/\(targetUserID)"
        )
    }

    public func requestBatonPass(theaterID: String, targetUserID: Int, timeoutSeconds: Int = 30) async throws -> BatonState {
        struct Body: Encodable {
            let target_user_id: Int
            let timeout_seconds: Int
        }
        let encodedID = encodePathSegment(theaterID)
        return try await send(
            method: "POST",
            path: "/api/theaters/\(encodedID)/baton/request",
            body: Body(target_user_id: targetUserID, timeout_seconds: timeoutSeconds)
        )
    }

    public func acceptBatonPass(theaterID: String) async throws -> BatonState {
        let encodedID = encodePathSegment(theaterID)
        return try await send(method: "POST", path: "/api/theaters/\(encodedID)/baton/accept")
    }

    public func declineBatonPass(theaterID: String) async throws -> BatonState {
        let encodedID = encodePathSegment(theaterID)
        return try await send(method: "POST", path: "/api/theaters/\(encodedID)/baton/decline")
    }

    public func takeBackBaton(theaterID: String) async throws -> BatonState {
        let encodedID = encodePathSegment(theaterID)
        return try await send(method: "POST", path: "/api/theaters/\(encodedID)/baton/takeback")
    }

    // MARK: - Reporting & Feedback

    @discardableResult
    public func submitTheaterReport(
        theaterID: String,
        type: TheaterReportType,
        details: String,
        joinKey: String? = nil
    ) async throws -> Int {
        let trimmed = details.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw NarratronAPIError.httpError(
                statusCode: 422,
                message: "Describe the problem before sending your report."
            )
        }
        var queryItems: [URLQueryItem] = []
        if let joinKey, !joinKey.isEmpty {
            queryItems.append(URLQueryItem(name: "join_key", value: joinKey))
        }
        if type.isFeedback {
            struct FeedbackBody: Encodable {
                let category: String
                let details: String
                let theater_id: String
            }
            let response: TheaterReportResponse = try await send(
                method: "POST",
                path: "/api/reports",
                queryItems: queryItems,
                body: FeedbackBody(category: type.rawValue, details: trimmed, theater_id: theaterID)
            )
            return response.reportID
        } else {
            struct ReportBody: Encodable {
                let reason: String
                let details: String
            }
            let encodedID = encodePathSegment(theaterID)
            let response: TheaterReportResponse = try await send(
                method: "POST",
                path: "/api/theaters/\(encodedID)/reports",
                queryItems: queryItems,
                body: ReportBody(reason: type.rawValue, details: trimmed)
            )
            return response.reportID
        }
    }

    // MARK: - User Blocking

    public func fetchBlockedUsers() async throws -> [BlockedUser] {
        let response: BlockedUsersResponse = try await send(method: "GET", path: "/api/users/me/blocks")
        return response.blockedUsers
    }

    public func blockUser(username: String? = nil, userID: Int? = nil) async throws -> BlockedUser {
        let trimmed = username?.trimmingCharacters(in: .whitespacesAndNewlines)
        let normalizedUsername = (trimmed?.isEmpty == false) ? trimmed : nil
        guard normalizedUsername != nil || userID != nil else {
            throw NarratronAPIError.httpError(
                statusCode: 422,
                message: "Provide a username or user ID to block."
            )
        }
        struct BlockBody: Encodable {
            let username: String?
            let user_id: Int?
        }
        let response: BlockUserResponse = try await send(
            method: "POST",
            path: "/api/users/me/blocks",
            body: BlockBody(username: normalizedUsername, user_id: userID)
        )
        return response.blockedUser
    }

    public func unblockUser(username: String) async throws {
        let trimmed = username.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw NarratronAPIError.httpError(
                statusCode: 400,
                message: "Username is required."
            )
        }
        let encoded = encodePathSegment(trimmed)
        _ = try await sendRaw(method: "DELETE", path: "/api/users/me/blocks/\(encoded)")
    }

    // MARK: - Chat & Story Log

    public func fetchChat(theaterID: String, joinKey: String? = nil) async throws -> [ChatMessageItem] {
        var query = [URLQueryItem(name: "theater_id", value: theaterID)]
        if let joinKey, !joinKey.isEmpty {
            query.append(URLQueryItem(name: "join_key", value: joinKey))
        }
        return try await send(method: "GET", path: "/api/chat", queryItems: query)
    }

    public func postChat(theaterID: String, author: String, text: String, joinKey: String? = nil) async throws {
        struct Body: Encodable {
            let author: String
            let text: String
        }
        var query = [URLQueryItem(name: "theater_id", value: theaterID)]
        if let joinKey, !joinKey.isEmpty {
            query.append(URLQueryItem(name: "join_key", value: joinKey))
        }
        let data = try encoder.encode(Body(author: author, text: text))
        _ = try await sendRaw(method: "POST", path: "/api/chat", queryItems: query, bodyData: data)
    }

    public func upvoteSuggestion(theaterID: String, suggestionAuthor: String, voter: String, joinKey: String? = nil) async throws {
        struct Body: Encodable {
            let target_author: String
            let voter: String
        }
        let data = try encoder.encode(Body(target_author: suggestionAuthor, voter: voter))
        _ = try await sendRaw(
            method: "POST",
            path: "/api/suggestions/upvote",
            queryItems: theaterQuery(theaterID, joinKey: joinKey),
            bodyData: data
        )
    }

    public func withdrawSuggestion(theaterID: String, author: String, joinKey: String? = nil) async throws {
        struct Body: Encodable { let author: String }
        let data = try encoder.encode(Body(author: author))
        _ = try await sendRaw(
            method: "POST",
            path: "/api/suggestions/withdraw",
            queryItems: theaterQuery(theaterID, joinKey: joinKey),
            bodyData: data
        )
    }

    public func fetchStoryLogText(theaterID: String, joinKey: String? = nil) async throws -> String {
        let encodedID = encodePathSegment(theaterID)
        var query: [URLQueryItem] = []
        if let joinKey, !joinKey.isEmpty {
            query.append(URLQueryItem(name: "join_key", value: joinKey))
        }
        let request = makeRequest(
            method: "GET",
            path: "/theaters/\(encodedID)/output/story_log.jsonl",
            queryItems: query,
            bodyData: nil
        )
        let (data, response) = try await perform(request)
        guard let http = response as? HTTPURLResponse else {
            throw NarratronAPIError.invalidResponse
        }
        if http.statusCode == 404 {
            return ""
        }
        try validate(http: http, data: data)
        return String(data: data, encoding: .utf8) ?? ""
    }

    public func fetchData(from url: URL) async throws -> Data {
        var request = URLRequest(url: url)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        for (key, value) in environment.requestHeaders(for: url, bearerToken: cachedToken) {
            request.setValue(value, forHTTPHeaderField: key)
        }
        let (data, response) = try await perform(request)
        guard let http = response as? HTTPURLResponse else {
            throw NarratronAPIError.invalidResponse
        }
        try validate(http: http, data: data)
        return data
    }

    // MARK: - Internal Transport

    private func send<Response: Decodable>(
        method: String,
        path: String,
        queryItems: [URLQueryItem] = []
    ) async throws -> Response {
        let data = try await sendRaw(method: method, path: path, queryItems: queryItems, bodyData: nil)
        return try decode(Response.self, from: data)
    }

    private func send<Body: Encodable, Response: Decodable>(
        method: String,
        path: String,
        queryItems: [URLQueryItem] = [],
        body: Body,
        timeoutInterval: TimeInterval = 12
    ) async throws -> Response {
        let bodyData = try encoder.encode(body)
        let data = try await sendRaw(
            method: method,
            path: path,
            queryItems: queryItems,
            bodyData: bodyData,
            timeoutInterval: timeoutInterval
        )
        return try decode(Response.self, from: data)
    }

    private func decode<Response: Decodable>(_ type: Response.Type, from data: Data) throws -> Response {
        do {
            return try decoder.decode(type, from: data)
        } catch {
            throw NarratronAPIError.invalidResponse
        }
    }

    private func sendRaw(
        method: String,
        path: String,
        queryItems: [URLQueryItem] = [],
        bodyData: Data? = nil,
        contentType: String = "application/json",
        timeoutInterval: TimeInterval = 12
    ) async throws -> Data {
        let request = makeRequest(
            method: method,
            path: path,
            queryItems: queryItems,
            bodyData: bodyData,
            contentType: contentType,
            timeoutInterval: timeoutInterval
        )
        let (data, response) = try await perform(request)
        guard let http = response as? HTTPURLResponse else {
            throw NarratronAPIError.invalidResponse
        }
        try validate(http: http, data: data)
        return data
    }

    private func makeRequest(
        method: String,
        path: String,
        queryItems: [URLQueryItem],
        bodyData: Data?,
        contentType: String = "application/json",
        timeoutInterval: TimeInterval = 12
    ) -> URLRequest {
        let url = environment.apiURL(path: path, queryItems: queryItems)
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = timeoutInterval
        for (key, value) in authorizedHeaders() {
            request.setValue(value, forHTTPHeaderField: key)
        }
        if let bodyData {
            request.httpBody = bodyData
            request.setValue(contentType, forHTTPHeaderField: "Content-Type")
        }
        return request
    }

    private func perform(_ request: URLRequest) async throws -> (Data, URLResponse) {
        do {
            return try await transport.data(for: request)
        } catch {
            throw NarratronAPIError.network(error.localizedDescription)
        }
    }

    private func validate(http: HTTPURLResponse, data: Data) throws {
        guard !(200...299).contains(http.statusCode) else { return }
        struct DetailEnvelope: Decodable { let detail: String? }
        let detail = (try? decoder.decode(DetailEnvelope.self, from: data).detail)
            ?? "Request failed (\(http.statusCode))."
        if http.statusCode == 401 {
            throw NarratronAPIError.unauthorized(detail)
        }
        if http.statusCode == 402 {
            throw NarratronAPIError.insufficientCredits(detail)
        }
        throw NarratronAPIError.httpError(statusCode: http.statusCode, message: detail)
    }

    private func encodePathSegment(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? value
    }

    private func theaterQuery(_ theaterID: String, joinKey: String?) -> [URLQueryItem] {
        var query = [URLQueryItem(name: "theater_id", value: theaterID)]
        if let joinKey, !joinKey.isEmpty {
            query.append(URLQueryItem(name: "join_key", value: joinKey))
        }
        return query
    }
}
