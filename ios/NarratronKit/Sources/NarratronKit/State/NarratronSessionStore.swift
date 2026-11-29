import Foundation
import Observation

@MainActor
@Observable
public final class NarratronSessionStore {
    public var environment: ServerEnvironment
    public var currentUser: AuthUser?
    public var testingUseLocal: Bool = false
    public var isCheckingSession: Bool = false
    public var isLoadingLobby: Bool = false
    public var errorMessage: String?

    public var myTheaters: [TheaterSummary] = []
    public var friendTheaters: [FriendTheater] = []
    public var adventures: [AdventureSummary] = []

    public let apiClient: NarratronAPIClient
    private let userDefaults: UserDefaults
    private static let serverDefaultsKey = "narratron.ios.server_origin"

    public init(
        apiClient: NarratronAPIClient? = nil,
        userDefaults: UserDefaults = .standard
    ) {
        self.userDefaults = userDefaults
        let savedOrigin = userDefaults.string(forKey: Self.serverDefaultsKey)
        let initialEnv = savedOrigin.flatMap(ServerEnvironment.parse) ?? .production
        self.environment = initialEnv
        self.apiClient = apiClient ?? NarratronAPIClient(environment: initialEnv)
    }

    public var isAuthenticated: Bool {
        currentUser != nil
    }

    public func setServer(rawOrigin: String) async -> Bool {
        guard let parsed = ServerEnvironment.parse(rawOrigin) else {
            errorMessage = "Enter a valid http:// or https:// server URL."
            return false
        }
        currentUser = nil
        testingUseLocal = false
        myTheaters = []
        friendTheaters = []
        adventures = []
        environment = parsed
        userDefaults.set(parsed.baseURL.absoluteString, forKey: Self.serverDefaultsKey)
        await apiClient.updateEnvironment(parsed)
        guard environment == parsed else { return false }
        await checkSession()
        return true
    }

    public func checkSession() async {
        let server = environment
        isCheckingSession = true
        defer { isCheckingSession = false }
        errorMessage = nil
        do {
            let me = try await apiClient.fetchAuthMe()
            guard environment == server else { return }
            testingUseLocal = me.testingUseLocal ?? false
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

    public func logout() async {
        currentUser = nil
        myTheaters = []
        friendTheaters = []
        adventures = []
        await apiClient.logout()
    }

    public func loadLobby() async {
        let server = environment
        guard let user = currentUser else { return }
        isLoadingLobby = true
        defer { isLoadingLobby = false }
        errorMessage = nil
        async let theatersTask = apiClient.listTheaters()
        async let friendsTask = apiClient.listFriendTheaters()
        async let adventuresTask = apiClient.listAdventures()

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
        let catalog = (try? await adventuresTask) ?? []
        guard environment == server, currentUser?.id == user.id else { return }
        friendTheaters = friends
        adventures = catalog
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
                errorMessage = "This theater link is for a different Narratron server. Sign in to that server to join."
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

    public func quickDeploy(adventure: AdventureSummary) async -> TheaterSummary? {
        errorMessage = nil
        do {
            let deployed = try await apiClient.createAndDeployAdventure(
                adventureID: adventure.id,
                name: adventure.name
            )
            await loadLobby()
            return myTheaters.first(where: { $0.theaterID == deployed.theaterID })
                ?? deployed.theater
                ?? TheaterSummary(
                    theaterID: deployed.theaterID,
                    name: adventure.name
                )
        } catch {
            errorMessage = error.localizedDescription
            return nil
        }
    }
}
