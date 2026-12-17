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
    @Test("App Store catalog and redemption use the authenticated Apple payment endpoints")
    func appStoreCreditDelivery() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        let token = UUID()
        await client.setToken("narratron-session")
        transport.handler = { request in
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer narratron-session")
            let url = try #require(request.url)
            let body: String
            if request.httpMethod == "GET" {
                #expect(url.path == "/api/payments/app-store/catalog")
                body = """
                    {"app_account_token":"\(token)","products":[{"product_id":"credits.starter","credits":100}]}
                    """
            } else {
                #expect(url.path == "/api/payments/app-store/redeem")
                let data = try #require(request.httpBody)
                let fields = try JSONDecoder().decode([String: String].self, from: data)
                #expect(fields == ["environment": "Sandbox", "signed_transaction": "apple-jws"])
                body = #"{"status":"credited","balance":103.5}"#
            }
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(body.utf8), response)
        }

        let catalog = try await client.fetchAppStoreCreditCatalog()
        #expect(catalog.appAccountToken == token)
        #expect(catalog.products.first?.productID == "credits.starter")
        #expect(catalog.products.first?.credits == 100)
        let delivery = try await client.redeemAppStoreCredits(signedTransaction: "apple-jws", environment: .sandbox)
        #expect(delivery.status == .credited)
        #expect(delivery.balance == 103.5)
    }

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

    @MainActor
    @Test("Account deletion keeps the session on failure and clears it on success")
    func deletesAccount() async throws {
        let suite = "narratron-account-deletion-test-\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let tokens = InMemoryTokenStore()
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: tokens)
        let session = NarratronSessionStore(apiClient: client, userDefaults: defaults)
        session.currentUser = AuthUser(id: 7, username: "reviewer")
        await client.setToken("tok_review")

        transport.handler = { request in
            let url = try #require(request.url)
            let response = try #require(HTTPURLResponse(url: url, statusCode: 503, httpVersion: nil, headerFields: nil))
            return (Data(), response)
        }
        await #expect(throws: NarratronAPIError.httpError(statusCode: 503, message: "Request failed (503).")) {
            try await session.deleteAccount()
        }
        #expect(session.isAuthenticated)
        #expect(await client.currentToken() == "tok_review")

        transport.handler = { request in
            let url = try #require(request.url)
            #expect(url.path == "/api/users/me")
            #expect(request.httpMethod == "DELETE")
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer tok_review")
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(#"{"status":"ok"}"#.utf8), response)
        }
        try await session.deleteAccount()
        #expect(!session.isAuthenticated)
        #expect(await client.currentToken() == nil)
        #expect(tokens.loadToken(forServer: ServerEnvironment.production.baseURL.absoluteString) == nil)
    }

    @MainActor
    @Test("Checkout resumes for the purchasing account and refreshes its confirmed balance")
    func resumesCreditCheckout() async throws {
        let suite = "narratron-checkout-test-\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_credits")
        let user = AuthUser(id: 7, username: "ada", credits: 10, profileColor: "gold")
        let sessionStore = NarratronSessionStore(apiClient: client, userDefaults: defaults)
        sessionStore.currentUser = user

        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer tok_credits")
            let body: String
            if url.path == "/api/payments/packages" {
                body = #"[{"id":"pro","name":"Pro Pack","credits":400.0,"amount_usd":18.0}]"#
            } else {
                #expect(request.httpMethod == "POST")
                #expect(url.path == "/api/payments/buy-credits")
                let payload = try JSONDecoder().decode([String: String].self, from: #require(request.httpBody))
                #expect(payload == ["package_id": "pro", "checkout_source": "ios"])
                body = #"{"mode":"stripe_checkout","session_id":"cs_test_pro","checkout_url":"https://checkout.stripe.com/c/pay/cs_test_pro"}"#
            }
            return (Data(body.utf8), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        }

        let package = try #require(try await client.listCreditPackages().first)
        #expect(package.credits == 400)
        #expect(package.amountUSD == 18)
        let checkoutURL = try await sessionStore.startCreditCheckout(packageID: package.id)
        #expect(checkoutURL?.host == "checkout.stripe.com")
        #expect(sessionStore.currentUser?.credits == 10)

        let restored = NarratronSessionStore(apiClient: client, userDefaults: defaults)
        restored.currentUser = AuthUser(id: 9, username: "bea", credits: 50)
        #expect(!restored.hasPendingCreditCheckout)
        restored.currentUser = user
        #expect(restored.hasPendingCreditCheckout)

        transport.handler = { request in
            let url = try #require(request.url)
            #expect(url.path == "/api/payments/verify-session")
            #expect(url.query == "session_id=cs_test_pro")
            let body = #"{"status":"ok","verified":true,"credits_added":0,"user":{"id":7,"username":"ada","credits":410}}"#
            return (Data(body.utf8), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        }
        await restored.checkPendingCreditCheckout()
        #expect(!restored.hasPendingCreditCheckout)
        #expect(restored.currentUser?.credits == 410)
        #expect(restored.currentUser?.profileColor == "gold")
    }

    @MainActor
    @Test("Balance refresh shows a zero balance and preserves it during a failed refresh")
    func refreshesCreditBalance() async {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_credits")
        let sessionStore = NarratronSessionStore(apiClient: client)
        sessionStore.currentUser = AuthUser(id: 7, username: "ada", credits: 1.25, profileColor: "gold")

        transport.handler = { request in
            let url = try #require(request.url)
            #expect(url.path == "/api/auth/me")
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer tok_credits")
            let body = #"{"authenticated":true,"user":{"id":7,"username":"ada","credits":0}}"#
            return (Data(body.utf8), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        }
        await sessionStore.refreshCreditBalance()
        #expect(sessionStore.currentUser?.credits == 0)
        #expect(sessionStore.currentUser?.profileColor == "gold")

        transport.handler = { _ in throw URLError(.notConnectedToInternet) }
        await sessionStore.refreshCreditBalance()
        #expect(sessionStore.currentUser?.credits == 0)
    }

    @MainActor
    @Test("Only Debug sessions restore a saved development server")
    func restoresDevelopmentServerOnlyInDebug() async throws {
        let suite = "narratron-server-test-\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        defaults.set(ServerEnvironment.localDefault.baseURL.absoluteString, forKey: "narratron.ios.server_origin")

        let session = NarratronSessionStore(userDefaults: defaults)
        #if DEBUG
        let expectedEnvironment = ServerEnvironment.localDefault
        #else
        let expectedEnvironment = ServerEnvironment.production
        let developmentLink = ServerEnvironment.localDefault.apiURL(
            path: "/remote", queryItems: [URLQueryItem(name: "theater_id", value: "local_stage")]
        )
        #expect(await session.resolveJoinKey(developmentLink.absoluteString) == nil)
        #expect(session.errorMessage == "This theater link is for a different Narratron server.")
        #endif
        #expect(session.environment == expectedEnvironment)
        #expect(await session.apiClient.environment == expectedEnvironment)
    }

    @Test("ServerEnvironment normalizes origins, builds WS URLs, and parses deep links")
    func environmentAndDeepLinks() {
        let prodHost = ServerEnvironment.parse("narratron.app")
        #expect(prodHost?.baseURL.absoluteString == "https://narratron.app")
        #expect(prodHost?.webSocketURL(path: "/ws/stage/agent").absoluteString == "wss://narratron.app/ws/stage/agent")

        let localhost = ServerEnvironment.parse("localhost:8000")
        #expect(localhost?.baseURL.absoluteString == "http://localhost:8000")
        #expect(localhost?.webSocketURL(path: "/ws/stage/agent").absoluteString == "ws://localhost:8000/ws/stage/agent")

        let lanHost = ServerEnvironment.parse("192.168.1.40:8000")
        #expect(lanHost?.baseURL.absoluteString == "http://192.168.1.40:8000")
        #expect(lanHost?.webSocketURL(path: "/ws/stage/agent").absoluteString == "ws://192.168.1.40:8000/ws/stage/agent")

        let explicitHTTPS = ServerEnvironment.parse("https://192.168.1.40:8000")
        #expect(explicitHTTPS?.baseURL.absoluteString == "https://192.168.1.40:8000")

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
        #expect(DeepLinkDestination.parse(URL(string: "file:///remote?theater_id=tavern")!) == nil)
        #expect(ServerEnvironment.parse("https://name:password@narratron.test") == nil)
    }

    @Test("Friend admission accepts the server's theater-ID-only response")
    func joinsFriendTheater() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.httpMethod == "POST")
            #expect(url.path == "/api/friend-theaters/tavern/join")
            let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (Data(#"{"theater_id":"tavern"}"#.utf8), response)
        }

        let result = try await client.joinFriendTheater(theaterID: "tavern")
        #expect(result.theaterID == "tavern")
    }

    @Test("Quick Deploy submits an adventure preset form and decodes the nested theater")
    func quickDeploySendsAdventureForm() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(url.path == "/api/theaters/create-and-deploy")
            #expect(request.value(forHTTPHeaderField: "Content-Type") == "application/x-www-form-urlencoded")
            let body = String(decoding: try #require(request.httpBody), as: UTF8.self)
            #expect(body.contains("name=Inn%20%2B%20Tavern%20%26%20Co"))
            #expect(body.contains("preset_adventure_id=tavern"))
            #expect(body.contains("creation_mode=adventure"))
            #expect(body.contains("enable_adventure_mode=true"))
            let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (Data(#"{"status":"ok","theater_id":"new-stage","theater":{"theater_id":"new-stage","name":"Inn + Tavern & Co","join_key":"KEY-123456"}}"#.utf8), response)
        }

        let deployment = try await client.createAndDeployAdventure(adventureID: "tavern", name: "Inn + Tavern & Co")
        #expect(deployment.theater?.name == "Inn + Tavern & Co")
        #expect(deployment.theater?.joinKey == "KEY-123456")
    }

    @Test("Blank deployment sends only the name and blank mode, and returns the join key")
    func deploysBlankTheaterWithServerDefaults() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_blank")
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.httpMethod == "POST")
            #expect(url.path == "/api/theaters/create-and-deploy")
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer tok_blank")
            #expect(request.value(forHTTPHeaderField: "Content-Type") == "application/x-www-form-urlencoded")
            let body = String(decoding: try #require(request.httpBody), as: UTF8.self)
            #expect(body == "name=Blank%20Theater&creation_mode=blank")
            let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (Data(#"{"theater_id":"blank-stage","theater":{"theater_id":"blank-stage","name":"Blank Theater","join_key":"BLANK-123"}}"#.utf8), response)
        }

        let deployment = try await client.createAndDeployBlankTheater(name: "Blank Theater")
        #expect(deployment.theaterID == "blank-stage")
        #expect(deployment.theater?.joinKey == "BLANK-123")
    }

    @Test("Suggestion votes include the target author and theater access key")
    func upvoteSendsTargetAuthor() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(url.path == "/api/suggestions/upvote")
            #expect(url.query == "theater_id=stage&join_key=KEY-123456")
            let body = try JSONDecoder().decode([String: String].self, from: #require(request.httpBody))
            #expect(body == ["target_author": "ada", "voter": "grace"])
            let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (Data(), response)
        }

        try await client.upvoteSuggestion(theaterID: "stage", suggestionAuthor: "ada", voter: "grace", joinKey: "KEY-123456")
    }

    @Test("Remote media carries Bearer auth only on the configured origin")
    func scopesMediaCredentials() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_abc")
        transport.handler = { request in
            let response = HTTPURLResponse(url: try #require(request.url), statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (Data(), response)
        }

        _ = try await client.fetchData(from: #require(URL(string: "https://narratron.app:443/image.webp")))
        #expect(transport.lastRequest?.value(forHTTPHeaderField: "Authorization") == "Bearer tok_abc")
        for url in ["https://media.test/image.webp", "https://narratron.app:8000/image.webp", "http://narratron.app/image.webp"] {
            _ = try await client.fetchData(from: #require(URL(string: url)))
            #expect(transport.lastRequest?.value(forHTTPHeaderField: "Authorization") == nil)
        }
    }

    @Test("Stage video and baton deadlines decode server payloads")
    func decodesStageVideoAndBatonDeadline() throws {
        let decoder = JSONDecoder()
        let stage = try decoder.decode(StageLatestState.self, from: Data(#"{"animation":{"type":"video","video_url":"/stage/video.mp4","loop":true}}"#.utf8))
        #expect(stage.animationURL == "/stage/video.mp4")
        #expect(stage.animationLoop)

        let baton = try decoder.decode(BatonRequest.self, from: Data(#"{"target_user_id":7,"expires_at":"2026-11-28T18:05:30.123456+00:00"}"#.utf8))
        let expiration = try #require(baton.expirationDate)
        #expect(abs(expiration.timeIntervalSince1970 - 1_795_889_130.123) < 0.01)
    }

    @Test("Natural-language theater config update posts prompt and decodes diff and credits")
    func updatesTheaterConfigNaturalLanguage() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_owner")
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.httpMethod == "POST")
            #expect(url.path == "/api/theaters/my_stage/config/natural-language")
            #expect(request.timeoutInterval == 45)
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer tok_owner")
            let body = try JSONDecoder().decode([String: String].self, from: #require(request.httpBody))
            #expect(body == ["prompt": "Switch visuals to gothic ink"])
            let payload = """
            {
              "status": "saved",
              "theater_id": "my_stage",
              "changed": true,
              "summary": "Updated visuals.style to gothic ink.",
              "changes": [
                {"path": "visuals.style", "old_value": "charming", "new_value": "gothic ink"}
              ],
              "config_yaml": "visuals:\\n  style: gothic ink\\n",
              "credits_charged": 0.1,
              "credits": 4.9
            }
            """
            let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (Data(payload.utf8), response)
        }

        let result = try await client.updateTheaterConfigNaturalLanguage(
            theaterID: "my_stage",
            prompt: "Switch visuals to gothic ink"
        )
        #expect(result.status == "saved")
        #expect(result.changed)
        #expect(result.summary == "Updated visuals.style to gothic ink.")
        #expect(result.changes.count == 1)
        #expect(result.changes[0].path == "visuals.style")
        #expect(result.changes[0].oldValue?.displayString == "charming")
        #expect(result.changes[0].newValue?.displayString == "gothic ink")
        #expect(result.creditsCharged == 0.1)
        #expect(result.credits == 4.9)
    }

    @MainActor
    @Test("Natural-language theater config edit stops the agent before editing and starts it after")
    func updateTheaterConfigStopsAndRestartsAgent() async throws {
        let suite = "narratron-config-restart-test-\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }

        let consentStore = AIDataSharingConsentStore(userDefaults: defaults)
        consentStore.setActiveAccount(userID: 1, environment: .production)
        consentStore.grantConsent()

        final class SequenceTransport: HTTPTransport, @unchecked Sendable {
            var paths: [String] = []
            var handler: (@Sendable (URLRequest) throws -> (Data, URLResponse))?

            func data(for request: URLRequest) async throws -> (Data, URLResponse) {
                if let path = request.url?.path {
                    paths.append(path)
                }
                return try handler!(request)
            }
        }

        let transport = SequenceTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_owner")

        let store = TheaterRemoteStore(
            theaterID: "my_stage",
            joinKey: "",
            currentUser: AuthUser(id: 1, username: "owner"),
            apiClient: client,
            aiConsentStore: consentStore
        )
        store.status = RemoteStatus(theaterID: "my_stage", agentRunning: true, isOwner: true, isOrator: true)

        transport.handler = { request in
            let url = try #require(request.url)
            let body: String
            switch url.path {
            case "/api/theaters/my_stage/agent/stop":
                body = #"{"status":"stopped","agent_running":false}"#
            case "/api/theaters/my_stage/config/natural-language":
                body = """
                {
                  "status": "saved",
                  "theater_id": "my_stage",
                  "changed": true,
                  "summary": "Updated visuals.style to gothic ink.",
                  "changes": [
                    {"path": "visuals.style", "old_value": "charming", "new_value": "gothic ink"}
                  ],
                  "config_yaml": "visuals:\\n  style: gothic ink\\n",
                  "credits_charged": 0.1,
                  "credits": 4.9
                }
                """
            case "/api/theaters/my_stage/agent/start":
                body = #"{"status":"running","agent_running":true}"#
            case "/api/theaters/my_stage/remote":
                body = #"{"theater_id":"my_stage","agent_running":true,"is_owner":true,"is_orator":true}"#
            case "/api/theaters/my_stage/baton":
                body = #"{"owner":{"id":1,"username":"owner"},"active_orator":{"id":1,"username":"owner"}}"#
            default:
                body = #"{"status":"ok"}"#
            }
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(body.utf8), response)
        }

        let response = try await store.updateTheaterConfig(prompt: "Switch visuals to gothic ink")
        #expect(response?.changed == true)
        let lifecyclePaths = transport.paths.filter {
            $0.hasSuffix("/agent/stop") || $0.hasSuffix("/config/natural-language") || $0.hasSuffix("/agent/start")
        }
        #expect(lifecyclePaths == [
            "/api/theaters/my_stage/agent/stop",
            "/api/theaters/my_stage/config/natural-language",
            "/api/theaters/my_stage/agent/start",
        ])
        #expect(store.toast?.kind == .info)
        #expect(store.toast?.message == "Theater config saved and agent restarted.")
        #expect(store.status?.agentRunning == true)

        // If NL edit fails while agent was running, the store attempts to start the agent back up.
        transport.paths.removeAll()
        transport.handler = { request in
            let url = try #require(request.url)
            if url.path == "/api/theaters/my_stage/config/natural-language" {
                let response = try #require(HTTPURLResponse(url: url, statusCode: 502, httpVersion: nil, headerFields: nil))
                return (Data(#"{"detail":"Could not apply update."}"#.utf8), response)
            }
            let body = url.path == "/api/theaters/my_stage/remote"
                ? #"{"theater_id":"my_stage","agent_running":true,"is_owner":true,"is_orator":true}"#
                : #"{"status":"ok"}"#
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(body.utf8), response)
        }

        await #expect(throws: NarratronAPIError.self) {
            _ = try await store.updateTheaterConfig(prompt: "Invalid edit")
        }
        let recoveryPaths = transport.paths.filter {
            $0.hasSuffix("/agent/stop") || $0.hasSuffix("/config/natural-language") || $0.hasSuffix("/agent/start")
        }
        #expect(recoveryPaths == [
            "/api/theaters/my_stage/agent/stop",
            "/api/theaters/my_stage/config/natural-language",
            "/api/theaters/my_stage/agent/start",
        ])

        // If /agent/start fails after config is saved, the saved response is still returned with an error toast.
        transport.paths.removeAll()
        transport.handler = { request in
            let url = try #require(request.url)
            if url.path == "/api/theaters/my_stage/agent/start" {
                let response = try #require(HTTPURLResponse(url: url, statusCode: 402, httpVersion: nil, headerFields: nil))
                return (Data(#"{"detail":"Insufficient credits."}"#.utf8), response)
            }
            let body: String
            switch url.path {
            case "/api/theaters/my_stage/config/natural-language":
                body = """
                {
                  "status": "saved",
                  "theater_id": "my_stage",
                  "changed": true,
                  "summary": "Updated style.",
                  "changes": [],
                  "config_yaml": "visuals:\\n  style: ink\\n",
                  "credits_charged": 0.1,
                  "credits": 0.0
                }
                """
            case "/api/theaters/my_stage/remote":
                body = #"{"theater_id":"my_stage","agent_running":false,"is_owner":true,"is_orator":true}"#
            default:
                body = #"{"status":"ok"}"#
            }
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(body.utf8), response)
        }

        let partial = try await store.updateTheaterConfig(prompt: "Use ink")
        #expect(partial?.changed == true)
        #expect(store.toast?.kind == .error)
        #expect(store.toast?.message.contains("Theater config saved, but could not start agent") == true)
    }

    @MainActor
    @Test("Content and feedback reports submit with join key and Party tab stays visible to viewers")
    func submitsTheaterReportsAndExposesPartyTab() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_viewer")

        let store = TheaterRemoteStore(
            theaterID: "stage",
            joinKey: "KEY-999",
            currentUser: AuthUser(id: 5, username: "viewer"),
            apiClient: client
        )
        store.status = RemoteStatus(theaterID: "stage", isContributor: false, isOwner: false, isOrator: false)
        store.reconcileSelectedTabs()
        #expect(store.visibleTabs == [.watch, .party])
        #expect(store.selectedTab == .watch)

        // Blank reports fail validation before sending a network request.
        await #expect(throws: NarratronAPIError.httpError(
            statusCode: 422,
            message: "Describe the problem before sending your report."
        )) {
            try await store.submitReport(type: .harassment, details: "   \n  ")
        }
        #expect(transport.lastRequest == nil)

        // Content report posts to /api/theaters/{id}/reports with join_key.
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.httpMethod == "POST")
            #expect(url.path == "/api/theaters/stage/reports")
            #expect(url.query == "join_key=KEY-999")
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer tok_viewer")
            let body = try JSONDecoder().decode([String: String].self, from: #require(request.httpBody))
            #expect(body == ["reason": "harassment", "details": "Abusive messages"])
            let response = try #require(HTTPURLResponse(url: url, statusCode: 201, httpVersion: nil, headerFields: nil))
            return (Data(#"{"status":"ok","report_id":14}"#.utf8), response)
        }
        try await store.submitReport(type: .harassment, details: "  Abusive messages  ")
        #expect(store.toast?.kind == .info)

        // Feedback report posts to /api/reports with theater_id and join_key.
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(request.httpMethod == "POST")
            #expect(url.path == "/api/reports")
            #expect(url.query == "join_key=KEY-999")
            let body = try JSONDecoder().decode([String: String].self, from: #require(request.httpBody))
            #expect(body == ["category": "bug", "details": "Audio drop", "theater_id": "stage"])
            let response = try #require(HTTPURLResponse(url: url, statusCode: 201, httpVersion: nil, headerFields: nil))
            return (Data(#"{"status":"ok","report_id":15}"#.utf8), response)
        }
        try await store.submitReport(type: .bug, details: "Audio drop")

        // Server errors propagate to the caller.
        transport.handler = { request in
            let url = try #require(request.url)
            let response = try #require(HTTPURLResponse(url: url, statusCode: 503, httpVersion: nil, headerFields: nil))
            return (Data(#"{"detail":"Could not save your report. Please try again."}"#.utf8), response)
        }
        await #expect(throws: NarratronAPIError.httpError(
            statusCode: 503,
            message: "Could not save your report. Please try again."
        )) {
            try await store.submitReport(type: .harmfulContent, details: "Retry test")
        }
    }

    @Test("Adventure voting submits an authenticated direction and reads the stored vote")
    func voteOnAdventure() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("vote-token")
        transport.handler = { request in
            let url = try #require(request.url)
            #expect(url.path == "/api/adventures/the-trader/vote")
            #expect(request.httpMethod == "POST")
            #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer vote-token")
            let body = try JSONDecoder().decode([String: String].self, from: #require(request.httpBody))
            #expect(body == ["direction": "down"])
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(#"{"score":-2,"upvotes":1,"total_votes":4,"my_vote":-1}"#.utf8), response)
        }
        let result = try await client.voteOnAdventure(adventureID: "the-trader", direction: .down)
        #expect(result.score == -2)
        #expect(result.upvotes == 1)
        #expect(result.totalVotes == 4)
        #expect(result.approvalPercentage == 25)
        #expect(result.isFresh == false)
        #expect(result.totalVotesLabel == "4 votes")
        #expect(result.myVote == -1)
    }

    @Test("Adventure catalog decodes age ratings, ios_recommended, and recommendation tags")
    func listAdventuresDecodesAgeRatingAndTags() async throws {
        let transport = StubHTTPTransport()
        let env = ServerEnvironment(baseURL: URL(string: "https://narratron.test")!)
        let client = NarratronAPIClient(environment: env, transport: transport, tokenStore: InMemoryTokenStore())

        transport.handler = { req in
            let url = try #require(req.url)
            #expect(url.path == "/api/adventures")
            let body = """
            [
                {"id": "the-trader", "title": "The Trader", "description": "Silk Road", "age_rating": 13, "ios_recommended": false, "tags": ["History", "ios_recommended"], "score": 5, "upvotes": 6, "total_votes": 7, "my_vote": 1},
                {"id": "pantheon-of-hearts", "title": "Pantheon of Hearts", "description": "Dating Sim", "age_rating": 18, "ios_recommended": true, "score": 1, "upvotes": 1, "total_votes": 1, "my_vote": 0},
                {"id": "lesovik-station", "title": "Lesovik Station", "description": "Arctic Mystery", "age_rating": 13}
            ]
            """
            let resp = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            return (Data(body.utf8), resp)
        }

        let adventures = try await client.listAdventures()
        #expect(adventures.count == 3)
        #expect(adventures[0].votes.score == 5)
        #expect(adventures[0].votes.upvotes == 6)
        #expect(adventures[0].votes.totalVotes == 7)
        #expect(adventures[0].votes.approvalPercentage == 86)
        #expect(adventures[0].votes.isFresh)
        #expect(adventures[0].votes.totalVotesLabel == "7 votes")
        #expect(adventures[0].votes.myVote == 1)
        #expect(adventures[1].votes.totalVotesLabel == "1 vote")
        #expect(adventures[1].votes.approvalPercentage == 100)
        #expect(adventures[2].votes.score == 0)
        #expect(adventures[2].votes.upvotes == 0)
        #expect(adventures[2].votes.totalVotes == 0)
        #expect(adventures[2].votes.approvalPercentage == nil)
        #expect(adventures[2].votes.totalVotesLabel == "No votes yet")
        #expect(adventures[2].votes.myVote == 0)
        #expect(adventures[0].ageRating == 13)
        #expect(adventures[0].ageRatingBadgeText == "13+")
        #expect(adventures[0].iosRecommended == false)
        #expect(adventures[0].tags == ["History", "ios_recommended"])
        #expect(adventures[0].isRecommendedForIOS)
        #expect(adventures[1].ageRating == 18)
        #expect(adventures[1].ageRatingBadgeText == "18+")
        #expect(adventures[1].iosRecommended == true)
        #expect(adventures[1].tags.isEmpty)
        #expect(adventures[1].isRecommendedForIOS)
        #expect(adventures[2].iosRecommended == false)
        #expect(adventures[2].tags.isEmpty)
        #expect(!adventures[2].isRecommendedForIOS)
        #expect(adventures.iosRecommendedOnly.map(\.id) == ["the-trader", "pantheon-of-hearts"])

        for invalidBody in [
            #"[{"id":"missing","title":"Missing Rating"}]"#,
            #"[{"id":"zero","title":"Zero Rating","age_rating":0}]"#,
            #"[{"id":"bad-ios","title":"Bad iOS Flag","age_rating":13,"ios_recommended":"yes"}]"#,
        ] {
            transport.handler = { req in
                let url = try #require(req.url)
                let resp = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
                return (Data(invalidBody.utf8), resp)
            }
            await #expect(throws: Error.self) {
                _ = try await client.listAdventures()
            }
        }
    }
}
