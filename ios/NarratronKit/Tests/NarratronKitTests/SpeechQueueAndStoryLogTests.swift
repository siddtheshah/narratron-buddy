import Foundation
import Testing
@testable import NarratronKit

@Suite("SpeechQueueCoordinator & StoryLog")
struct SpeechQueueAndStoryLogTests {
    @Test("Speech clips wait for matching committed generation and drop stale generations")
    func speechGenerationGating() {
        var coordinator = SpeechQueueCoordinator()
        _ = coordinator.update(
            music: RemoteMusicStatus(musicID: "tavern", tracks: ["/a.mp3", "/b.mp3"], paused: false),
            committedSpeechGeneration: 2,
            active: true,
            pickIndex: { _ in 0 }
        )

        // Stale generation 1 is dropped immediately.
        #expect(coordinator.enqueueSpeech(audioURL: "/stale.mp3", speechGeneration: 1) == nil)
        // Future generation 3 is queued until committed advances.
        #expect(coordinator.enqueueSpeech(audioURL: "/future.mp3", speechGeneration: 3) == nil)
        // Matching generation 2 starts immediately.
        let nowPlaying = coordinator.enqueueSpeech(audioURL: "/gen2.mp3", speechGeneration: 2)
        #expect(nowPlaying?.audioURL == "/gen2.mp3")

        // Advancing generation stops stale playback and pops generation 3.
        let directives = coordinator.update(
            music: RemoteMusicStatus(musicID: "tavern", tracks: ["/a.mp3", "/b.mp3"], paused: false),
            committedSpeechGeneration: 3,
            active: true,
            pickIndex: { _ in 0 }
        )
        #expect(directives.stopCurrentSpeech == true)
        #expect(directives.speechPathToPlay == "/future.mp3")
    }

    @Test("Music playlist cycles without immediate repeats")
    func musicShuffleCycle() {
        var coordinator = SpeechQueueCoordinator()
        let first = coordinator.update(
            music: RemoteMusicStatus(musicID: "forest", tracks: ["/1.mp3", "/2.mp3"], paused: false),
            committedSpeechGeneration: 0,
            active: true,
            pickIndex: { _ in 0 }
        )
        #expect(first.shouldPlayMusic == true)
        #expect(first.musicTrackPath == "/1.mp3")
        let second = coordinator.musicTrackDidFinish(pickIndex: { _ in 0 })
        #expect(second == "/2.mp3")
        let third = coordinator.musicTrackDidFinish(pickIndex: { _ in 0 })
        #expect(third == "/1.mp3")
    }

    @Test("Story log JSONL groups player actions with following story plans")
    func storyLogTurnGrouping() {
        let jsonl = """
        {"type":"user_action","timestamp":"2026-11-28T10:00:00Z","action":"Open the iron door"}
        {"type":"story_plan","timestamp":"2026-11-28T10:00:02Z","output":{"die_rolls":[{"notation":"1d20+3","total":18,"tier":"success"}],"narration":"The rusted hinges groan open.","dialogue":[{"speaker":"Warden","text":"Who goes there?"}]}}
        """
        let turns = StoryLogTurn.parseJSONL(jsonl)
        #expect(turns.count == 1)
        #expect(turns[0].action?.action == "Open the iron door")
        #expect(turns[0].plan?.output?.narration == "The rusted hinges groan open.")
        #expect(turns[0].plan?.output?.dieRolls.first?.formattedSummary == "🎲 1d20+3: 18 (success)")
    }

    @MainActor
    @Test("Role-gated tab visibility matches orator, idle owner, and pure viewer rules")
    func roleGatedTabVisibility() {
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

        // Owner + Orator sees all 4 tabs.
        store.status = RemoteStatus(theaterID: "stage", isOwner: true, isOrator: true)
        store.reconcileSelectedTabs()
        #expect(store.visibleTabs == [.assets, .remote, .watch, .party])

        // Owner who passed baton sees Watch + Party only.
        store.status = RemoteStatus(theaterID: "stage", isOwner: true, isOrator: false)
        store.batonState = BatonState(
            owner: BatonUser(id: 1, username: "owner"),
            activeOrator: BatonUser(id: 2, username: "guest")
        )
        store.reconcileSelectedTabs()
        #expect(store.visibleTabs == [.watch, .party])
        #expect(store.selectedTab == .party)

        // Pure viewer sees Watch + Party (for reporting) and reconciles non-visible tabs to Watch.
        store.selectedTab = .remote
        store.status = RemoteStatus(theaterID: "stage", isOwner: false, isOrator: false)
        store.batonState = BatonState(
            owner: BatonUser(id: 9, username: "host"),
            activeOrator: BatonUser(id: 9, username: "host")
        )
        store.reconcileSelectedTabs()
        #expect(store.visibleTabs == [.watch, .party])
        #expect(store.selectedTab == .watch)
    }
}
