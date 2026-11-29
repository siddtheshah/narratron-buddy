import Foundation
import Testing
@testable import NarratronKit

private struct FixedStorefrontProvider: StorefrontCountryCodeProviding {
    let countryCode: String?

    func currentCountryCode() async -> String? {
        countryCode
    }
}

@Suite("StorefrontCreditPolicy & Support Links")
struct StorefrontPolicyAndLinksTests {
    @Test("Identifies U.S. storefront strictly by ISO 3166-1 alpha-3 USA code")
    func identifiesUSStorefront() {
        #expect(StorefrontCreditPolicy.isUSStorefront(countryCode: "USA"))
        #expect(StorefrontCreditPolicy.isUSStorefront(countryCode: "usa"))
        #expect(StorefrontCreditPolicy.isUSStorefront(countryCode: " USA "))

        #expect(!StorefrontCreditPolicy.isUSStorefront(countryCode: nil))
        #expect(!StorefrontCreditPolicy.isUSStorefront(countryCode: ""))
        #expect(!StorefrontCreditPolicy.isUSStorefront(countryCode: "   "))
        #expect(!StorefrontCreditPolicy.isUSStorefront(countryCode: "US"))
        #expect(!StorefrontCreditPolicy.isUSStorefront(countryCode: "CAN"))
        #expect(!StorefrontCreditPolicy.isUSStorefront(countryCode: "GBR"))
        #expect(!StorefrontCreditPolicy.isUSStorefront(countryCode: "DEU"))
        #expect(!StorefrontCreditPolicy.isUSStorefront(countryCode: "JPN"))
    }

    @Test("Gates external web checkout strictly to U.S. storefront over HTTPS with payments enabled")
    func storefrontAvailabilityRules() {
        let usAllowed = StorefrontCreditPolicy.availability(
            storefrontCountryCode: "USA",
            environment: .production,
            canMakePayments: true
        )
        #expect(usAllowed == .externalWebCheckout)
        #expect(usAllowed.allowsPurchaseUI)
        #expect(usAllowed.allowsExternalWebCheckout)
        #expect(usAllowed.nonPurchaseStatusMessage == nil)

        for nonUSCode in ["CAN", "GBR", "DEU", "JPN", "AUS", nil, ""] as [String?] {
            let availability = StorefrontCreditPolicy.availability(
                storefrontCountryCode: nonUSCode,
                environment: .production,
                canMakePayments: true
            )
            #expect(availability == .unavailable)
            #expect(!availability.allowsPurchaseUI)
            #expect(!availability.allowsExternalWebCheckout)
            #expect(availability.nonPurchaseStatusMessage == StorefrontCreditPolicy.neutralBalanceStatusMessage)
        }

        let paymentsDisabled = StorefrontCreditPolicy.availability(
            storefrontCountryCode: "USA",
            environment: .production,
            canMakePayments: false
        )
        #expect(paymentsDisabled == .unavailable)
        #expect(!paymentsDisabled.allowsPurchaseUI)

        let httpServer = StorefrontCreditPolicy.availability(
            storefrontCountryCode: "USA",
            environment: .localDefault,
            canMakePayments: true
        )
        #expect(httpServer == .unavailable)
        #expect(!httpServer.allowsPurchaseUI)

        let simulatedLocal = StorefrontCreditPolicy.availability(
            storefrontCountryCode: nil,
            environment: .localDefault,
            canMakePayments: false,
            allowSimulatedLocalCheckout: true
        )
        #expect(simulatedLocal == .simulatedLocalCheckout)
        #expect(simulatedLocal.allowsPurchaseUI)
        #expect(!simulatedLocal.allowsExternalWebCheckout)
        #expect(simulatedLocal.nonPurchaseStatusMessage == nil)
    }

    @Test("Non-U.S. status message is neutral and avoids external payment steering")
    func neutralStatusMessageAvoidsExternalPaymentSteering() {
        let lower = StorefrontCreditPolicy.neutralBalanceStatusMessage.lowercased()
        #expect(!lower.isEmpty)
        for forbidden in ["http", "stripe", "website", "browser", "buy", "purchase", "checkout", "narratron.app"] {
            #expect(!lower.contains(forbidden))
        }
    }

    @Test("Resolves storefront availability asynchronously via StorefrontCountryCodeProviding")
    func resolvesAvailabilityViaProvider() async {
        let us = await StorefrontCreditPolicy.resolveAvailability(
            using: FixedStorefrontProvider(countryCode: "USA"),
            environment: .production,
            canMakePayments: true
        )
        #expect(us == .externalWebCheckout)

        let uk = await StorefrontCreditPolicy.resolveAvailability(
            using: FixedStorefrontProvider(countryCode: "GBR"),
            environment: .production,
            canMakePayments: true
        )
        #expect(uk == .unavailable)

        let unknown = await StorefrontCreditPolicy.resolveAvailability(
            using: FixedStorefrontProvider(countryCode: nil),
            environment: .production,
            canMakePayments: true
        )
        #expect(unknown == .unavailable)
    }

    @MainActor
    @Test("Session store blocks credit checkout requests outside the U.S. storefront")
    func sessionStoreBlocksCheckoutOutsideUSStorefront() async throws {
        let transport = StubHTTPTransport()
        let client = NarratronAPIClient(environment: .production, transport: transport, tokenStore: InMemoryTokenStore())
        await client.setToken("tok_storefront")
        let sessionStore = NarratronSessionStore(apiClient: client)
        sessionStore.currentUser = AuthUser(id: 7, username: "ada", credits: 10)

        for blockedCode in ["GBR", "CAN", nil] as [String?] {
            await #expect(throws: NarratronAPIError.httpError(
                statusCode: 403,
                message: "Purchases aren’t available on this device."
            )) {
                try await sessionStore.startCreditCheckout(
                    packageID: "pro",
                    storefrontProvider: FixedStorefrontProvider(countryCode: blockedCode),
                    canMakePayments: true
                )
            }
            #expect(transport.lastRequest == nil)
        }

        transport.handler = { request in
            let url = try #require(request.url)
            #expect(url.path == "/api/payments/buy-credits")
            let body = #"{"mode":"stripe_checkout","session_id":"cs_us","checkout_url":"https://checkout.stripe.com/c/pay/cs_us"}"#
            return (Data(body.utf8), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        }

        let checkoutURL = try await sessionStore.startCreditCheckout(
            packageID: "pro",
            storefrontProvider: FixedStorefrontProvider(countryCode: "USA"),
            canMakePayments: true
        )
        #expect(checkoutURL?.absoluteString == "https://checkout.stripe.com/c/pay/cs_us")
    }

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
