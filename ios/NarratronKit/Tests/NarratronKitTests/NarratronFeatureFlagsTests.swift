import Foundation
import Testing
@testable import NarratronKit

@Suite("NarratronFeatureFlags")
struct NarratronFeatureFlagsTests {
    @Test("Hosted game panels are disabled by default for iOS 1.0")
    func defaultFlagsDisableHostedGamePanels() {
        #expect(NarratronFeatureFlags.hostedGamePanelsEnabled == false)
        #expect(NarratronFeatureFlags.default.hostedGamePanelsEnabled == false)
        #expect(NarratronFeatureFlags().hostedGamePanelsEnabled == false)
    }

    @MainActor
    @Test("Watch -> Game subtab is omitted by default even when theater has game state")
    func watchGameSubtabHiddenByDefault() {
        let client = NarratronAPIClient(
            environment: .localDefault,
            transport: StubHTTPTransport(),
            tokenStore: InMemoryTokenStore()
        )
        let store = TheaterRemoteStore(
            theaterID: "stage",
            currentUser: AuthUser(id: 1, username: "owner"),
            apiClient: client
        )

        store.status = RemoteStatus(
            theaterID: "stage",
            isAdventureMode: true,
            hasGameState: true,
            isOwner: true,
            isOrator: true
        )
        store.selectedWatchSubtab = .game
        store.reconcileSelectedTabs()

        #expect(store.visibleWatchSubtabs == [.chat, .agent, .story])
        #expect(!store.visibleWatchSubtabs.contains(.game))
        #expect(store.selectedWatchSubtab == .chat)
    }

    @MainActor
    @Test("Watch -> Game subtab appears only when explicitly enabled and theater has game state")
    func watchGameSubtabShownWhenExplicitlyEnabled() {
        let client = NarratronAPIClient(
            environment: .localDefault,
            transport: StubHTTPTransport(),
            tokenStore: InMemoryTokenStore()
        )
        let store = TheaterRemoteStore(
            theaterID: "stage",
            currentUser: AuthUser(id: 1, username: "owner"),
            apiClient: client,
            featureFlags: NarratronFeatureFlags(hostedGamePanelsEnabled: true)
        )

        store.status = RemoteStatus(
            theaterID: "stage",
            isAdventureMode: true,
            hasGameState: false,
            isOwner: true,
            isOrator: true
        )
        #expect(store.visibleWatchSubtabs == [.chat, .agent, .story])

        store.status = RemoteStatus(
            theaterID: "stage",
            isAdventureMode: true,
            hasGameState: true,
            isOwner: true,
            isOrator: true
        )
        store.selectedWatchSubtab = .game
        store.reconcileSelectedTabs()

        #expect(store.visibleWatchSubtabs == [.chat, .agent, .story, .game])
        #expect(store.selectedWatchSubtab == .game)
    }
}
