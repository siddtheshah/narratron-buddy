import NarratronKit
import Network
import SwiftUI
import UIKit

@main
struct NarratronApp: App {
    @State private var sessionStore: NarratronSessionStore
    @State private var storeKitCredits: StoreKitCreditStore
    @State private var pendingTheaterRoute: TheaterRoute?

    init() {
        let session = NarratronSessionStore()
        _sessionStore = State(initialValue: session)
        _storeKitCredits = State(initialValue: StoreKitCreditStore(sessionStore: session))
    }

    var body: some Scene {
        WindowGroup {
            RootContentView(
                sessionStore: sessionStore,
                storeKitCredits: storeKitCredits,
                pendingTheaterRoute: $pendingTheaterRoute
            )
            #if compiler(>=6.4)
            .background {
                if #available(iOS 27.0, *) {
                    ExternalStageAccessory().allowsHitTesting(false)
                }
            }
            #endif
            .preferredColorScheme(.dark)
            .tint(NarratronTheme.goldAccent)
            .onOpenURL { url in
                handleIncomingURL(url)
            }
        }
    }

    private func handleIncomingURL(_ url: URL) {
        if url.absoluteString == "narratron://checkout" {
            Task { await sessionStore.checkPendingCreditCheckout() }
            return
        }
        guard let link = DeepLinkDestination.parse(url) else { return }
        Task {
            #if DEBUG
            if let server = link.server, server != sessionStore.environment {
                guard await sessionStore.setServer(rawOrigin: server.baseURL.absoluteString) else { return }
            }
            #else
            if let server = link.server, !sessionStore.environment.matchesOrigin(of: server.baseURL) {
                return
            }
            #endif
            pendingTheaterRoute = TheaterRoute(
                theaterID: link.theaterID,
                theaterName: link.theaterID,
                joinKey: link.joinKey ?? ""
            )
        }
    }
}

public struct TheaterRoute: Hashable, Identifiable, Sendable {
    public let theaterID: String
    public let theaterName: String
    public let joinKey: String

    public var id: String { theaterID }

    public init(theaterID: String, theaterName: String, joinKey: String = "") {
        self.theaterID = theaterID
        self.theaterName = theaterName
        self.joinKey = joinKey
    }
}

struct RootContentView: View {
    @Environment(\.scenePhase) private var scenePhase
    @Bindable var sessionStore: NarratronSessionStore
    let storeKitCredits: StoreKitCreditStore
    @Binding var pendingTheaterRoute: TheaterRoute?

    var body: some View {
        Group {
            if sessionStore.isCheckingSession && !sessionStore.isAuthenticated {
                ZStack {
                    NarratronTheme.backgroundGradient
                    VStack(spacing: 14) {
                        ProgressView()
                            .tint(NarratronTheme.goldAccent)
                        Text("Connecting to Narratron…")
                            .font(.subheadline)
                            .foregroundStyle(NarratronTheme.textMuted)
                    }
                }
            } else if sessionStore.isAuthenticated {
                TheaterLobbyView(
                    sessionStore: sessionStore,
                    storeKitCredits: storeKitCredits,
                    pendingTheaterRoute: $pendingTheaterRoute
                )
            } else {
                AuthView(sessionStore: sessionStore)
            }
        }
        .task {
            await sessionStore.checkSession()
        }
        .task { await storeKitCredits.observeTransactions() }
        .task(id: "\(sessionStore.environment.baseURL):\(sessionStore.currentUser?.id ?? 0)") {
            await storeKitCredits.synchronize()
            await sessionStore.checkPendingCreditCheckout()
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                Task {
                    await storeKitCredits.synchronize()
                    await sessionStore.checkPendingCreditCheckout()
                }
            }
        }
    }
}

// iOS 26 and earlier discover the same scene delegate through Info.plist.
#if compiler(>=6.4)
@available(iOS 27.0, *)
private struct ExternalStageAccessory: UIViewControllerRepresentable {
    func makeUIViewController(context: Context) -> RegistrationController {
        RegistrationController()
    }

    func updateUIViewController(_ controller: RegistrationController, context: Context) {}

    static func dismantleUIViewController(_ controller: RegistrationController, coordinator: Void) {
        controller.unregisterExternalStage()
    }

    final class RegistrationController: UIViewController {
        private var registration: UISceneAccessoryRegistration?

        override func viewDidLoad() {
            super.viewDidLoad()
            let configuration = UISceneConfiguration(
                name: nil,
                sessionRole: .windowExternalDisplayNonInteractive
            )
            configuration.delegateClass = ExternalDisplaySceneDelegate.self
            registration = registerSceneAccessory(.externalNonInteractive(sceneConfiguration: configuration))
        }

        func unregisterExternalStage() {
            guard let registration else { return }
            unregisterSceneAccessory(registration)
            self.registration = nil
        }
    }
}
#endif

@MainActor
final class ExternalDisplaySceneDelegate: UIResponder, UIWindowSceneDelegate {
    func scene(
        _ scene: UIScene,
        willConnectTo session: UISceneSession,
        options connectionOptions: UIScene.ConnectionOptions
    ) {
        guard let windowScene = scene as? UIWindowScene else { return }
        ExternalDisplayManager.shared.attach(windowScene: windowScene)
    }

    func sceneDidDisconnect(_ scene: UIScene) {
        guard let windowScene = scene as? UIWindowScene else { return }
        ExternalDisplayManager.shared.detach(windowScene: windowScene)
    }
}
