import NarratronKit
import StoreKit
import SwiftUI

struct TheaterLobbyView: View {
    @Environment(\.scenePhase) private var scenePhase
    @Bindable var sessionStore: NarratronSessionStore
    @Binding var pendingTheaterRoute: TheaterRoute?

    @State private var navigationPath: [TheaterRoute] = []
    @State private var joinKeyInput = ""
    @State private var isJoining = false
    @State private var deployingAdventureID: String?
    @State private var isUSStorefront = false
    @State private var showCreditPackages = false

    var body: some View {
        NavigationStack(path: $navigationPath) {
            ZStack {
                NarratronTheme.backgroundGradient
                List {
                    creditsSection
                    joinByKeySection
                    myTheatersSection
                    if !sessionStore.friendTheaters.isEmpty {
                        friendTheatersSection
                    }
                    if !sessionStore.adventures.isEmpty {
                        adventuresSection
                    }
                }
                .scrollContentBackground(.hidden)
                .refreshable {
                    await refreshLobby()
                }
            }
            .navigationTitle("Narratron")
            .task(id: scenePhase) {
                if scenePhase == .active { await sessionStore.refreshCreditBalance() }
            }
            .sheet(isPresented: $showCreditPackages) {
                CreditPackagesSheet(sessionStore: sessionStore)
            }
            .onChange(of: canBuyCredits) { _, allowed in
                if !allowed { showCreditPackages = false }
            }
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    if let user = sessionStore.currentUser {
                        Text("@\(user.username)")
                            .font(.footnote.weight(.semibold))
                            .foregroundStyle(NarratronTheme.goldAccent)
                    }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Menu {
                        Text(sessionStore.environment.baseURL.absoluteString)
                        Button("Refresh", systemImage: "arrow.clockwise") {
                            Task { await refreshLobby() }
                        }
                        Button("Sign Out", systemImage: "rectangle.portrait.and.arrow.right", role: .destructive) {
                            Task { await sessionStore.logout() }
                        }
                    } label: {
                        Image(systemName: "person.circle")
                    }
                }
            }
            .navigationDestination(for: TheaterRoute.self) { route in
                TheaterWorkspaceView(
                    route: route,
                    sessionStore: sessionStore
                )
            }
            .onChange(of: pendingTheaterRoute) { _, route in
                if let route {
                    navigationPath = [route]
                    pendingTheaterRoute = nil
                }
            }
            .onAppear {
                if let route = pendingTheaterRoute {
                    navigationPath = [route]
                    pendingTheaterRoute = nil
                }
            }
        }
        .task {
            isUSStorefront = await Storefront.current?.countryCode == "USA"
            for await storefront in Storefront.updates {
                isUSStorefront = storefront.countryCode == "USA"
            }
        }
    }

    private var creditsSection: some View {
        Section("Credits") {
            LabeledContent("Balance", value: sessionStore.creditBalanceText)
            if canBuyCredits {
                Button("Buy Credits", systemImage: "plus.circle") {
                    showCreditPackages = true
                }
            }
        }
        .listRowBackground(NarratronTheme.surface.opacity(0.9))
    }

    private var canBuyCredits: Bool {
        sessionStore.useSimulatedCreditCheckout || sessionStore.canOpenCreditCheckout(isUSStorefront: isUSStorefront)
    }

    private func refreshLobby() async {
        async let balance: Void = sessionStore.refreshCreditBalance()
        await sessionStore.loadLobby()
        await balance
    }

    private var joinByKeySection: some View {
        Section("Join a Theater") {
            HStack(spacing: 8) {
                TextField("Join key or theater link", text: $joinKeyInput)
                    .textInputAutocapitalization(.characters)
                    .autocorrectionDisabled()
                Button {
                    Task { await joinByKey() }
                } label: {
                    if isJoining {
                        ProgressView()
                    } else {
                        Text("Join")
                            .fontWeight(.semibold)
                    }
                }
                .buttonStyle(.borderedProminent)
                .tint(NarratronTheme.goldAccent)
                .foregroundStyle(.black)
                .disabled(isJoining || joinKeyInput.trimmingCharacters(in: .whitespaces).isEmpty)
            }
            if let error = sessionStore.errorMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.dangerAccent)
            }
        }
        .listRowBackground(NarratronTheme.surface.opacity(0.9))
    }

    private var myTheatersSection: some View {
        Section("My Theaters") {
            if sessionStore.isLoadingLobby && sessionStore.myTheaters.isEmpty {
                ProgressView("Loading theaters…")
            } else if sessionStore.myTheaters.isEmpty {
                Text("No theaters deployed yet. Quick-deploy an adventure below or create one on the web.")
                    .font(.footnote)
                    .foregroundStyle(NarratronTheme.textMuted)
            } else {
                ForEach(sessionStore.myTheaters) { theater in
                    Button {
                        navigationPath.append(
                            TheaterRoute(
                                theaterID: theater.theaterID,
                                theaterName: theater.name,
                                joinKey: theater.joinKey
                            )
                        )
                    } label: {
                        HStack {
                            VStack(alignment: .leading, spacing: 4) {
                                Text(theater.name)
                                    .font(.headline)
                                    .foregroundStyle(NarratronTheme.textPrimary)
                                HStack(spacing: 8) {
                                    Text(theater.theaterID)
                                        .font(.caption.monospaced())
                                        .foregroundStyle(NarratronTheme.textMuted)
                                    if !theater.joinKey.isEmpty {
                                        Text("🔑 \(theater.joinKey)")
                                            .font(.caption.monospaced())
                                            .foregroundStyle(NarratronTheme.goldAccent)
                                    }
                                }
                            }
                            Spacer()
                            Image(systemName: "chevron.right")
                                .font(.caption)
                                .foregroundStyle(NarratronTheme.textMuted)
                        }
                    }
                }
            }
        }
        .listRowBackground(NarratronTheme.surface.opacity(0.9))
    }

    private var friendTheatersSection: some View {
        Section("Friends' Theaters") {
            ForEach(sessionStore.friendTheaters) { theater in
                Button {
                    Task {
                        if let resolved = await sessionStore.joinFriendTheater(theater) {
                            navigationPath.append(
                                TheaterRoute(
                                    theaterID: resolved.theaterID,
                                    theaterName: theater.name,
                                    joinKey: resolved.joinKey ?? ""
                                )
                            )
                        }
                    }
                } label: {
                    HStack {
                        VStack(alignment: .leading, spacing: 3) {
                            Text(theater.name)
                                .font(.headline)
                                .foregroundStyle(NarratronTheme.textPrimary)
                            if let owner = theater.ownerUsername {
                                Text("Hosted by @\(owner)")
                                    .font(.caption)
                                    .foregroundStyle(NarratronTheme.textMuted)
                            }
                        }
                        Spacer()
                        if theater.online == true {
                            Label("Online", systemImage: "circle.fill")
                                .font(.caption2.bold())
                                .foregroundStyle(NarratronTheme.collabAccent)
                        }
                    }
                }
            }
        }
        .listRowBackground(NarratronTheme.surface.opacity(0.9))
    }

    private var adventuresSection: some View {
        Section("Quick Deploy Adventure") {
            ForEach(sessionStore.adventures.prefix(10)) { adventure in
                HStack {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(adventure.name)
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(NarratronTheme.textPrimary)
                        if let desc = adventure.description, !desc.isEmpty {
                            Text(desc)
                                .font(.caption)
                                .foregroundStyle(NarratronTheme.textMuted)
                                .lineLimit(2)
                        }
                    }
                    Spacer()
                    Button {
                        Task {
                            deployingAdventureID = adventure.id
                            if let deployed = await sessionStore.quickDeploy(adventure: adventure) {
                                navigationPath.append(
                                    TheaterRoute(
                                        theaterID: deployed.theaterID,
                                        theaterName: deployed.name,
                                        joinKey: deployed.joinKey
                                    )
                                )
                            }
                            deployingAdventureID = nil
                        }
                    } label: {
                        if deployingAdventureID == adventure.id {
                            ProgressView()
                        } else {
                            Text("Deploy")
                                .font(.caption.bold())
                        }
                    }
                    .buttonStyle(.bordered)
                    .tint(NarratronTheme.sceneAccent)
                    .disabled(deployingAdventureID != nil)
                }
            }
        }
        .listRowBackground(NarratronTheme.surface.opacity(0.9))
    }

    private func joinByKey() async {
        isJoining = true
        defer { isJoining = false }
        if let resolved = await sessionStore.resolveJoinKey(joinKeyInput) {
            joinKeyInput = ""
            navigationPath.append(
                TheaterRoute(
                    theaterID: resolved.theaterID,
                    theaterName: resolved.theaterID,
                    joinKey: resolved.joinKey
                )
            )
        }
    }
}

private struct CreditPackagesSheet: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    let sessionStore: NarratronSessionStore

    @State private var packages: [CreditPackage] = []
    @State private var isLoading = true
    @State private var buyingPackageID: String?
    @State private var errorMessage: String?

    var body: some View {
        NavigationStack {
            List {
                Section {
                    LabeledContent("Balance", value: sessionStore.creditBalanceText)
                    if let message = sessionStore.creditCheckoutMessage {
                        Text(message).foregroundStyle(NarratronTheme.textMuted)
                    }
                    if sessionStore.hasPendingCreditCheckout {
                        Button("Check Payment Status") {
                            Task { await sessionStore.checkPendingCreditCheckout() }
                        }
                        .disabled(sessionStore.isCheckingCreditCheckout || buyingPackageID != nil)
                    }
                }
                if isLoading {
                    ProgressView("Loading credit packs…")
                }
                if let errorMessage {
                    Section {
                        Text(errorMessage).foregroundStyle(NarratronTheme.dangerAccent)
                        if packages.isEmpty {
                            Button("Try Again") { Task { await loadPackages() } }
                        }
                    }
                }
                if !packages.isEmpty {
                    Section {
                        ForEach(packages) { package in
                            Button {
                                Task { await buy(package) }
                            } label: {
                                HStack {
                                    VStack(alignment: .leading, spacing: 4) {
                                        Text(package.name).font(.headline)
                                        Text("\(package.credits, format: .number) credits")
                                            .font(.subheadline)
                                            .foregroundStyle(NarratronTheme.textMuted)
                                    }
                                    Spacer()
                                    if buyingPackageID == package.id {
                                        ProgressView()
                                    } else {
                                        Text(package.amountUSD, format: .currency(code: "USD"))
                                            .fontWeight(.semibold)
                                    }
                                }
                            }
                            .disabled(buyingPackageID != nil || sessionStore.isCheckingCreditCheckout)
                        }
                    } footer: {
                        if sessionStore.useSimulatedCreditCheckout {
                            Text("Local testing simulates purchases without charging you.")
                        } else {
                            Text("Stripe opens in your browser. Pay by card or with Apple Pay when available.")
                        }
                    }
                }
            }
            .navigationTitle("Buy Credits")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                        .disabled(buyingPackageID != nil)
                }
            }
        }
        .interactiveDismissDisabled(buyingPackageID != nil)
        .task { await loadPackages() }
    }

    private func loadPackages() async {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            packages = try await sessionStore.apiClient.listCreditPackages()
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func buy(_ package: CreditPackage) async {
        guard buyingPackageID == nil else { return }
        buyingPackageID = package.id
        errorMessage = nil
        defer { buyingPackageID = nil }
        if !sessionStore.useSimulatedCreditCheckout {
            let isUSStorefront = await Storefront.current?.countryCode == "USA"
            guard sessionStore.canOpenCreditCheckout(isUSStorefront: isUSStorefront) else {
                errorMessage = "Purchases aren’t available on this device."
                return
            }
        }
        do {
            if let url = try await sessionStore.startCreditCheckout(packageID: package.id) {
                openURL(url) { accepted in
                    if !accepted { errorMessage = "Couldn’t open checkout. Please try again." }
                }
            }
        } catch is CancellationError {
            return
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}

private extension NarratronSessionStore {
    func canOpenCreditCheckout(isUSStorefront: Bool) -> Bool {
        isUSStorefront && environment.baseURL.scheme == "https" && AppStore.canMakePayments
    }

    var useSimulatedCreditCheckout: Bool {
        #if DEBUG
        testingUseLocal
        #else
        false
        #endif
    }
}
