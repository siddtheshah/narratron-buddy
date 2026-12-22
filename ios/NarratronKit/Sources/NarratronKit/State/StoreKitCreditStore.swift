import Foundation
import Observation
import StoreKit

public struct StoreKitCreditPack: Identifiable {
    public let product: Product
    public let credits: Double

    public var id: String { product.id }
}

@MainActor
@Observable
public final class StoreKitCreditStore {
    public private(set) var message: String?
    public private(set) var needsDeliveryRetry = false
    public var isRecovering: Bool { recoveringAccount != nil && recoveringAccount == currentAccount }

    private let sessionStore: NarratronSessionStore
    private var catalog: AppStoreCreditCatalog?
    private var catalogAccount: Account?
    @ObservationIgnored private var syncingAccount: Account?
    private var recoveringAccount: Account?
    private var lastSandboxPurchase: Transaction?
    @ObservationIgnored private var delivering: Set<UInt64> = []

    public init(sessionStore: NarratronSessionStore) {
        self.sessionStore = sessionStore
    }

    public var allowsPurchases: Bool {
        AppStore.canMakePayments && activeCatalog?.products.isEmpty == false
    }

    public var sandboxRefundTransactionID: UInt64? {
        guard let purchase = lastSandboxPurchase, let token = activeCatalog?.appAccountToken,
              purchase.appAccountToken == token else { return nil }
        return purchase.id
    }

    public func synchronize() async {
        guard let account = currentAccount else {
            resetCatalog()
            return
        }
        guard syncingAccount != account else { return }
        if catalogAccount != account { resetCatalog() }
        syncingAccount = account
        defer {
            if syncingAccount == account { syncingAccount = nil }
        }

        do {
            let catalog = try await sessionStore.apiClient.fetchAppStoreCreditCatalog()
            guard !Task.isCancelled, currentAccount == account else { return }
            self.catalog = catalog
            catalogAccount = account
            await recoverPurchases()
        } catch {
            // A previous server or an unconfigured deployment can omit the catalog.
            // Keep a usable catalog for this same account through transient failures.
        }
    }

    public func loadProducts() async throws -> [StoreKitCreditPack] {
        guard let account = currentAccount, let offers = activeCatalog?.products else { return [] }
        let products = try await Product.products(for: offers.map(\.productID))
        guard account == currentAccount else { throw CancellationError() }
        let byID = Dictionary(uniqueKeysWithValues: products.map { ($0.id, $0) })
        return offers.compactMap { offer in
            guard let product = byID[offer.productID], product.type == .consumable else { return nil }
            return StoreKitCreditPack(product: product, credits: offer.credits)
        }
    }

    public func buy(_ pack: StoreKitCreditPack) async throws {
        guard allowsPurchases, let account = currentAccount, let catalog = activeCatalog,
              let token = catalog.appAccountToken,
              catalog.products.contains(where: { $0.productID == pack.id }) else {
            throw StoreKitCreditsError.unavailable
        }
        message = nil
        let result = try await pack.product.purchase(options: [.appAccountToken(token)])
        guard currentAccount == account, activeCatalog?.appAccountToken == token else { return }
        switch result {
        case .success(let verification):
            try await deliver(verification)
        case .pending:
            message = "The App Store is waiting for approval."
        case .userCancelled:
            break
        @unknown default:
            throw StoreKitCreditsError.unavailable
        }
    }

    public func observeTransactions() async {
        for await verification in Transaction.updates {
            try? await deliver(verification)
        }
    }

    public func recoverPurchases() async {
        guard let account = currentAccount, recoveringAccount != account,
              activeCatalog?.appAccountToken != nil else { return }
        recoveringAccount = account
        defer {
            if recoveringAccount == account { recoveringAccount = nil }
        }
        needsDeliveryRetry = false
        for await verification in Transaction.unfinished {
            guard !Task.isCancelled, currentAccount == account else { return }
            try? await deliver(verification)
        }
    }

    private func deliver(_ verification: VerificationResult<Transaction>) async throws {
        guard case .verified(let transaction) = verification else { throw StoreKitCreditsError.unverified }
        guard let account = currentAccount, let token = activeCatalog?.appAccountToken,
              transaction.appAccountToken == token, transaction.productType == .consumable else { return }
        guard delivering.insert(transaction.id).inserted else { return }
        defer { delivering.remove(transaction.id) }
        do {
            let environment: AppStorePurchaseEnvironment
            switch transaction.environment {
            case .production: environment = .production
            case .sandbox: environment = .sandbox
            default: throw StoreKitCreditsError.unverified
            }
            let delivery = try await sessionStore.apiClient.redeemAppStoreCredits(
                signedTransaction: verification.jwsRepresentation, environment: environment
            )
            await transaction.finish()
            guard currentAccount == account else { return }
            sessionStore.updateCreditBalance(delivery.balance)
            if environment == .sandbox {
                if delivery.status == .credited {
                    lastSandboxPurchase = transaction
                } else if lastSandboxPurchase?.id == transaction.id {
                    lastSandboxPurchase = nil
                }
            }
            message = delivery.status == .refunded
                ? "The App Store refunded this purchase."
                : "Credits are available in your account."
        } catch {
            if !Task.isCancelled, currentAccount == account {
                needsDeliveryRetry = true
                message = "Your purchase is awaiting delivery. Check purchase status to retry."
            }
            throw error
        }
    }

    private struct Account: Equatable {
        let userID: Int
        let environment: ServerEnvironment
    }

    private var currentAccount: Account? {
        sessionStore.currentUser.map { Account(userID: $0.id, environment: sessionStore.environment) }
    }

    private var activeCatalog: AppStoreCreditCatalog? {
        currentAccount == catalogAccount ? catalog : nil
    }

    private func resetCatalog() {
        catalog = nil
        catalogAccount = nil
        message = nil
        needsDeliveryRetry = false
        lastSandboxPurchase = nil
    }
}

private enum StoreKitCreditsError: LocalizedError {
    case unavailable
    case unverified

    var errorDescription: String? {
        switch self {
        case .unavailable: "App Store credit purchases are currently unavailable."
        case .unverified: "Narratron couldn’t verify this App Store purchase."
        }
    }
}
