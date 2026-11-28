import Foundation
import Testing
@testable import NarratronKit

final class StubHTTPTransport: HTTPTransport, @unchecked Sendable {
    var lastRequest: URLRequest?
    var handler: (@Sendable (URLRequest) throws -> (Data, URLResponse))?

    func data(for request: URLRequest) async throws -> (Data, URLResponse) {
        lastRequest = request
        guard let handler else {
            throw NarratronAPIError.invalidResponse
        }
        return try handler(request)
    }
}

@Suite("NarratronAPIClient")
struct NarratronAPIClientTests {
    @Test("Login sends native client header, persists token, and attaches Bearer auth")
    func loginPersistsBearerToken() async throws {
        let store = InMemoryTokenStore()
        let transport = StubHTTPTransport()
        let env = ServerEnvironment(baseURL: URL(string: "https://narratron.test")!)
        let client = NarratronAPIClient(environment: env, transport: transport, tokenStore: store)

        transport.handler = { req in
            let url = req.url!
            if url.path == "/api/auth/login" {
                #expect(req.value(forHTTPHeaderField: "X-Narratron-Client") == "native")
                let body = #"{"status":"ok","user":{"id":7,"username":"ada"},"auth_token":"tok_abc"}"#
                let resp = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
                return (Data(body.utf8), resp)
            }
            #expect(req.value(forHTTPHeaderField: "Authorization") == "Bearer tok_abc")
            let body = #"{"theater_id":"stage","agent_running":true,"pinned":false,"music_pinned":true,"viewer_collab_enabled":false,"music":{"music_id":"calm","tracks":["/t1.mp3"],"paused":false},"committed_scene_speech_generation":3,"is_owner":true,"is_orator":true}"#
            let resp = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (Data(body.utf8), resp)
        }

        let session = try await client.login(usernameOrEmail: "ada", password: "secret")
        #expect(session.user.username == "ada")
        #expect(store.loadToken(forServer: "https://narratron.test") == "tok_abc")

        let status = try await client.fetchRemoteStatus(theaterID: "stage")
        #expect(status.agentRunning == true)
        #expect(status.musicPinned == true)
        #expect(status.committedSceneSpeechGeneration == 3)
    }

    @Test("402 response maps to insufficientCredits error")
    func insufficientCreditsErrorMapping() async throws {
        let transport = StubHTTPTransport()
        let env = ServerEnvironment(baseURL: URL(string: "https://narratron.test")!)
        let client = NarratronAPIClient(environment: env, transport: transport, tokenStore: InMemoryTokenStore())

        transport.handler = { req in
            let body = #"{"detail":"Owner has 0 credits."}"#
            let resp = HTTPURLResponse(url: req.url!, statusCode: 402, httpVersion: nil, headerFields: nil)!
            return (Data(body.utf8), resp)
        }

        await #expect(throws: NarratronAPIError.insufficientCredits("Owner has 0 credits.")) {
            try await client.startAgent(theaterID: "stage")
        }
    }

    @Test("ServerEnvironment normalizes origins, builds WS URLs, and parses deep links")
    func environmentAndDeepLinks() {
        let env = ServerEnvironment.parse("192.168.1.40:8000")
        #expect(env?.baseURL.absoluteString == "https://192.168.1.40:8000")
        #expect(env?.webSocketURL(path: "/ws/stage/agent").absoluteString == "wss://192.168.1.40:8000/ws/stage/agent")

        let local = ServerEnvironment.parse("http://192.168.1.40:8000/remote?theater_id=abc")
        #expect(local?.baseURL.absoluteString == "http://192.168.1.40:8000")
        #expect(local?.webSocketURL(path: "/ws/canvas-state").absoluteString == "ws://192.168.1.40:8000/ws/canvas-state")

        let customScheme = DeepLinkDestination.parse(URL(string: "narratron://theater/my_stage?join_key=ABCD")!)
        #expect(customScheme?.theaterID == "my_stage")
        #expect(customScheme?.joinKey == "ABCD")

        let webLink = DeepLinkDestination.parse(URL(string: "https://narratron.app/remote?theater_id=tavern&key=XYZ")!)
        #expect(webLink?.theaterID == "tavern")
        #expect(webLink?.joinKey == "XYZ")
        #expect(webLink?.server == .production)
    }
}
