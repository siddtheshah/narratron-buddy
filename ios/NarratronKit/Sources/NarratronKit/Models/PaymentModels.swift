import Foundation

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
