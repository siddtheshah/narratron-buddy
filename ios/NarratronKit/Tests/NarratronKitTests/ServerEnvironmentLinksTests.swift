import Foundation
import Testing
@testable import NarratronKit

@Suite("Server Environment Links")
struct ServerEnvironmentLinksTests {
    @Test("ServerEnvironment builds Support, Privacy Policy, and Terms of Use URLs for any origin")
    func legalAndSupportURLConstruction() throws {
        #expect(ServerEnvironment.production.privacyPolicyURL.absoluteString == "https://narratron.app/privacy")
        #expect(ServerEnvironment.production.termsOfUseURL.absoluteString == "https://narratron.app/terms")
        #expect(ServerEnvironment.production.supportURL.absoluteString == "https://narratron.app/support")

        let custom = try #require(ServerEnvironment.parse("https://staging.narratron.app/remote?theater_id=abc"))
        #expect(custom.privacyPolicyURL.absoluteString == "https://staging.narratron.app/privacy")
        #expect(custom.termsOfUseURL.absoluteString == "https://staging.narratron.app/terms")
        #expect(custom.supportURL.absoluteString == "https://staging.narratron.app/support")

        #expect(ServerEnvironment.localDefault.supportURL.absoluteString == "http://127.0.0.1:8000/support")
    }
}
