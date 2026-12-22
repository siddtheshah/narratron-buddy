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
