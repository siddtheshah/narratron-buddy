import Foundation
import Observation

@MainActor
@Observable
public final class NarratronSessionStore {
    public private(set) var environment: ServerEnvironment {
        didSet {
            if environment != oldValue {
                aiConsentStore.setActiveAccount(userID: currentUser?.id, environment: environment)
            }
        }
    }
    public var currentUser: AuthUser? {
        didSet {
            if currentUser?.id != oldValue?.id {
                creditCheckoutMessage = nil
                aiConsentStore.setActiveAccount(userID: currentUser?.id, environment: environment)
            }
        }
    }
    #if DEBUG
    public private(set) var testingUseLocal = false
    #endif
    public var isCheckingSession: Bool = false
    public var isLoadingLobby: Bool = false
    public var errorMessage: String?
    public private(set) var isCheckingCreditCheckout = false
    public private(set) var creditCheckoutMessage: String?

    public var myTheaters: [TheaterSummary] = []
    public var friendTheaters: [FriendTheater] = []
    public var blockedUsers: [BlockedUser] = []
    public var isLoadingBlockedUsers: Bool = false

    public let apiClient: NarratronAPIClient
    public let aiConsentStore: AIDataSharingConsentStore
    private let userDefaults: UserDefaults
    @ObservationIgnored private var isRefreshingCreditBalance = false
    #if DEBUG
    private static let serverDefaultsKey = "narratron.ios.server_origin"
    #endif

    public init(
        apiClient: NarratronAPIClient? = nil,
        userDefaults: UserDefaults = .standard,
        aiConsentStore: AIDataSharingConsentStore? = nil
    ) {
        self.userDefaults = userDefaults
        #if DEBUG
        let savedOrigin = userDefaults.string(forKey: Self.serverDefaultsKey)
        let initialEnv = savedOrigin.flatMap(ServerEnvironment.parse) ?? .production
        #else
        let initialEnv = ServerEnvironment.production
        #endif
        self.environment = initialEnv
        self.apiClient = apiClient ?? NarratronAPIClient(environment: initialEnv)
        self.aiConsentStore = aiConsentStore ?? AIDataSharingConsentStore(userDefaults: userDefaults)
        self.aiConsentStore.setActiveAccount(userID: nil, environment: initialEnv)
    }

    public var isAuthenticated: Bool {
        currentUser != nil
    }

    public var hasPendingCreditCheckout: Bool {
        guard let userID = currentUser?.id else { return false }
        return userDefaults.string(forKey: pendingCreditCheckoutKey(userID: userID)) != nil
    }

    #if DEBUG
    public func setServer(rawOrigin: String) async -> Bool {
        guard let parsed = ServerEnvironment.parse(rawOrigin) else {
            errorMessage = "Enter a valid http:// or https:// server URL."
            return false
        }
        currentUser = nil
        testingUseLocal = false
        myTheaters = []
        friendTheaters = []
        blockedUsers = []
        environment = parsed
        userDefaults.set(parsed.baseURL.absoluteString, forKey: Self.serverDefaultsKey)
        await apiClient.updateEnvironment(parsed)
        guard environment == parsed else { return false }
        await checkSession()
        return true
    }
    #endif

    public func checkSession() async {
        let server = environment
        isCheckingSession = true
        defer { isCheckingSession = false }
        errorMessage = nil
        do {
            let me = try await apiClient.fetchAuthMe()
            guard environment == server else { return }
            #if DEBUG
            testingUseLocal = me.testingUseLocal ?? false
            #endif
            currentUser = me.authenticated ? me.user : nil
            if currentUser != nil {
                await loadLobby()
            }
        } catch {
            guard environment == server else { return }
            currentUser = nil
            errorMessage = error.localizedDescription
        }
    }

    public func login(usernameOrEmail: String, password: String) async -> Bool {
        let server = environment
        errorMessage = nil
        do {
            let response = try await apiClient.login(usernameOrEmail: usernameOrEmail, password: password)
            guard environment == server else { return false }
            currentUser = response.user
            await loadLobby()
            return true
        } catch {
            guard environment == server, !Task.isCancelled else { return false }
            errorMessage = error.localizedDescription
            return false
        }
    }

    public func register(username: String, email: String, password: String, ageAttested: Bool) async -> Bool {
        let server = environment
        errorMessage = nil
        do {
            let response = try await apiClient.register(
                username: username,
                email: email,
                password: password,
                ageAttested: ageAttested
            )
            guard environment == server else { return false }
            currentUser = response.user
            await loadLobby()
            return true
        } catch {
            guard environment == server, !Task.isCancelled else { return false }
            errorMessage = error.localizedDescription
            return false
        }
    }

    #if DEBUG
    public func autoLoginLocal() async -> Bool {
        let server = environment
        errorMessage = nil
        do {
            let response = try await apiClient.autoLoginLocal()
            guard environment == server else { return false }
            currentUser = response.user
            await loadLobby()
            return true
        } catch {
            guard environment == server, !Task.isCancelled else { return false }
            errorMessage = error.localizedDescription
            return false
        }
    }
    #endif

    public func logout() async {
        currentUser = nil
        myTheaters = []
        friendTheaters = []
        blockedUsers = []
        await apiClient.logout()
    }

    public func deleteAccount() async throws {
        guard let userID = currentUser?.id else {
            throw NarratronAPIError.unauthorized("Sign in to delete your account.")
        }
        let server = environment
        try await apiClient.deleteAccount()
        userDefaults.removeObject(forKey: pendingCreditCheckoutKey(userID: userID, server: server))
        aiConsentStore.clearConsent(userID: userID, environment: server)
        guard environment == server, currentUser?.id == userID else { return }
        currentUser = nil
        myTheaters = []
        friendTheaters = []
        blockedUsers = []
    }

    public func loadBlockedUsers() async {
        guard currentUser != nil else {
            blockedUsers = []
            return
        }
        let server = environment
        isLoadingBlockedUsers = true
        defer { isLoadingBlockedUsers = false }
        if let fetched = try? await apiClient.fetchBlockedUsers(),
           environment == server, !Task.isCancelled {
            blockedUsers = fetched
        }
    }

    @discardableResult
    public func blockUser(username: String? = nil, userID: Int? = nil) async throws -> BlockedUser {
        let blocked = try await apiClient.blockUser(username: username, userID: userID)
        blockedUsers.removeAll { $0.userID == blocked.userID }
        blockedUsers.insert(blocked, at: 0)
        return blocked
    }

    public func unblockUser(username: String) async throws {
        try await apiClient.unblockUser(username: username)
        let lowered = username.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        blockedUsers.removeAll { $0.username.lowercased() == lowered }
    }

    public func startCreditCheckout(
        packageID: String,
        storefrontProvider: any StorefrontCountryCodeProviding,
        canMakePayments: Bool,
        allowSimulatedLocalCheckout: Bool = false
    ) async throws -> URL? {
        let availability = await StorefrontCreditPolicy.resolveAvailability(
            using: storefrontProvider,
            environment: environment,
            canMakePayments: canMakePayments,
            allowSimulatedLocalCheckout: allowSimulatedLocalCheckout
        )
        guard availability.allowsPurchaseUI else {
            throw NarratronAPIError.httpError(
                statusCode: 403,
                message: "Purchases aren’t available on this device."
            )
        }
        return try await startCreditCheckout(packageID: packageID)
    }

    public func startCreditCheckout(packageID: String) async throws -> URL? {
        guard let userID = currentUser?.id else {
            throw NarratronAPIError.unauthorized("Sign in to buy credits.")
        }
        let server = environment
        let checkout = try await apiClient.createCreditCheckout(packageID: packageID)
        guard currentUser?.id == userID, environment == server else { throw CancellationError() }
        switch checkout {
        case .hosted(let sessionID, let url):
            userDefaults.set(sessionID, forKey: pendingCreditCheckoutKey(userID: userID))
            creditCheckoutMessage = "Complete payment in your browser, then return here."
            return url
        case .credited(let user):
            try updateCreditBalance(from: user)
            creditCheckoutMessage = "Credits added to your account."
            return nil
        }
    }

    public func checkPendingCreditCheckout() async {
        guard !isCheckingCreditCheckout, let userID = currentUser?.id else { return }
        let server = environment
        let key = pendingCreditCheckoutKey(userID: userID)
        guard let sessionID = userDefaults.string(forKey: key) else { return }

        isCheckingCreditCheckout = true
        defer { isCheckingCreditCheckout = false }
        do {
            let status = try await apiClient.verifyCreditCheckout(sessionID: sessionID)
            guard currentUser?.id == userID, environment == server,
                  userDefaults.string(forKey: key) == sessionID else { return }
            switch status {
            case .credited(let user):
                try updateCreditBalance(from: user)
                userDefaults.removeObject(forKey: key)
                creditCheckoutMessage = "Credits added to your account."
            case .pending:
                creditCheckoutMessage = "Payment hasn’t completed. You can check again after paying."
            case .expired:
                userDefaults.removeObject(forKey: key)
                creditCheckoutMessage = "Checkout expired. Choose a pack to start again."
            }
        } catch {
            guard !Task.isCancelled, currentUser?.id == userID, environment == server,
                  userDefaults.string(forKey: key) == sessionID else { return }
            creditCheckoutMessage = "Couldn’t check your payment. Please try again."
        }
    }

    private func pendingCreditCheckoutKey(userID: Int, server: ServerEnvironment? = nil) -> String {
        "narratron.ios.checkout.\((server ?? environment).baseURL.absoluteString).\(userID)"
    }

    public func refreshCreditBalance() async {
        guard let user = currentUser, !isRefreshingCreditBalance else { return }
        let server = environment
        isRefreshingCreditBalance = true
        defer { isRefreshingCreditBalance = false }

        guard let me = try? await apiClient.fetchAuthMe(), me.authenticated, let updatedUser = me.user,
              !Task.isCancelled, environment == server, currentUser == user else { return }
        try? updateCreditBalance(from: updatedUser)
    }

    private func updateCreditBalance(from updatedUser: AuthUser) throws {
        guard updatedUser.id == currentUser?.id, let credits = updatedUser.credits else {
            throw NarratronAPIError.invalidResponse
        }
        updateCreditBalance(credits)
    }

    func updateCreditBalance(_ credits: Double) {
        guard let user = currentUser else { return }
        currentUser = AuthUser(
            id: user.id, username: user.username, displayName: user.displayName, email: user.email, credits: credits,
            profileColor: user.profileColor, micSensitivity: user.micSensitivity
        )
    }

    public func loadLobby() async {
        let server = environment
        guard let user = currentUser else { return }
        isLoadingLobby = true
        defer { isLoadingLobby = false }
        errorMessage = nil
        async let theatersTask = apiClient.listTheaters()
        async let friendsTask = apiClient.listFriendTheaters()

        do {
            let theaters = try await theatersTask
            guard environment == server, currentUser?.id == user.id else { return }
            myTheaters = theaters
        } catch NarratronAPIError.unauthorized {
            guard environment == server, currentUser?.id == user.id else { return }
            currentUser = nil
            return
        } catch {
            guard environment == server, currentUser?.id == user.id else { return }
            errorMessage = error.localizedDescription
        }

        let friends = (try? await friendsTask) ?? []
        guard environment == server, currentUser?.id == user.id else { return }
        friendTheaters = friends
    }

    public func resolveJoinKey(_ key: String) async -> (theaterID: String, joinKey: String)? {
        errorMessage = nil
        let trimmed = key.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            errorMessage = "Enter a join key or theater URL."
            return nil
        }
        if let url = URL(string: trimmed), let deepLink = DeepLinkDestination.parse(url) {
            if let server = deepLink.server, !environment.matchesOrigin(of: server.baseURL) {
                #if DEBUG
                errorMessage = "This theater link is for a different Narratron server. Sign in to that server to join."
                #else
                errorMessage = "This theater link is for a different Narratron server."
                #endif
                return nil
            }
            return (deepLink.theaterID, deepLink.joinKey ?? "")
        }
        do {
            let resolved = try await apiClient.resolveJoinKey(trimmed)
            return (resolved.theaterID, trimmed)
        } catch {
            errorMessage = error.localizedDescription
            return nil
        }
    }

    public func joinFriendTheater(_ theater: FriendTheater) async -> (theaterID: String, joinKey: String?)? {
        errorMessage = nil
        do {
            let resolved = try await apiClient.joinFriendTheater(theaterID: theater.theaterID)
            return (resolved.theaterID, theater.joinKey)
        } catch {
            errorMessage = error.localizedDescription
            return nil
        }
    }

    /// Deploys the selected adventure, or uses the server's blank theater defaults.
    public func deployTheater(adventure: AdventureSummary? = nil) async throws -> TheaterSummary {
        guard let userID = currentUser?.id else {
            throw NarratronAPIError.unauthorized("Sign in to deploy a theater.")
        }
        let server = environment
        let name = adventure?.name ?? "Blank Theater"
        let deployed: DeployTheaterResponse
        if let adventure {
            deployed = try await apiClient.createAndDeployAdventure(adventureID: adventure.id, name: name)
        } else {
            deployed = try await apiClient.createAndDeployBlankTheater(name: name)
        }
        guard environment == server, currentUser?.id == userID else { throw CancellationError() }
        await loadLobby()
        guard environment == server, currentUser?.id == userID else { throw CancellationError() }
        if let theater = myTheaters.first(where: { $0.theaterID == deployed.theaterID }) {
            return theater
        }
        let theater = deployed.theater ?? TheaterSummary(theaterID: deployed.theaterID, name: name)
        myTheaters.insert(theater, at: 0)
        return theater
    }
}
