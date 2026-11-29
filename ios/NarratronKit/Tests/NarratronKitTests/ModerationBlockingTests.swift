import Foundation
import Testing
@testable import NarratronKit

@Suite("User Blocking & Moderation")
struct ModerationBlockingTests {
    @Test("API client lists, blocks, and unblocks users with Bearer auth and validation")
    func apiClientBlockLifecycle() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_mod")

        // Empty block payload fails client-side validation before network call.
        await #expect(throws: NarratronAPIError.httpError(
            statusCode: 422,
            message: "Provide a username or user ID to block."
        )) {
            _ = try await client.blockUser(username: "   ", userID: nil)
        }
        #expect(transport.lastRequest == nil)

        // POST /api/users/me/blocks
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.httpMethod == "POST")
            #expect(url.path == "/api/users/me/blocks")
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer tok_mod")
            let payload = try JSONDecoder().decode([String: String].self, from: #require(request.httpBody))
            #expect(payload["username"] == "troll_bob")
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            let data = Data(#"{"status":"ok","blocked_user":{"user_id":42,"username":"troll_bob","blocked_at":"2026-11-29T18:00:00+00:00"}}"#.utf8)
            return (data, response)
        }
        let blocked = try await client.blockUser(username: "  troll_bob  ")
        #expect(blocked == BlockedUser(userID: 42, username: "troll_bob", blockedAt: "2026-11-29T18:00:00+00:00"))

        // GET /api/users/me/blocks
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.httpMethod == "GET")
            #expect(url.path == "/api/users/me/blocks")
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            let data = Data(#"{"blocked_users":[{"user_id":42,"username":"troll_bob","blocked_at":"2026-11-29T18:00:00+00:00"}]}"#.utf8)
            return (data, response)
        }
        let listed = try await client.fetchBlockedUsers()
        #expect(listed == [blocked])

        // DELETE /api/users/me/blocks/{username}
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.httpMethod == "DELETE")
            #expect(url.path == "/api/users/me/blocks/troll_bob")
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(#"{"status":"ok"}"#.utf8), response)
        }
        try await client.unblockUser(username: "troll_bob")
    }

    @MainActor
    @Test("TheaterRemoteStore immediately hides blocked user chat messages and restores them on unblock")
    func remoteStoreFiltersBlockedChatMessages() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_viewer")

        let store = TheaterRemoteStore(
            theaterID: "stage",
            joinKey: "KEY-1",
            currentUser: AuthUser(id: 5, username: "alice"),
            apiClient: client
        )

        let aliceMsg = ChatMessageItem(id: "1", author: "alice", text: "Hello", profileUsername: "alice")
        let bobMsg = ChatMessageItem(id: "2", author: "TrollBob", text: "Spam!", profileUsername: "TrollBob")
        let bobSuggestion = ChatMessageItem(id: "3", author: "TrollBob", text: "Bad idea", type: "suggestion", profileUsername: "TrollBob")
        let agentMsg = ChatMessageItem(id: "4", author: "Narratron", text: "The tavern glows.")
        store.chatMessages = [aliceMsg, bobMsg, bobSuggestion, agentMsg]

        // Only authenticated other human users are blockable from chat rows.
        #expect(aliceMsg.blockableUsername(currentUsername: "alice") == nil)
        #expect(agentMsg.blockableUsername(currentUsername: "alice") == nil)
        #expect(bobMsg.blockableUsername(currentUsername: "alice") == "TrollBob")
        #expect(bobSuggestion.blockableUsername(currentUsername: "alice") == "TrollBob")

        final class BlockedFlag: @unchecked Sendable {
            var value = false
        }
        let serverBlocked = BlockedFlag()
        transport.handler = { request in
            let url = try #require(request.url)
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            switch (request.httpMethod, url.path) {
            case ("POST", "/api/users/me/blocks"):
                serverBlocked.value = true
                return (Data(#"{"status":"ok","blocked_user":{"user_id":9,"username":"TrollBob","blocked_at":"2026-11-29T18:01:00+00:00"}}"#.utf8), response)
            case ("DELETE", "/api/users/me/blocks/TrollBob"):
                serverBlocked.value = false
                return (Data(#"{"status":"ok"}"#.utf8), response)
            case ("GET", "/api/chat"):
                if serverBlocked.value {
                    return (Data(#"[{"author":"alice","text":"Hello","profile_username":"alice"},{"author":"Narratron","text":"The tavern glows."}]"#.utf8), response)
                } else {
                    return (Data(#"[{"author":"alice","text":"Hello","profile_username":"alice"},{"author":"TrollBob","text":"Spam!","profile_username":"TrollBob"},{"author":"Narratron","text":"The tavern glows."}]"#.utf8), response)
                }
            case ("GET", "/api/theaters/stage/baton"):
                return (Data(#"{"owner":{"id":1,"username":"host"},"active_orator":{"id":1,"username":"host"},"contributors":[],"active_viewers":[]}"#.utf8), response)
            default:
                Issue.record("Unexpected request: \(request.httpMethod ?? "") \(url.path)")
                return (Data("{}".utf8), response)
            }
        }

        let didBlock = await store.blockUser(username: "TrollBob", userID: 9)
        #expect(didBlock)
        #expect(store.isUserBlocked(username: "trollbob"))
        #expect(store.isUserBlocked(userID: 9))
        #expect(store.visibleChatMessages.map(\.author) == ["alice", "Narratron"])
        #expect(store.toast?.kind == .info)

        let didUnblock = await store.unblockUser(username: "TrollBob")
        #expect(didUnblock)
        #expect(!store.isUserBlocked(username: "trollbob"))
        #expect(store.visibleChatMessages.map(\.author) == ["alice", "TrollBob", "Narratron"])
    }

    @MainActor
    @Test("NarratronSessionStore manages blocked users and clears them on logout")
    func sessionStoreBlockedUsersLifecycle() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        let suiteName = "ModerationBlockingTests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let session = NarratronSessionStore(apiClient: client, userDefaults: defaults)
        session.currentUser = AuthUser(id: 7, username: "reviewer")

        transport.handler = { request in
            let url = try #require(request.url)
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            switch (request.httpMethod, url.path) {
            case ("POST", "/api/users/me/blocks"):
                return (Data(#"{"status":"ok","blocked_user":{"user_id":12,"username":"abuser","blocked_at":"2026-11-29T18:02:00+00:00"}}"#.utf8), response)
            case ("GET", "/api/users/me/blocks"):
                return (Data(#"{"blocked_users":[{"user_id":12,"username":"abuser","blocked_at":"2026-11-29T18:02:00+00:00"}]}"#.utf8), response)
            case ("DELETE", "/api/users/me/blocks/abuser"):
                return (Data(#"{"status":"ok"}"#.utf8), response)
            case ("POST", "/api/auth/logout"):
                return (Data(#"{"status":"ok"}"#.utf8), response)
            default:
                return (Data("{}".utf8), response)
            }
        }

        _ = try await session.blockUser(username: "abuser")
        #expect(session.blockedUsers.map(\.username) == ["abuser"])

        await session.loadBlockedUsers()
        #expect(session.blockedUsers.count == 1)

        try await session.unblockUser(username: "abuser")
        #expect(session.blockedUsers.isEmpty)

        _ = try await session.blockUser(username: "abuser")
        await session.logout()
        #expect(session.blockedUsers.isEmpty)
    }
}
