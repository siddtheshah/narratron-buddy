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
        environment = parsed
        userDefaults.set(parsed.baseURL.absoluteString, forKey: Self.serverDefaultsKey)
        await apiClient.updateEnvironment(parsed)
        currentUser = nil
        myTheaters = []
        friendTheaters = []
        await checkSession()
        return true
    }

    public func checkSession() async {
        isCheckingSession = true
        defer { isCheckingSession = false }
        errorMessage = nil
        do {
            let me = try await apiClient.fetchAuthMe()
            testingUseLocal = me.testingUseLocal ?? false
            currentUser = me.authenticated ? me.user : nil
            if currentUser != nil {
                await loadLobby()
            }
        } catch {
            currentUser = nil
            errorMessage = error.localizedDescription
        }
    }

    public func login(usernameOrEmail: String, password: String) async -> Bool {
        errorMessage = nil
        do {
            let response = try await apiClient.login(usernameOrEmail: usernameOrEmail, password: password)
            currentUser = response.user
            await loadLobby()
            return true
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    public func register(username: String, email: String, password: String, ageAttested: Bool) async -> Bool {
        errorMessage = nil
        do {
            let response = try await apiClient.register(
                username: username,
                email: email,
                password: password,
                ageAttested: ageAttested
            )
            currentUser = response.user
            await loadLobby()
            return true
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    public func autoLoginLocal() async -> Bool {
        errorMessage = nil
        do {
            let response = try await apiClient.autoLoginLocal()
            currentUser = response.user
            await loadLobby()
            return true
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    public func logout() async {
        await apiClient.logout()
        currentUser = nil
        myTheaters = []
        friendTheaters = []
    }

    public func loadLobby() async {
        isLoadingLobby = true
        defer { isLoadingLobby = false }
        errorMessage = nil
        async let theatersTask = apiClient.listTheaters()
        async let friendsTask = apiClient.listFriendTheaters()
        async let adventuresTask = apiClient.listAdventures()

        do {
            myTheaters = try await theatersTask
        } catch NarratronAPIError.unauthorized {
            currentUser = nil
            return
        } catch {
            errorMessage = error.localizedDescription
        }

        friendTheaters = (try? await friendsTask) ?? []
        adventures = (try? await adventuresTask) ?? []
    }

    public func resolveJoinKey(_ key: String) async -> (theaterID: String, joinKey: String)? {
        errorMessage = nil
        let trimmed = key.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            errorMessage = "Enter a join key or theater URL."
            return nil
        }
        if let url = URL(string: trimmed), let deepLink = DeepLinkDestination.parse(url) {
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
                ?? TheaterSummary(
                    theaterID: deployed.theaterID,
                    name: deployed.name ?? adventure.name,
                    joinKey: deployed.joinKey ?? ""
                )
        } catch {
            errorMessage = error.localizedDescription
            return nil
        }
    }
}
