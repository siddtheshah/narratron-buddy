import Foundation
import Testing
@testable import NarratronKit

private final class RecordingHTTPTransport: HTTPTransport, @unchecked Sendable {
    var recordedRequests: [URLRequest] = []
    var handler: (@Sendable (URLRequest) throws -> (Data, URLResponse))?

    func data(for request: URLRequest) async throws -> (Data, URLResponse) {
        recordedRequests.append(request)
        guard let handler else {
            let response = HTTPURLResponse(
                url: request.url!,
                statusCode: 200,
                httpVersion: nil,
                headerFields: nil
            )!
            return (Data(#"{"status":"ok"}"#.utf8), response)
        }
        return try handler(request)
    }
}

@Suite("AIDataSharingConsent")
struct AIDataSharingConsentTests {
    private func makeDefaults() throws -> (UserDefaults, String) {
        let suite = "narratron-ai-consent-test-\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        return (defaults, suite)
    }

    @Test("Disclosure lists exact third-party AI providers, data categories, and policy URLs")
    func disclosureMatchesPrivacyPolicy() {
        let providerIDs = AIDataSharingDisclosure.providers.map(\.id)
        #expect(providerIDs == ["openai", "google", "fal"])

        let providerNames = AIDataSharingDisclosure.providers.map(\.name)
        #expect(providerNames.contains(where: { $0.contains("OpenAI") }))
        #expect(providerNames.contains(where: { $0.contains("Google") && $0.contains("Gemini") }))
        #expect(providerNames.contains(where: { $0.contains("fal.ai") }))

        for provider in AIDataSharingDisclosure.providers {
            #expect(provider.privacyPolicyURL.scheme == "https")
            #expect(!provider.purpose.isEmpty)
            #expect(!provider.dataShared.isEmpty)
        }

        let categoryIDs = Set(AIDataSharingDisclosure.dataCategories.map(\.id))
        #expect(categoryIDs == ["voice", "directions", "suggestions", "context"])

        #expect(AIDataSharingDisclosure.privacyPolicyURL().absoluteString == "https://narratron.app/privacy")
        #expect(AIDataSharingDisclosure.termsOfUseURL().absoluteString == "https://narratron.app/terms")

        let local = ServerEnvironment.localDefault
        #expect(AIDataSharingDisclosure.privacyPolicyURL(for: local).absoluteString == "http://127.0.0.1:8000/privacy")
        #expect(AIDataSharingDisclosure.termsOfUseURL(for: local).absoluteString == "http://127.0.0.1:8000/terms")
    }

    @MainActor
    @Test("Consent defaults to denied, persists per account and origin, and re-prompts on version changes")
    func defaultStatePersistenceScopingAndVersioning() throws {
        let (defaults, suite) = try makeDefaults()
        defer { defaults.removePersistentDomain(forName: suite) }

        let prod = ServerEnvironment.production
        let custom = ServerEnvironment(baseURL: URL(string: "https://staging.narratron.test")!)

        // Denied when signed out (no active scope)
        let store = AIDataSharingConsentStore(userDefaults: defaults, currentVersion: "2026-11-v1")
        #expect(!store.hasConsent)
        #expect(!store.shouldPromptInLobby)
        #expect(store.statusLabel == "Not Granted")
        store.grantConsent() // no-op when signed out
        #expect(!store.hasConsent)

        // Denied by default for newly signed-in user 7
        store.setActiveAccount(userID: 7, environment: prod)
        #expect(!store.hasConsent)
        #expect(store.shouldPromptInLobby)
        #expect(store.statusLabel == "Not Granted")

        // Granting consent sets state and persists across a fresh store instance
        let grantedAt = Date(timeIntervalSince1970: 1_795_890_000)
        store.grantConsent(at: grantedAt)
        #expect(store.hasConsent)
        #expect(!store.shouldPromptInLobby)
        #expect(store.statusLabel == "Allowed")
        #expect(store.record?.version == "2026-11-v1")
        #expect(store.record?.updatedAt == grantedAt)

        let reloaded = AIDataSharingConsentStore(userDefaults: defaults, currentVersion: "2026-11-v1")
        reloaded.setActiveAccount(userID: 7, environment: prod)
        #expect(reloaded.hasConsent)
        #expect(reloaded.statusLabel == "Allowed")

        // Different account on same origin does NOT inherit consent
        reloaded.setActiveAccount(userID: 8, environment: prod)
        #expect(!reloaded.hasConsent)
        #expect(reloaded.statusLabel == "Not Granted")

        // Same user on a different server origin does NOT inherit consent
        reloaded.setActiveAccount(userID: 7, environment: custom)
        #expect(!reloaded.hasConsent)
        #expect(reloaded.statusLabel == "Not Granted")

        // Version bump forces re-consent for previously consented user
        let upgraded = AIDataSharingConsentStore(userDefaults: defaults, currentVersion: "2027-01-v2")
        upgraded.setActiveAccount(userID: 7, environment: prod)
        #expect(!upgraded.hasConsent)
        #expect(upgraded.needsReconsentForNewVersion)
        #expect(upgraded.shouldPromptInLobby)
        #expect(upgraded.statusLabel == "Update Required")

        upgraded.grantConsent()
        #expect(upgraded.hasConsent)
        #expect(!upgraded.needsReconsentForNewVersion)
        #expect(upgraded.statusLabel == "Allowed")
    }

    @MainActor
    @Test("Revoking consent persists, fires revocation observers, and blocks subsequent voice and AI actions")
    func revocationNotifiesObserversAndBlocksSubsequentSends() throws {
        let (defaults, suite) = try makeDefaults()
        defer { defaults.removePersistentDomain(forName: suite) }

        let store = AIDataSharingConsentStore(userDefaults: defaults)
        store.setActiveAccount(userID: 42, environment: .production)

        var revocationCount = 0
        let observerID = store.addRevocationObserver {
            revocationCount += 1
        }

        store.grantConsent()
        #expect(store.hasConsent)
        #expect(revocationCount == 0)

        store.revokeConsent()
        #expect(!store.hasConsent)
        #expect(store.statusLabel == "Revoked")
        #expect(revocationCount == 1)

        // Revocation persists across reload
        let reloaded = AIDataSharingConsentStore(userDefaults: defaults)
        reloaded.setActiveAccount(userID: 42, environment: .production)
        #expect(!reloaded.hasConsent)
        #expect(!reloaded.shouldPromptInLobby)
        #expect(reloaded.statusLabel == "Revoked")

        // Removing observer prevents further notifications
        store.removeRevocationObserver(observerID)
        store.grantConsent()
        store.revokeConsent()
        #expect(revocationCount == 1)
    }

    @MainActor
    @Test("Unconsented AI actions are gated without network requests, then allowed after explicit consent")
    func gatesAIActionsUntilConsentGrantedAndAfterRevocation() async throws {
        let (defaults, suite) = try makeDefaults()
        defer { defaults.removePersistentDomain(forName: suite) }

        let consentStore = AIDataSharingConsentStore(userDefaults: defaults)
        consentStore.setActiveAccount(userID: 7, environment: .production)

        let transport = RecordingHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_ai")

        let remoteStore = TheaterRemoteStore(
            theaterID: "stage",
            joinKey: "KEY-1",
            currentUser: AuthUser(id: 7, username: "orator"),
            apiClient: client,
            aiConsentStore: consentStore
        )
        remoteStore.status = RemoteStatus(
            theaterID: "stage",
            agentRunning: false,
            isOwner: true,
            isOrator: true
        )

        var promptedActions: [AIDataSharingAction] = []
        remoteStore.onAIDataSharingConsentRequired = { action in
            promptedActions.append(action)
        }

        // 1. While unconsented, ALL AI-backed inputs/actions are blocked with zero HTTP requests
        await remoteStore.toggleAgent()
        let sentCommand = await remoteStore.sendCommand("Describe the tavern")
        let sentSuggestionButton = await remoteStore.sendChatMessage("A dragon lands", asSuggestion: true)
        let sentSuggestionSlash = await remoteStore.sendChatMessage("  /SUGGEST A storm rolls in", asSuggestion: false)
        await remoteStore.triggerOratorAction(.newImage)
        await remoteStore.triggerOratorAction(.newMusic)
        await remoteStore.triggerOratorAction(.updateStory)
        await remoteStore.triggerOratorAction(.updateUI)
        let liveVoiceAllowed = remoteStore.requireAIDataSharingConsent(for: .liveVoice)
        let backgroundVoiceAllowed = remoteStore.requireAIDataSharingConsent(for: .backgroundVoice)

        #expect(!sentCommand)
        #expect(!sentSuggestionButton)
        #expect(!sentSuggestionSlash)
        #expect(!liveVoiceAllowed)
        #expect(!backgroundVoiceAllowed)
        #expect(transport.recordedRequests.isEmpty)
        #expect(promptedActions == [
            .startAgent,
            .typedDirection,
            .chatSuggestion,
            .chatSuggestion,
            .generateMedia(.newImage),
            .generateMedia(.newMusic),
            .generateMedia(.updateStory),
            .generateMedia(.updateUI),
            .liveVoice,
            .backgroundVoice,
        ])

        // 2. Non-AI actions (regular chat, scene navigation, stopping a running agent) remain allowed
        transport.handler = { request in
            let url = try #require(request.url)
            let body: String
            if url.path == "/api/chat" && request.httpMethod == "GET" {
                body = "[]"
            } else if url.path == "/api/theaters/stage/remote" {
                body = #"{"theater_id":"stage","agent_running":false,"is_owner":true,"is_orator":true}"#
            } else if url.path == "/api/theaters/stage/baton" {
                body = #"{}"#
            } else if url.path == "/api/latest" {
                body = #"{}"#
            } else {
                body = #"{"status":"ok"}"#
            }
            return (Data(body.utf8), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        }

        let sentRegularChat = await remoteStore.sendChatMessage("Hello everyone!", asSuggestion: false)
        #expect(sentRegularChat)
        #expect(transport.recordedRequests.contains(where: { $0.url?.path == "/api/chat" && $0.httpMethod == "POST" }))

        transport.recordedRequests.removeAll()
        await remoteStore.triggerOratorAction(.nextImage)
        #expect(transport.recordedRequests.contains(where: { $0.url?.path == "/api/theaters/stage/orator-action" }))

        // Stopping an already-running agent is allowed even without consent
        transport.recordedRequests.removeAll()
        remoteStore.status = RemoteStatus(theaterID: "stage", agentRunning: true, isOwner: true, isOrator: true)
        await remoteStore.toggleAgent()
        #expect(transport.recordedRequests.contains(where: { $0.url?.path == "/api/theaters/stage/agent/stop" }))

        // 3. After explicit consent, AI actions succeed and transmit as expected
        consentStore.grantConsent()
        promptedActions.removeAll()
        transport.recordedRequests.removeAll()

        remoteStore.status = RemoteStatus(theaterID: "stage", agentRunning: false, isOwner: true, isOrator: true)
        await remoteStore.toggleAgent()
        #expect(transport.recordedRequests.contains(where: { $0.url?.path == "/api/theaters/stage/agent/start" }))

        transport.recordedRequests.removeAll()
        let allowedCommand = await remoteStore.sendCommand("Introduce the innkeeper")
        #expect(allowedCommand)
        #expect(transport.recordedRequests.contains(where: { $0.url?.path == "/api/orator/command" }))

        transport.recordedRequests.removeAll()
        let allowedSuggestion = await remoteStore.sendChatMessage("Open the secret trapdoor", asSuggestion: true)
        #expect(allowedSuggestion)
        #expect(transport.recordedRequests.contains(where: { $0.url?.path == "/api/chat" && $0.httpMethod == "POST" }))

        transport.recordedRequests.removeAll()
        await remoteStore.triggerOratorAction(.newImage)
        #expect(transport.recordedRequests.contains(where: { $0.url?.path == "/api/theaters/stage/orator-action" }))
        #expect(remoteStore.requireAIDataSharingConsent(for: .liveVoice))
        #expect(promptedActions.isEmpty)

        // 4. Revoking consent stops active agent and re-blocks all subsequent AI sends
        transport.recordedRequests.removeAll()
        remoteStore.status = RemoteStatus(theaterID: "stage", agentRunning: true, isOwner: true, isOrator: true)
        consentStore.revokeConsent()
        await remoteStore.stopAgentForConsentRevocation()
        #expect(transport.recordedRequests.contains(where: { $0.url?.path == "/api/theaters/stage/agent/stop" }))

        transport.recordedRequests.removeAll()
        await remoteStore.toggleAgent()
        let blockedAfterRevoke = await remoteStore.sendCommand("Should not send")
        let blockedSuggestionAfterRevoke = await remoteStore.sendChatMessage("/suggest Should not send")
        #expect(!blockedAfterRevoke)
        #expect(!blockedSuggestionAfterRevoke)
        #expect(transport.recordedRequests.isEmpty)
        #expect(promptedActions == [.startAgent, .typedDirection, .chatSuggestion])
    }

    @MainActor
    @Test("Session store syncs active user consent scope and clears consent on account deletion")
    func sessionStoreSyncsAndClearsConsentOnAccountDeletion() async throws {
        let (defaults, suite) = try makeDefaults()
        defer { defaults.removePersistentDomain(forName: suite) }

        let transport = RecordingHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_del")

        let session = NarratronSessionStore(apiClient: client, userDefaults: defaults)
        #expect(!session.aiConsentStore.hasConsent)

        session.currentUser = AuthUser(id: 99, username: "alice")
        #expect(!session.aiConsentStore.hasConsent)

        session.aiConsentStore.grantConsent()
        #expect(session.aiConsentStore.hasConsent)

        // Switching accounts isolates consent
        session.currentUser = AuthUser(id: 100, username: "bob")
        #expect(!session.aiConsentStore.hasConsent)

        // Switching back restores Alice's persisted consent
        session.currentUser = AuthUser(id: 99, username: "alice")
        #expect(session.aiConsentStore.hasConsent)

        // Deleting Alice's account clears her stored consent record
        try await session.deleteAccount()
        #expect(!session.aiConsentStore.hasConsent)

        let fresh = AIDataSharingConsentStore(userDefaults: defaults)
        fresh.setActiveAccount(userID: 99, environment: .production)
        #expect(!fresh.hasConsent)
        #expect(fresh.record == nil)
    }
}
