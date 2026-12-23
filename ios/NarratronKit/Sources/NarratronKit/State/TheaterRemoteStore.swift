import Foundation
import Observation

public enum RemoteTab: String, CaseIterable, Identifiable, Sendable {
    case assets
    case remote
    case watch
    case party

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .assets: return "Assets"
        case .remote: return "Remote"
        case .watch: return "Watch"
        case .party: return "Party"
        }
    }

    public var systemImage: String {
        switch self {
        case .assets: return "photo.stack"
        case .remote: return "dial.medium"
        case .watch: return "tv"
        case .party: return "person.3"
        }
    }
}

public enum WatchSubtab: String, CaseIterable, Identifiable, Sendable {
    case chat
    case agent
    case story
    case game

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .chat: return "Room Chat"
        case .agent: return "Agent"
        case .story: return "Story"
        case .game: return "Game"
        }
    }
}

public struct RemoteToast: Equatable, Identifiable, Sendable {
    public enum Kind: Sendable { case info, error }
    public let id = UUID()
    public let message: String
    public let kind: Kind

    public init(message: String, kind: Kind = .error) {
        self.message = message
        self.kind = kind
    }
}

public enum ClipRecordingPhase: Equatable, Sendable {
    case idle
    case starting
    case recording(startedAt: Date)
    case processing
}

@MainActor
@Observable
public final class TheaterRemoteStore {
    public let theaterID: String
    public var joinKey: String
    public let currentUser: AuthUser?
    public let apiClient: NarratronAPIClient
    public let featureFlags: NarratronFeatureFlags
    public let aiConsentStore: AIDataSharingConsentStore

    public var status: RemoteStatus?
    public var activeToolIndicators: [ToolActivityIndicator] = []
    public var batonState: BatonState?
    public var isConnected: Bool = false
    public var isBusy: Bool = false
    public var selectedTab: RemoteTab = .remote
    public var selectedWatchSubtab: WatchSubtab = .chat
    public var toast: RemoteToast?

    // Assets & playlists
    public var scenes: [RemoteSceneAsset] = []
    public var characters: [RemoteSceneAsset] = []
    public var animations: [RemoteSceneAsset] = []
    public var playlists: [RemotePlaylistGroup] = []
    public var isLoadingAssets: Bool = false
    public var isLoadingPlaylists: Bool = false
    public var assetErrorMessage: String?

    // Chat & story log
    public var chatMessages: [ChatMessageItem] = []
    public var storyTurns: [StoryLogTurn] = []
    public var isLoadingStoryLog: Bool = false

    // User blocking
    public var blockedUsers: [BlockedUser] = []
    public var isLoadingBlockedUsers: Bool = false

    // Baton request modal
    public var incomingBatonRequest: BatonRequest?
    public var batonSecondsRemaining: Double = 0

    // Clip recording
    public var clipPhase: ClipRecordingPhase = .idle
    public var clipStatusMessage: String = ""
    public var recordedClipURL: URL?

    // Callbacks wired by the iOS app layer for native audio playback & external stage
    public var onSpeechReady: ((String, Int) -> Void)?
    public var onStatusUpdated: ((RemoteStatus) -> Void)?
    public var onAIDataSharingConsentRequired: ((AIDataSharingAction) -> Void)?

    private let canvasSocket = TheaterWebSocketStream<CanvasStateSocketEvent>()
    private let doodleSocket = TheaterWebSocketStream<DoodleSocketEvent>()
    private let clipSocket = ClipRecordingSocketClient()

    private var pollTask: Task<Void, Never>?
    private var toolExpiryTask: Task<Void, Never>?
    private var toolActivityTracker = ToolActivityTracker()
    private var batonTimerTask: Task<Void, Never>?
    private var toastTask: Task<Void, Never>?
    private var canvasReconnectTask: Task<Void, Never>?
    private var doodleReconnectTask: Task<Void, Never>?
    private var isRunning: Bool = false
    private var connectionID = UUID()
    private var lastStoryLogRaw: String?

    public init(
        theaterID: String,
        joinKey: String = "",
        currentUser: AuthUser?,
        apiClient: NarratronAPIClient,
        featureFlags: NarratronFeatureFlags = .default,
        aiConsentStore: AIDataSharingConsentStore = AIDataSharingConsentStore()
    ) {
        self.theaterID = theaterID
        self.joinKey = joinKey
        self.currentUser = currentUser
        self.apiClient = apiClient
        self.featureFlags = featureFlags
        self.aiConsentStore = aiConsentStore
    }

    public var hasAIDataSharingConsent: Bool {
        aiConsentStore.hasConsent
    }

    /// Checks whether the active user has granted third-party AI data sharing consent
    /// for the current disclosure version. When denied, notifies the UI consent prompt
    /// handler (or shows a toast if no interactive prompt handler is attached) and returns `false`.
    @discardableResult
    public func requireAIDataSharingConsent(for action: AIDataSharingAction) -> Bool {
        guard aiConsentStore.hasConsent else {
            if let handler = onAIDataSharingConsentRequired {
                handler(action)
            } else {
                showToast("Allow third-party AI data sharing before using AI features.", kind: .error)
            }
            return false
        }
        return true
    }

    public static func isSuggestionMessage(_ text: String) -> Bool {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let firstToken = trimmed.split(maxSplits: 1, whereSeparator: \.isWhitespace).first else {
            return false
        }
        return firstToken.lowercased() == "/suggest"
    }

    // MARK: - Role-Gated Permissions (matching frontend/remote/remote.ts)

    public var isOwner: Bool {
        if let status {
            return status.isOwner
        }
        if let user = currentUser, let owner = batonState?.owner {
            return user.id == owner.id
        }
        return false
    }

    public var isOrator: Bool {
        if let baton = batonState, let user = currentUser {
            if let active = baton.activeOrator {
                return user.id == active.id
            }
            if let owner = baton.owner {
                return user.id == owner.id
            }
        }
        return status?.isOrator ?? false
    }

    public var visibleTabs: [RemoteTab] {
        var tabs: [RemoteTab] = []
        if isOrator {
            tabs.append(.assets)
            tabs.append(.remote)
        }
        tabs.append(.watch)
        tabs.append(.party)
        return tabs
    }

    public var visibleWatchSubtabs: [WatchSubtab] {
        var subtabs: [WatchSubtab] = [.chat, .agent]
        if status?.isAdventureMode == true {
            subtabs.append(.story)
        }
        if featureFlags.hostedGamePanelsEnabled, status?.hasGameState == true {
            subtabs.append(.game)
        }
        return subtabs
    }

    public var canControlLiveAgent: Bool {
        status?.agentRunning == true && isOrator && !isBusy
    }

    public var canUseTheaterControls: Bool {
        status != nil && isOrator && !isBusy
    }

    public var blockedUsernames: Set<String> {
        Set(blockedUsers.map { $0.username.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() })
    }

    public var visibleChatMessages: [ChatMessageItem] {
        let blocked = blockedUsernames
        guard !blocked.isEmpty else { return chatMessages }
        return chatMessages.filter { !$0.isFromBlockedUser(blocked) }
    }

    public func isUserBlocked(username: String? = nil, userID: Int? = nil) -> Bool {
        if let userID, blockedUsers.contains(where: { $0.userID == userID }) {
            return true
        }
        if let username {
            let lowered = username.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if !lowered.isEmpty && blockedUsernames.contains(lowered) {
                return true
            }
        }
        return false
    }

    // MARK: - Lifecycle

    public func start() {
        guard !isRunning else { return }
        isRunning = true
        Task { await refreshNow() }
        Task { await refreshBlockedUsers() }
        connectCanvasSocket()
        connectDoodleSocket()
        startPollingLoop()
        startToolExpiryLoop()
    }

    public func stop() {
        isRunning = false
        isConnected = false
        connectionID = UUID()
        pollTask?.cancel()
        pollTask = nil
        toolExpiryTask?.cancel()
        toolExpiryTask = nil
        toolActivityTracker.reset()
        activeToolIndicators = []
        stopBatonCountdown()
        canvasReconnectTask?.cancel()
        canvasReconnectTask = nil
        doodleReconnectTask?.cancel()
        doodleReconnectTask = nil
        canvasSocket.disconnect()
        doodleSocket.disconnect()
        clipSocket.cancel()
        clipPhase = .idle
        clearRecordedClip()
    }

    public func reconnectAfterNetworkChange() {
        guard isRunning else { return }
        connectCanvasSocket()
        connectDoodleSocket()
        Task { await refreshNow() }
    }

    // MARK: - Polling & Sockets

    private func startPollingLoop() {
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(2))
                guard !Task.isCancelled, let self, self.isRunning else { break }
                if !self.isBusy {
                    await self.refreshNow()
                }
            }
        }
    }

    private func startToolExpiryLoop() {
        toolExpiryTask?.cancel()
        toolExpiryTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(1))
                guard !Task.isCancelled, let self, self.isRunning else { break }
                let updated = self.toolActivityTracker.update(with: nil)
                if updated != self.activeToolIndicators {
                    self.activeToolIndicators = updated
                }
            }
        }
    }

    public func refreshNow() async {
        let refreshConnection = connectionID
        do {
            let next = try await apiClient.fetchRemoteStatus(
                theaterID: theaterID,
                joinKey: joinKey.isEmpty ? nil : joinKey
            )
            guard connectionID == refreshConnection, !Task.isCancelled else { return }
            status = next
            activeToolIndicators = toolActivityTracker.update(with: next.toolActivity)
            isConnected = true
            if let serverKey = next.joinKey, !serverKey.isEmpty {
                joinKey = serverKey
            }
            reconcileSelectedTabs()
            await refreshBatonState()
            guard connectionID == refreshConnection, !Task.isCancelled else { return }
            if let status { onStatusUpdated?(status) }
            if selectedTab == .watch {
                await refreshChat()
                if selectedWatchSubtab == .story && next.isAdventureMode {
                    await refreshStoryLog()
                }
            }
        } catch {
            guard connectionID == refreshConnection, !Task.isCancelled else { return }
            isConnected = false
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func reconcileSelectedTabs() {
        let allowed = visibleTabs
        if !allowed.contains(selectedTab) {
            if isOrator {
                selectedTab = .remote
            } else if isOwner {
                selectedTab = .party
            } else {
                selectedTab = .watch
            }
        }
        let allowedWatch = visibleWatchSubtabs
        if !allowedWatch.contains(selectedWatchSubtab) {
            selectedWatchSubtab = .chat
        }
    }

    private func connectCanvasSocket() {
        let connection = connectionID
        Task { [weak self] in
            guard let self else { return }
            let env = await apiClient.environment
            let token = await apiClient.currentToken()
            guard isRunning, connectionID == connection else { return }
            var query = [URLQueryItem(name: "theater_id", value: theaterID)]
            if !joinKey.isEmpty {
                query.append(URLQueryItem(name: "join_key", value: joinKey))
            }
            let url = env.webSocketURL(path: "/ws/canvas-state", queryItems: query)
            canvasSocket.connect(
                url: url,
                bearerToken: token,
                onEvent: { [weak self] event in
                    Task { @MainActor in
                        guard let self, self.connectionID == connection else { return }
                        self.handleCanvasSocketEvent(event)
                    }
                },
                onClose: { [weak self] in
                    Task { @MainActor in
                        self?.scheduleCanvasReconnect()
                    }
                }
            )
        }
    }

    private func scheduleCanvasReconnect() {
        guard isRunning else { return }
        canvasReconnectTask?.cancel()
        canvasReconnectTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(3))
            guard !Task.isCancelled else { return }
            self?.connectCanvasSocket()
        }
    }

    private func handleCanvasSocketEvent(_ event: CanvasStateSocketEvent) {
        if event.type == "scene_speech_ready",
           let audioURL = event.audioURL,
           let generation = event.speechGeneration {
            onSpeechReady?(audioURL, generation)
        }
        if event.type == "state_ready"
            || (event.type == "state_changed" && (event.domains?.contains("latest") == true)) {
            if !isBusy {
                Task { await refreshNow() }
            }
        }
    }

    private func connectDoodleSocket() {
        let connection = connectionID
        Task { [weak self] in
            guard let self else { return }
            let env = await apiClient.environment
            let token = await apiClient.currentToken()
            guard isRunning, connectionID == connection else { return }
            var query = [URLQueryItem(name: "theater_id", value: theaterID)]
            if !joinKey.isEmpty {
                query.append(URLQueryItem(name: "join_key", value: joinKey))
            }
            let url = env.webSocketURL(path: "/ws/doodle", queryItems: query)
            doodleSocket.connect(
                url: url,
                bearerToken: token,
                onEvent: { [weak self] event in
                    Task { @MainActor in
                        if let self, self.connectionID == connection,
                           event.type == "baton_state", let baton = event.batonState {
                            self.applyBatonState(baton, overrideViewers: event.activeViewers)
                        }
                    }
                },
                onClose: { [weak self] in
                    Task { @MainActor in
                        self?.scheduleDoodleReconnect()
                    }
                }
            )
        }
    }

    private func scheduleDoodleReconnect() {
        guard isRunning else { return }
        doodleReconnectTask?.cancel()
        doodleReconnectTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(3))
            guard !Task.isCancelled else { return }
            self?.connectDoodleSocket()
        }
    }

    // MARK: - Remote Actions

    public func toggleAgent() async {
        guard let current = status else { return }
        let start = !current.agentRunning
        if start {
            guard requireAIDataSharingConsent(for: .startAgent) else { return }
        }
        await performControlAction(successMessage: start ? "Agent started." : "Agent stopped.") {
            if start {
                try await self.apiClient.startAgent(theaterID: self.theaterID)
            } else {
                try await self.apiClient.stopAgent(theaterID: self.theaterID)
            }
        }
    }

    /// Stops an active live AI agent session when the active orator revokes AI data sharing consent.
    public func stopAgentForConsentRevocation() async {
        guard status?.agentRunning == true, isOrator else { return }
        await performControlAction(successMessage: "AI data sharing revoked. Live agent stopped.") {
            try await self.apiClient.stopAgent(theaterID: self.theaterID)
        }
    }

    public func toggleCollaboration() async {
        guard let current = status else { return }
        let next = !current.viewerCollabEnabled
        await performControlAction(successMessage: "Collaboration \(next ? "on" : "off").") {
            try await self.apiClient.setCollaboration(theaterID: self.theaterID, enabled: next)
        }
    }

    public func triggerOratorAction(_ action: OratorActionKind) async {
        if action.requiresAIDataSharingConsent {
            guard requireAIDataSharingConsent(for: .generateMedia(action)) else { return }
        }
        await performControlAction(successMessage: nil) {
            try await self.apiClient.triggerOratorAction(theaterID: self.theaterID, action: action)
        }
    }

    public func sendCommand(_ text: String) async -> Bool {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            showToast("Enter an instruction first.", kind: .error)
            return false
        }
        guard requireAIDataSharingConsent(for: .typedDirection) else { return false }
        return await performControlAction(successMessage: "Instruction sent.") {
            try await self.apiClient.sendOratorCommand(theaterID: self.theaterID, text: trimmed)
        }
    }

    public func updateTheaterConfig(prompt: String) async throws -> TheaterConfigUpdateResponse? {
        let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw NarratronAPIError.httpError(
                statusCode: 400,
                message: "Describe the configuration change you want to make."
            )
        }
        guard requireAIDataSharingConsent(for: .configUpdate) else { return nil }
        guard !isBusy else {
            throw NarratronAPIError.httpError(
                statusCode: 409,
                message: "Another theater action is already in progress. Please try again."
            )
        }
        isBusy = true
        defer { isBusy = false }

        let wasAgentRunning = status?.agentRunning == true
        try? await apiClient.stopAgent(theaterID: theaterID)

        let response: TheaterConfigUpdateResponse
        do {
            response = try await apiClient.updateTheaterConfigNaturalLanguage(
                theaterID: theaterID,
                prompt: trimmed
            )
        } catch {
            if wasAgentRunning {
                try? await apiClient.startAgent(theaterID: theaterID)
            }
            await refreshNow()
            throw error
        }

        if response.changed || wasAgentRunning {
            do {
                try await apiClient.startAgent(theaterID: theaterID)
                if response.changed {
                    showToast("Theater config saved and agent restarted.", kind: .info)
                }
            } catch {
                if response.changed {
                    showToast(
                        "Theater config saved, but could not start agent: \(error.localizedDescription)",
                        kind: .error
                    )
                } else {
                    showToast("Could not restart agent: \(error.localizedDescription)", kind: .error)
                }
            }
        }
        await refreshNow()
        return response
    }

    @discardableResult
    private func performControlAction(
        successMessage: String?,
        operation: () async throws -> Void
    ) async -> Bool {
        guard !isBusy else { return false }
        isBusy = true
        defer { isBusy = false }
        do {
            try await operation()
            if let successMessage {
                showToast(successMessage, kind: .info)
            }
            await refreshNow()
            return true
        } catch {
            showToast(error.localizedDescription, kind: .error)
            await refreshNow()
            return false
        }
    }

    // MARK: - Assets & Playlists

    public func loadAssets(force: Bool = false) async {
        if isLoadingAssets && !force { return }
        isLoadingAssets = true
        assetErrorMessage = nil
        defer { isLoadingAssets = false }
        do {
            async let scenesTask = apiClient.fetchAssets(theaterID: theaterID, kind: .scenes)
            async let charsTask = apiClient.fetchAssets(theaterID: theaterID, kind: .characters)
            async let animsTask = apiClient.fetchAssets(theaterID: theaterID, kind: .animations)
            scenes = try await scenesTask
            characters = (try await charsTask).filter { $0.mediaPath != nil }
            animations = try await animsTask
        } catch {
            assetErrorMessage = error.localizedDescription
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func pushAsset(_ asset: RemoteSceneAsset, kind: VisualAssetKind) async {
        guard isOrator else { return }
        await performControlAction(successMessage: "Sent \"\(asset.name)\" to canvas.") {
            try await self.apiClient.pushAsset(theaterID: self.theaterID, kind: kind, assetID: asset.id)
        }
    }

    public func loadPlaylists() async {
        isLoadingPlaylists = true
        defer { isLoadingPlaylists = false }
        do {
            playlists = try await apiClient.fetchPlaylists(theaterID: theaterID)
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func playPlaylistOrTrack(id: String, label: String) async {
        guard isOrator else { return }
        await performControlAction(successMessage: id == "no_music" ? "Music stopped." : "Playing \(label).") {
            try await self.apiClient.pushPlaylistOrTrack(theaterID: self.theaterID, id: id)
        }
    }

    // MARK: - Baton & Party

    public func refreshBatonState() async {
        let connection = connectionID
        if let fetched = try? await apiClient.fetchBatonState(theaterID: theaterID, joinKey: joinKey),
           connectionID == connection, !Task.isCancelled, fetched.detail == nil {
            applyBatonState(fetched, overrideViewers: nil)
        }
    }

    public func applyBatonState(_ state: BatonState, overrideViewers: [BatonUser]?) {
        let merged = BatonState(
            owner: state.owner,
            activeOrator: state.activeOrator,
            contributors: state.contributors,
            activeViewers: overrideViewers ?? state.activeViewers,
            batonRequest: state.batonRequest,
            detail: state.detail
        )
        batonState = merged
        reconcileSelectedTabs()

        if let req = merged.batonRequest, let user = currentUser, req.targetUserID == user.id {
            startBatonCountdown(req)
        } else {
            stopBatonCountdown()
        }
    }

    private func startBatonCountdown(_ request: BatonRequest) {
        if incomingBatonRequest == request && batonTimerTask != nil {
            return
        }
        let total = Double(request.timeoutSeconds ?? 30)
        let deadline = request.expirationDate ?? Date().addingTimeInterval(total)
        guard deadline.timeIntervalSinceNow > 0 else {
            stopBatonCountdown()
            return
        }
        incomingBatonRequest = request
        batonSecondsRemaining = deadline.timeIntervalSinceNow
        batonTimerTask?.cancel()
        batonTimerTask = Task { [weak self] in
            while !Task.isCancelled {
                let remaining = max(0, deadline.timeIntervalSinceNow)
                self?.batonSecondsRemaining = remaining
                if remaining <= 0 {
                    self?.stopBatonCountdown()
                    break
                }
                try? await Task.sleep(for: .milliseconds(100))
            }
        }
    }

    private func stopBatonCountdown() {
        batonTimerTask?.cancel()
        batonTimerTask = nil
        incomingBatonRequest = nil
        batonSecondsRemaining = 0
    }

    public func acceptBatonPass() async {
        stopBatonCountdown()
        do {
            let updated = try await apiClient.acceptBatonPass(theaterID: theaterID)
            applyBatonState(updated, overrideViewers: nil)
            showToast("You accepted the baton! You are now the active orator.", kind: .info)
            await refreshNow()
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func declineBatonPass() async {
        stopBatonCountdown()
        do {
            let updated = try await apiClient.declineBatonPass(theaterID: theaterID)
            applyBatonState(updated, overrideViewers: nil)
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func takeBackBaton() async {
        do {
            let updated = try await apiClient.takeBackBaton(theaterID: theaterID)
            applyBatonState(updated, overrideViewers: nil)
            showToast("Baton taken back.", kind: .info)
            await refreshNow()
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func addContributor(_ userID: Int) async {
        do {
            let updated = try await apiClient.addContributor(theaterID: theaterID, targetUserID: userID)
            applyBatonState(updated, overrideViewers: nil)
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func removeContributor(_ userID: Int) async {
        do {
            let updated = try await apiClient.removeContributor(theaterID: theaterID, targetUserID: userID)
            applyBatonState(updated, overrideViewers: nil)
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func requestBatonPass(to userID: Int) async {
        do {
            let updated = try await apiClient.requestBatonPass(theaterID: theaterID, targetUserID: userID)
            applyBatonState(updated, overrideViewers: nil)
            showToast("Baton pass requested (30s)…", kind: .info)
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func submitReport(type: TheaterReportType, details: String) async throws {
        _ = try await apiClient.submitTheaterReport(
            theaterID: theaterID,
            type: type,
            details: details,
            joinKey: joinKey.isEmpty ? nil : joinKey
        )
        showToast(
            type.isFeedback
                ? "Feedback sent. Thank you for helping improve Narratron."
                : "Report sent. Thank you for helping keep theaters safe.",
            kind: .info
        )
    }

    // MARK: - User Blocking

    public func refreshBlockedUsers() async {
        guard currentUser != nil else {
            blockedUsers = []
            return
        }
        let connection = connectionID
        isLoadingBlockedUsers = true
        defer { isLoadingBlockedUsers = false }
        if let fetched = try? await apiClient.fetchBlockedUsers(),
           connectionID == connection, !Task.isCancelled {
            blockedUsers = fetched
        }
    }

    @discardableResult
    public func blockUser(username: String? = nil, userID: Int? = nil) async -> Bool {
        do {
            let blocked = try await apiClient.blockUser(username: username, userID: userID)
            blockedUsers.removeAll { $0.userID == blocked.userID }
            blockedUsers.insert(blocked, at: 0)
            let blockedSet = blockedUsernames
            chatMessages.removeAll { $0.isFromBlockedUser(blockedSet) }
            showToast("Blocked @\(blocked.username). Their messages are now hidden.", kind: .info)
            await refreshChat()
            await refreshBatonState()
            return true
        } catch {
            showToast(error.localizedDescription, kind: .error)
            return false
        }
    }

    @discardableResult
    public func unblockUser(username: String) async -> Bool {
        do {
            try await apiClient.unblockUser(username: username)
            let lowered = username.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            blockedUsers.removeAll { $0.username.lowercased() == lowered }
            showToast("Unblocked @\(username).", kind: .info)
            await refreshChat()
            return true
        } catch {
            showToast(error.localizedDescription, kind: .error)
            return false
        }
    }

    // MARK: - Chat & Story Log

    public func refreshChat() async {
        if let messages = try? await apiClient.fetchChat(
            theaterID: theaterID,
            joinKey: joinKey.isEmpty ? nil : joinKey
        ) {
            let blocked = blockedUsernames
            chatMessages = blocked.isEmpty ? messages : messages.filter { !$0.isFromBlockedUser(blocked) }
        }
    }

    public func sendChatMessage(_ text: String, asSuggestion: Bool = false) async -> Bool {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        let isSuggestion = asSuggestion || Self.isSuggestionMessage(trimmed)
        if isSuggestion {
            guard requireAIDataSharingConsent(for: .chatSuggestion) else { return false }
        }
        let body = asSuggestion ? "/suggest \(trimmed)" : trimmed
        let author = currentUser?.effectiveDisplayName ?? "Mobile Guest"
        do {
            try await apiClient.postChat(
                theaterID: theaterID,
                author: author,
                text: body,
                joinKey: joinKey.isEmpty ? nil : joinKey
            )
            await refreshChat()
            return true
        } catch {
            showToast(error.localizedDescription, kind: .error)
            return false
        }
    }

    public func upvoteSuggestion(author: String) async {
        guard let voter = currentUser?.effectiveDisplayName else { return }
        do {
            try await apiClient.upvoteSuggestion(theaterID: theaterID, suggestionAuthor: author, voter: voter, joinKey: joinKey)
            await refreshChat()
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func withdrawMySuggestion() async {
        guard let author = currentUser?.effectiveDisplayName else { return }
        do {
            try await apiClient.withdrawSuggestion(theaterID: theaterID, author: author, joinKey: joinKey)
            await refreshChat()
        } catch {
            showToast(error.localizedDescription, kind: .error)
        }
    }

    public func refreshStoryLog() async {
        if isLoadingStoryLog { return }
        isLoadingStoryLog = true
        defer { isLoadingStoryLog = false }
        do {
            let raw = try await apiClient.fetchStoryLogText(
                theaterID: theaterID,
                joinKey: joinKey.isEmpty ? nil : joinKey
            )
            guard raw != lastStoryLogRaw else { return }
            lastStoryLogRaw = raw
            storyTurns = StoryLogTurn.parseJSONL(raw)
        } catch {
            // Non-fatal during polling
        }
    }

    // MARK: - Clip Recording

    public func toggleClipRecording() {
        switch clipPhase {
        case .idle:
            guard isOrator else { return }
            clearRecordedClip()
            clipPhase = .starting
            clipStatusMessage = "Preparing the clip stage…"
            let connection = connectionID
            Task { [weak self] in
                guard let self else { return }
                let env = await apiClient.environment
                let token = await apiClient.currentToken()
                guard isRunning, connectionID == connection else { return }
                clipSocket.start(environment: env, theaterID: theaterID, bearerToken: token) { [weak self] event in
                    Task { @MainActor in
                        guard let self, self.connectionID == connection else { return }
                        self.handleClipEvent(event)
                    }
                }
            }
        case .recording:
            clipPhase = .processing
            clipStatusMessage = "Preparing your clip…"
            clipSocket.stop()
        case .starting, .processing:
            break
        }
    }

    public func clearRecordedClip() {
        if let url = recordedClipURL {
            try? FileManager.default.removeItem(at: url)
        }
        recordedClipURL = nil
        clipStatusMessage = ""
    }

    private func handleClipEvent(_ event: ClipRecordingEvent) {
        switch event {
        case .recording:
            clipPhase = .recording(startedAt: Date())
            clipStatusMessage = ""
        case .processing:
            clipPhase = .processing
            clipStatusMessage = "Preparing your clip…"
        case .finished(let mp4Data):
            clipPhase = .idle
            let fileURL = FileManager.default.temporaryDirectory
                .appendingPathComponent("narratron-clip-\(UUID().uuidString).mp4")
            do {
                try mp4Data.write(to: fileURL, options: .atomic)
                recordedClipURL = fileURL
                clipStatusMessage = "Clip ready."
                showToast("Clip recorded! Tap Preview or Share.", kind: .info)
            } catch {
                clipStatusMessage = "Could not save clip locally."
            }
        case .error(let message):
            clipPhase = .idle
            clipStatusMessage = message
            showToast(message, kind: .error)
        }
    }

    // MARK: - Toast

    public func showToast(_ message: String, kind: RemoteToast.Kind = .error) {
        toast = RemoteToast(message: message, kind: kind)
        toastTask?.cancel()
        toastTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(5))
            guard !Task.isCancelled else { return }
            self?.toast = nil
        }
    }
}
