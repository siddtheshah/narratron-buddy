import Foundation

struct AppStoreCreditCatalog: Decodable {
    struct Offer: Decodable {
        let productID: String
        let credits: Double

        enum CodingKeys: String, CodingKey {
            case productID = "product_id"
            case credits
        }
    }

    let appAccountToken: UUID?
    let products: [Offer]

    enum CodingKeys: String, CodingKey {
        case appAccountToken = "app_account_token"
        case products
    }
}

enum AppStorePurchaseEnvironment: String, Encodable {
    case production = "Production"
    case sandbox = "Sandbox"
}

struct AppStoreCreditDelivery: Decodable {
    enum Status: String, Decodable {
        case credited, refunded
    }

    let status: Status
    let balance: Double
}

public struct CreditPackage: Decodable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let credits: Double
    public let amountUSD: Decimal

    enum CodingKeys: String, CodingKey {
        case id, name, credits
        case amountUSD = "amount_usd"
    }
}

public enum CreditCheckout: Sendable {
    case hosted(sessionID: String, url: URL)
    case credited(AuthUser)
}

public enum CreditCheckoutStatus: Sendable {
    case pending
    case expired
    case credited(AuthUser)
}

/// Provides the current App Store storefront ISO 3166-1 alpha-3 country code (for example `"USA"`),
/// or `nil` when the storefront cannot be confirmed.
public protocol StorefrontCountryCodeProviding: Sendable {
    func currentCountryCode() async -> String?
}

/// Enforces App Store Guideline 3.1.1(a) storefront gating for external web credit checkout.
public enum StorefrontCreditPolicy {
    public static let usStorefrontCountryCode = "USA"

    public static let neutralBalanceStatusMessage =
        "AI narration and scene generation use credits from your Narratron account balance."

    public enum Availability: Equatable, Sendable {
        /// Confirmed U.S. App Store storefront over HTTPS with device payments enabled.
        case externalWebCheckout
        /// Local debug testing environment with simulated non-billing checkout.
        case simulatedLocalCheckout
        /// Non-U.S. storefront, unconfirmed/nil storefront, non-HTTPS server, or payments disabled.
        case unavailable

        public var allowsPurchaseUI: Bool {
            self != .unavailable
        }

        public var allowsExternalWebCheckout: Bool {
            self == .externalWebCheckout
        }

        /// Neutral account-balance messaging shown when purchase CTAs are hidden.
        public var nonPurchaseStatusMessage: String? {
            self == .unavailable ? StorefrontCreditPolicy.neutralBalanceStatusMessage : nil
        }
    }

    public static func isUSStorefront(countryCode: String?) -> Bool {
        guard let normalized = countryCode?.trimmingCharacters(in: .whitespacesAndNewlines).uppercased(),
              !normalized.isEmpty else {
            return false
        }
        return normalized == usStorefrontCountryCode
    }

    public static func availability(
        storefrontCountryCode: String?,
        environment: ServerEnvironment,
        canMakePayments: Bool,
        allowSimulatedLocalCheckout: Bool = false
    ) -> Availability {
        if allowSimulatedLocalCheckout {
            return .simulatedLocalCheckout
        }
        guard isUSStorefront(countryCode: storefrontCountryCode),
              environment.baseURL.scheme?.lowercased() == "https",
              canMakePayments else {
            return .unavailable
        }
        return .externalWebCheckout
    }

    public static func resolveAvailability(
        using provider: any StorefrontCountryCodeProviding,
        environment: ServerEnvironment,
        canMakePayments: Bool,
        allowSimulatedLocalCheckout: Bool = false
    ) async -> Availability {
        if allowSimulatedLocalCheckout {
            return .simulatedLocalCheckout
        }
        let countryCode = await provider.currentCountryCode()
        return availability(
            storefrontCountryCode: countryCode,
            environment: environment,
            canMakePayments: canMakePayments,
            allowSimulatedLocalCheckout: false
        )
    }
}
