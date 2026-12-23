import NarratronKit
import StoreKit
import SwiftUI

struct TheaterLobbyView: View {
    private enum Destination: Hashable {
        case adventures
        case theater(TheaterRoute)
    }

    private enum Deployment: Equatable {
        case blank
        case adventure(String)
    }

    private struct DeploymentRequest: Identifiable {
        let id = UUID()
        let adventure: AdventureSummary?
    }

    private enum AIConsentPresentation: Hashable, Identifiable {
        case prompt
        case settings

        var id: Self { self }
    }

    @Environment(\.scenePhase) private var scenePhase
    @Bindable var sessionStore: NarratronSessionStore
    let storeKitCredits: StoreKitCreditStore
    @Binding var pendingTheaterRoute: TheaterRoute?

    @State private var navigationPath: [Destination] = []
    @State private var joinKeyInput = ""
    @State private var isJoining = false
    @State private var deploymentRequest: DeploymentRequest?
    @State private var deployment: Deployment?
    @State private var deploymentError = ""
    @State private var showDeploymentError = false
    @State private var showCustomTheaterInfo = false
    @State private var showCreditPackages = false
    @State private var aiConsentPresentation: AIConsentPresentation?
    @State private var promptedAIConsentScope: AIDataSharingConsentStore.Scope?
    @State private var showDeleteAccountConfirmation = false
    @State private var isDeletingAccount = false
    @State private var deleteAccountError: String?
    @State private var showBlockedUsersSheet = false

    var body: some View {
        let isLobbyActive = scenePhase == .active && navigationPath.isEmpty
        NavigationStack(path: $navigationPath) {
            ZStack {
                NarratronTheme.backgroundGradient
                List {
                    creditsSection
                    deployTheaterSection
                    joinByKeySection
                    myTheatersSection
                    if !sessionStore.friendTheaters.isEmpty {
                        friendTheatersSection
                    }
                    accountAndLegalSection
                }
                .scrollContentBackground(.hidden)
                .refreshable {
                    await refreshLobby()
                }
            }
            .navigationTitle(sessionStore.currentUser?.effectiveDisplayName ?? "")
            .navigationBarTitleDisplayMode(.large)
            .task(id: isLobbyActive) {
                if isLobbyActive { await sessionStore.refreshCreditBalance() }
            }
            .sheet(isPresented: $showCreditPackages) {
                CreditPackagesSheet(sessionStore: sessionStore, storeKitCredits: storeKitCredits)
            }
            .sheet(item: $aiConsentPresentation, onDismiss: openPendingTheaterRoute) { presentation in
                AIDataConsentSheet(
                    consentStore: sessionStore.aiConsentStore,
                    mode: presentation == .prompt ? .prompt(context: AIDataSharingDisclosure.summary) : .manage
                )
            }
            .sheet(isPresented: $showBlockedUsersSheet) {
                BlockedUsersSheet(
                    blockedUsers: sessionStore.blockedUsers,
                    isLoading: sessionStore.isLoadingBlockedUsers,
                    onRefresh: { await sessionStore.loadBlockedUsers() },
                    onBlockUsername: { username in
                        _ = try await sessionStore.blockUser(username: username)
                    },
                    onUnblockUsername: { username in
                        try await sessionStore.unblockUser(username: username)
                    }
                )
            }
            .onChange(of: storeKitCredits.allowsPurchases) { _, allowed in
                if !allowed { showCreditPackages = false }
            }
            .alert("Delete your Narratron account?", isPresented: $showDeleteAccountConfirmation) {
                Button("Delete Account", role: .destructive) {
                    Task { await deleteAccount() }
                }
                Button("Cancel", role: .cancel) {}
            } message: {
                Text("Your account, deployed theaters, and credit balance will be permanently deleted.")
            }
            .alert("Couldn’t delete your account", isPresented: Binding(
                get: { deleteAccountError != nil },
                set: { if !$0 { deleteAccountError = nil } }
            )) {
                Button("OK", role: .cancel) {}
            } message: {
                Text(deleteAccountError ?? "")
            }
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Menu {
                        #if DEBUG
                        Text(sessionStore.environment.baseURL.absoluteString)
                        #endif
                        Button("Refresh", systemImage: "arrow.clockwise") {
                            Task { await refreshLobby() }
                        }
                        Link(destination: ServerEnvironment.production.privacyPolicyURL) {
                            Label("Privacy Policy", systemImage: "hand.raised")
                        }
                        Link(destination: ServerEnvironment.production.termsOfUseURL) {
                            Label("Terms of Use", systemImage: "doc.text")
                        }
                        Link(destination: ServerEnvironment.production.supportURL) {
                            Label("Support", systemImage: "questionmark.circle")
                        }
                        Button {
                            aiConsentPresentation = .settings
                        } label: {
                            Label("AI Data Sharing (\(sessionStore.aiConsentStore.statusLabel))", systemImage: "hand.raised.square")
                        }
                        Button("Sign Out", systemImage: "rectangle.portrait.and.arrow.right", role: .destructive) {
                            Task { await sessionStore.logout() }
                        }
                        Button("Delete Account", systemImage: "trash", role: .destructive) {
                            showDeleteAccountConfirmation = true
                        }
                    } label: {
                        Label("Account Options", systemImage: "ellipsis")
                            .labelStyle(.iconOnly)
                    }
                    .disabled(isDeletingAccount)
                }
            }
            .navigationDestination(for: Destination.self) { destination in
                switch destination {
                case .adventures:
                    AdventureCatalogView(
                        sessionStore: sessionStore,
                        deployingAdventureID: deployingAdventureID,
                        isDeploying: deployment != nil,
                        onDeploy: { adventure in
                            deploymentRequest = DeploymentRequest(adventure: adventure)
                        }
                    )
                case .theater(let route):
                    TheaterWorkspaceView(route: route, sessionStore: sessionStore)
                }
            }
            .onChange(of: pendingTheaterRoute) { _, _ in
                updateLobbyPresentation()
            }
            .onChange(of: sessionStore.aiConsentStore.activeScope, initial: true) { _, _ in
                updateLobbyPresentation()
            }
        }
        .sheet(item: $deploymentRequest) { request in
            TheaterTitleSheet(suggestedTitle: request.adventure?.name ?? "") { name in
                guard deploymentRequest?.id == request.id else { return }
                deploymentRequest = nil
                Task { await deployTheater(name: name, adventure: request.adventure) }
            }
        }
        .alert("Couldn’t Deploy Theater", isPresented: $showDeploymentError) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(deploymentError)
        }
    }

    private var creditsSection: some View {
        Section {
            HStack(spacing: 4) {
                LabeledContent("Balance", value: sessionStore.creditBalanceText)
                if storeKitCredits.allowsPurchases {
                    Button {
                        showCreditPackages = true
                    } label: {
                        Label("Buy Credits", systemImage: "plus")
                            .labelStyle(.iconOnly)
                            .fontWeight(.semibold)
                            .frame(minWidth: 44, minHeight: 44)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.borderless)
                }
            }
            if let message = storeKitCredits.message {
                Text(message).foregroundStyle(NarratronTheme.textMuted)
            }
            if storeKitCredits.needsDeliveryRetry {
                Button("Check App Store Purchase") {
                    Task { await storeKitCredits.recoverPurchases() }
                }
                .disabled(storeKitCredits.isRecovering)
            }
        } header: {
            Text("Credits")
        }
        .listRowBackground(NarratronTheme.surface.opacity(0.9))
    }

    private func refreshLobby() async {
        async let balance: Void = sessionStore.refreshCreditBalance()
        await sessionStore.loadLobby()
        await storeKitCredits.synchronize()
        await balance
    }

    private func deleteAccount() async {
        isDeletingAccount = true
        defer { isDeletingAccount = false }
        do {
            try await sessionStore.deleteAccount()
        } catch {
            deleteAccountError = error.localizedDescription
        }
    }

    private var deployTheaterSection: some View {
        Section("Deploy a Theater") {
            NavigationLink(value: Destination.adventures) {
                Label("Browse Adventures", systemImage: "book.closed")
            }
            HStack(spacing: 12) {
                Button {
                    deploymentRequest = DeploymentRequest(adventure: nil)
                } label: {
                    HStack {
                        Label("Deploy Blank Theater", systemImage: "plus.rectangle")
                        Spacer()
                        if deployment == .blank {
                            ProgressView()
                        }
                    }
                    .contentShape(Rectangle())
                }
                .disabled(deployment != nil)

                Button {
                    showCustomTheaterInfo = true
                } label: {
                    Label("Customize Your Theater", systemImage: "info.circle")
                        .labelStyle(.iconOnly)
                        .frame(minWidth: 44, minHeight: 44)
                        .contentShape(Rectangle())
                }
                .alert("Customize Your Theater", isPresented: $showCustomTheaterInfo) {
                    Button("Done", role: .cancel) {}
                } message: {
                    Text("Theaters can be customized even further at narratron.app on a laptop or desktop browser. You can upload your own photos, music, and lore there.")
                }
            }
            .buttonStyle(.borderless)
        }
        .listRowBackground(NarratronTheme.surface.opacity(0.9))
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
                Text("No theaters deployed yet.")
                    .font(.footnote)
                    .foregroundStyle(NarratronTheme.textMuted)
            } else {
                ForEach(sessionStore.myTheaters) { theater in
                    Button {
                        openTheater(theater)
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
                                .theater(TheaterRoute(
                                    theaterID: resolved.theaterID,
                                    theaterName: theater.name,
                                    joinKey: resolved.joinKey ?? ""
                                ))
                            )
                        }
                    }
                } label: {
                    HStack {
                        VStack(alignment: .leading, spacing: 3) {
                            Text(theater.name)
                                .font(.headline)
                                .foregroundStyle(NarratronTheme.textPrimary)
                            if let owner = theater.effectiveOwnerDisplayName {
                                let hostLabel = (theater.ownerDisplayName?.isEmpty == false && theater.ownerDisplayName != theater.ownerUsername)
                                    ? "Hosted by \(owner)"
                                    : "Hosted by @\(owner)"
                                Text(hostLabel)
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

    private var accountAndLegalSection: some View {
        Section("Legal & Account") {
            Link(destination: ServerEnvironment.production.privacyPolicyURL) {
                HStack {
                    Label("Privacy Policy", systemImage: "hand.raised")
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Spacer()
                    Image(systemName: "arrow.up.right")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }
            Link(destination: ServerEnvironment.production.termsOfUseURL) {
                HStack {
                    Label("Terms of Use", systemImage: "doc.text")
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Spacer()
                    Image(systemName: "arrow.up.right")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }
            Link(destination: ServerEnvironment.production.supportURL) {
                HStack {
                    Label("Support", systemImage: "questionmark.circle")
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Spacer()
                    Image(systemName: "arrow.up.right")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }
            Button {
                aiConsentPresentation = .settings
            } label: {
                HStack {
                    Label("AI Data Sharing", systemImage: "hand.raised.square")
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Spacer()
                    Text(sessionStore.aiConsentStore.statusLabel)
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(
                            sessionStore.aiConsentStore.hasConsent
                                ? NarratronTheme.collabAccent
                                : NarratronTheme.textMuted
                        )
                    Image(systemName: "chevron.right")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }
            Button {
                showBlockedUsersSheet = true
            } label: {
                HStack {
                    Label("Blocked Users", systemImage: "person.slash")
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Spacer()
                    Image(systemName: "chevron.right")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }
            Button(role: .destructive) {
                showDeleteAccountConfirmation = true
            } label: {
                HStack {
                    Label("Delete Account", systemImage: "trash")
                    Spacer()
                    if isDeletingAccount {
                        ProgressView()
                    }
                }
            }
            .disabled(isDeletingAccount)
        }
        .listRowBackground(NarratronTheme.surface.opacity(0.9))
    }

    private var deployingAdventureID: String? {
        guard case .adventure(let id) = deployment else { return nil }
        return id
    }

    private func deployTheater(name: String, adventure: AdventureSummary?) async {
        guard deployment == nil else { return }
        let origin = navigationPath
        deployment = adventure.map { .adventure($0.id) } ?? .blank
        defer { deployment = nil }
        do {
            let theater = try await sessionStore.deployTheater(name: name, adventure: adventure)
            if navigationPath == origin { openTheater(theater) }
        } catch is CancellationError {
            return
        } catch {
            guard navigationPath == origin else { return }
            deploymentError = error.localizedDescription
            showDeploymentError = true
        }
    }

    private func openTheater(_ theater: TheaterSummary) {
        navigationPath.append(.theater(TheaterRoute(
            theaterID: theater.theaterID,
            theaterName: theater.name,
            joinKey: theater.joinKey
        )))
    }

    private func updateLobbyPresentation() {
        let consentStore = sessionStore.aiConsentStore
        if navigationPath.isEmpty, aiConsentPresentation == nil, consentStore.shouldPromptInLobby,
           let scope = consentStore.activeScope, promptedAIConsentScope != scope {
            promptedAIConsentScope = scope
            aiConsentPresentation = .prompt
        }
        openPendingTheaterRoute()
    }

    private func openPendingTheaterRoute() {
        guard aiConsentPresentation == nil, let route = pendingTheaterRoute else { return }
        deploymentRequest = nil
        navigationPath = [.theater(route)]
        pendingTheaterRoute = nil
    }

    private func joinByKey() async {
        isJoining = true
        defer { isJoining = false }
        if let resolved = await sessionStore.resolveJoinKey(joinKeyInput) {
            joinKeyInput = ""
            navigationPath.append(
                .theater(TheaterRoute(
                    theaterID: resolved.theaterID,
                    theaterName: resolved.theaterID,
                    joinKey: resolved.joinKey
                ))
            )
        }
    }
}

private struct TheaterTitleSheet: View {
    @Environment(\.dismiss) private var dismiss
    @FocusState private var titleIsFocused: Bool
    @State private var title: String
    let onDeploy: (String) -> Void

    init(suggestedTitle: String, onDeploy: @escaping (String) -> Void) {
        _title = State(initialValue: suggestedTitle)
        self.onDeploy = onDeploy
    }

    private var trimmedTitle: String {
        title.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var body: some View {
        NavigationStack {
            Form {
                TextField("Theater Title", text: $title)
                    .textInputAutocapitalization(.words)
                    .focused($titleIsFocused)
                    .submitLabel(.go)
                    .onSubmit(deploy)
            }
            .navigationTitle("Title Your Theater")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Deploy", action: deploy)
                        .disabled(trimmedTitle.isEmpty)
                }
            }
        }
        .presentationDetents([.medium, .large])
        .defaultFocus($titleIsFocused, true)
    }

    private func deploy() {
        let name = trimmedTitle
        guard !name.isEmpty else { return }
        onDeploy(name)
    }
}

private struct AdventureCatalogView: View {
    let sessionStore: NarratronSessionStore
    let deployingAdventureID: String?
    let isDeploying: Bool
    let onDeploy: (AdventureSummary) -> Void

    @State private var adventures: [AdventureSummary] = []
    @State private var votingIDs: Set<String> = []
    @State private var voteFailed = false
    @State private var showsOtherAdventures = false
    @State private var isLoading = true
    @State private var loadError: String?

    var body: some View {
        let recommendedAdventures = adventures.filter(\.isRecommendedForIOS)
        let otherAdventures = adventures.filter { !$0.isRecommendedForIOS }

        ZStack {
            NarratronTheme.backgroundGradient
            ScrollView {
                LazyVStack(spacing: 16) {
                    if let loadError {
                        ContentUnavailableView {
                            Label("Couldn’t Load Adventures", systemImage: "book.closed")
                        } description: {
                            Text(loadError)
                        } actions: {
                            Button("Try Again") { Task { await loadAdventures() } }
                        }
                    } else if adventures.isEmpty {
                        if isLoading {
                            ProgressView("Loading adventures…")
                                .padding(.top, 24)
                        } else {
                            ContentUnavailableView("No Adventures Available", systemImage: "book.closed")
                        }
                    }
                    ForEach(recommendedAdventures) { adventure in
                        adventureCard(adventure)
                    }
                    if recommendedAdventures.isEmpty || showsOtherAdventures {
                        ForEach(otherAdventures) { adventure in
                            adventureCard(adventure)
                        }
                    } else if !otherAdventures.isEmpty {
                        Button {
                            showsOtherAdventures = true
                        } label: {
                            Text("Browse Other Adventures")
                                .frame(maxWidth: .infinity, minHeight: 44)
                        }
                        .buttonStyle(.bordered)
                        .tint(NarratronTheme.sceneAccent)
                    }
                }
                .frame(maxWidth: 640)
                .padding(16)
                .frame(maxWidth: .infinity)
            }
            .refreshable { if votingIDs.isEmpty { await loadAdventures() } }
        }
        .navigationTitle("Adventures")
        .navigationBarTitleDisplayMode(.inline)
        .task(id: sessionStore.currentUser?.id) { await loadAdventures() }
        .alert("Couldn’t confirm your vote", isPresented: $voteFailed) {
            Button("OK", role: .cancel) {}
        } message: {
            Text("Refresh the list or try again.")
        }
    }

    private func adventureCard(_ adventure: AdventureSummary) -> some View {
        let coverURL = sessionStore.environment.baseURL
            .appending(path: "api/adventures")
            .appending(component: adventure.id)
            .appending(path: "cover")
        return VStack(alignment: .leading, spacing: 10) {
            ZStack(alignment: .bottom) {
                NarratronTheme.background
                    .frame(height: 180)
                    .overlay {
                        AuthenticatedImageView(url: coverURL, apiClient: sessionStore.apiClient, contentMode: .fill)
                    }
                    .clipped()
                    .accessibilityHidden(true)

                LinearGradient(
                    colors: [.clear, Color.black.opacity(0.78)],
                    startPoint: .center,
                    endPoint: .bottom
                )
                .frame(height: 92)
                .allowsHitTesting(false)
                .accessibilityHidden(true)

                voteOverlay(for: adventure)
                    .padding(10)
            }
            .frame(height: 180)
            .clipShape(RoundedRectangle(cornerRadius: 8))

            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(adventure.name)
                    .font(.title3.weight(.semibold))
                    .foregroundStyle(NarratronTheme.textPrimary)
                    .accessibilityAddTraits(.isHeader)
                Spacer(minLength: 8)
                Text(adventure.ageRatingBadgeText)
                    .font(.caption.weight(.bold))
                    .foregroundStyle(
                        adventure.ageRating >= 18
                            ? NarratronTheme.dangerAccent
                            : NarratronTheme.textPrimary
                    )
                    .padding(.horizontal, 8)
                    .padding(.vertical, 3)
                    .background(
                        (adventure.ageRating >= 18
                            ? NarratronTheme.dangerAccent.opacity(0.18)
                            : NarratronTheme.surfaceElevated.opacity(0.95)),
                        in: Capsule()
                    )
                    .overlay(
                        Capsule()
                            .strokeBorder(
                                adventure.ageRating >= 18
                                    ? NarratronTheme.dangerAccent.opacity(0.55)
                                    : NarratronTheme.textMuted.opacity(0.35),
                                lineWidth: 1
                            )
                    )
                    .fixedSize()
                    .accessibilityLabel("Rated \(adventure.ageRating)+")
            }
            if let description = adventure.description, !description.isEmpty {
                Text(description)
                    .font(.subheadline)
                    .foregroundStyle(NarratronTheme.textMuted)
            }
            if sessionStore.currentUser == nil {
                Text("Sign in to vote")
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.textMuted)
            }
            Button {
                onDeploy(adventure)
            } label: {
                HStack(spacing: 8) {
                    if deployingAdventureID == adventure.id {
                        ProgressView()
                    }
                    Text(deployingAdventureID == adventure.id ? "Deploying…" : "Deploy Adventure")
                }
                .frame(maxWidth: .infinity)
            }
            .buttonStyle(.borderedProminent)
            .tint(NarratronTheme.sceneAccent)
            .foregroundStyle(.black)
            .disabled(isDeploying)
            .accessibilityLabel(deployingAdventureID == adventure.id ? "Deploying \(adventure.name)" : "Deploy \(adventure.name)")
        }
        .narratronCard()
    }

    private func voteOverlay(for adventure: AdventureSummary) -> some View {
        let percentage = adventure.votes.approvalPercentage
        let tintColor: Color = if percentage == nil {
            NarratronTheme.textPrimary.opacity(0.85)
        } else if adventure.votes.isFresh {
            NarratronTheme.collabAccent
        } else {
            NarratronTheme.dangerAccent
        }
        let statusIcon: String = if percentage == nil {
            "hand.thumbsup"
        } else if adventure.votes.isFresh {
            "hand.thumbsup.fill"
        } else {
            "hand.thumbsdown.fill"
        }

        return HStack(alignment: .bottom, spacing: 8) {
            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .firstTextBaseline, spacing: 5) {
                    Image(systemName: statusIcon)
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(tintColor)
                        .accessibilityHidden(true)
                    Text(percentage.map { "\($0)%" } ?? "—")
                        .font(.subheadline.weight(.bold).monospacedDigit())
                        .foregroundStyle(tintColor)
                    Text(adventure.votes.totalVotesLabel)
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(NarratronTheme.textPrimary.opacity(0.85))
                }
                GeometryReader { proxy in
                    ZStack(alignment: .leading) {
                        Capsule()
                            .fill(
                                percentage == nil
                                    ? Color.white.opacity(0.16)
                                    : NarratronTheme.dangerAccent.opacity(0.32)
                            )
                        if let pct = percentage {
                            Capsule()
                                .fill(tintColor)
                                .frame(width: proxy.size.width * CGFloat(pct) / 100.0)
                        }
                    }
                }
                .frame(height: 4)
                .accessibilityHidden(true)
            }
            .frame(minWidth: 108, maxWidth: 156, alignment: .leading)
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .background(Color.black.opacity(0.72), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(Color.white.opacity(0.16), lineWidth: 1)
            )
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(adventure.votes.ratingAccessibilityLabel)

            Spacer(minLength: 4)

            HStack(spacing: 4) {
                if votingIDs.contains(adventure.id) {
                    ProgressView()
                        .controlSize(.small)
                        .padding(.leading, 4)
                }
                voteButton(.up, for: adventure)
                voteButton(.down, for: adventure)
            }
            .padding(3)
            .background(Color.black.opacity(0.72), in: Capsule())
            .overlay(
                Capsule()
                    .strokeBorder(Color.white.opacity(0.16), lineWidth: 1)
            )
            .disabled(isLoading || sessionStore.currentUser == nil || votingIDs.contains(adventure.id))
        }
    }

    private func voteButton(_ direction: AdventureVote, for adventure: AdventureSummary) -> some View {
        let up = direction == .up
        let selected = adventure.votes.myVote == (up ? 1 : -1)
        let activeColor = up ? NarratronTheme.collabAccent : NarratronTheme.dangerAccent
        let iconName = (up ? "hand.thumbsup" : "hand.thumbsdown") + (selected ? ".fill" : "")
        return Button {
            Task { await vote(direction, on: adventure) }
        } label: {
            Image(systemName: iconName)
                .font(.caption.weight(.semibold))
                .foregroundStyle(selected ? activeColor : NarratronTheme.textPrimary)
                .frame(width: 34, height: 34)
                .background(
                    selected ? activeColor.opacity(0.28) : Color.white.opacity(0.08),
                    in: Circle()
                )
                .overlay(
                    Circle()
                        .strokeBorder(
                            selected ? activeColor.opacity(0.72) : Color.clear,
                            lineWidth: 1
                        )
                )
                .frame(minWidth: 40, minHeight: 40)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("\(up ? "Upvote" : "Downvote") \(adventure.name)")
        .accessibilityHint(selected ? "Double tap to remove your vote" : "Double tap to \(up ? "upvote" : "downvote")")
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private func vote(_ direction: AdventureVote, on adventure: AdventureSummary) async {
        guard let userID = sessionStore.currentUser?.id, !isLoading,
              votingIDs.insert(adventure.id).inserted else { return }
        defer { votingIDs.remove(adventure.id) }
        do {
            let result = try await sessionStore.apiClient.voteOnAdventure(adventureID: adventure.id, direction: direction)
            guard sessionStore.currentUser?.id == userID,
                  let index = adventures.firstIndex(where: { $0.id == adventure.id }) else { return }
            adventures[index].votes = result
        } catch {
            if !Task.isCancelled { voteFailed = true }
        }
    }

    private func loadAdventures() async {
        isLoading = true
        loadError = nil
        defer { isLoading = false }
        do {
            let catalog = try await sessionStore.apiClient.listAdventures()
            guard !Task.isCancelled else { return }
            adventures = catalog
        } catch {
            if !Task.isCancelled { loadError = error.localizedDescription }
        }
    }
}

private struct CreditPackagesSheet: View {
    @Environment(\.dismiss) private var dismiss
    let sessionStore: NarratronSessionStore
    let storeKitCredits: StoreKitCreditStore

    @State private var packages: [StoreKitCreditPack] = []
    @State private var isLoading = true
    @State private var buyingPackageID: String?
    @State private var errorMessage: String?
    @State private var showSandboxRefund = false

    var body: some View {
        NavigationStack {
            List {
                Section {
                    LabeledContent("Balance", value: sessionStore.creditBalanceText)
                    if let message = storeKitCredits.message {
                        Text(message).foregroundStyle(NarratronTheme.textMuted)
                    }
                    if storeKitCredits.needsDeliveryRetry {
                        Button("Check App Store Purchase") {
                            Task { await storeKitCredits.recoverPurchases() }
                        }
                        .disabled(storeKitCredits.isRecovering || buyingPackageID != nil)
                    }
                    if let transactionID = storeKitCredits.sandboxRefundTransactionID {
                        Button("Request Sandbox Refund") {
                            errorMessage = nil
                            showSandboxRefund = true
                        }
                        .disabled(buyingPackageID != nil)
                        .refundRequestSheet(for: transactionID, isPresented: $showSandboxRefund) { result in
                            if case .failure(let error) = result {
                                errorMessage = error.localizedDescription
                            }
                        }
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
                ForEach(packages) { package in
                    Button {
                        Task { await buy(package) }
                    } label: {
                        HStack {
                            VStack(alignment: .leading, spacing: 4) {
                                Text(package.product.displayName).font(.headline)
                                Text("\(package.credits, format: .number) credits")
                                    .font(.subheadline)
                                    .foregroundStyle(NarratronTheme.textMuted)
                            }
                            Spacer()
                            if buyingPackageID == package.id {
                                ProgressView()
                            } else {
                                Text(package.product.displayPrice).fontWeight(.semibold)
                            }
                        }
                    }
                    .disabled(buyingPackageID != nil || storeKitCredits.isRecovering)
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
            packages = try await storeKitCredits.loadProducts()
            if packages.isEmpty {
                errorMessage = "The App Store has no credit packs available right now."
            }
        } catch is CancellationError {
            return
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func buy(_ package: StoreKitCreditPack) async {
        guard buyingPackageID == nil else { return }
        buyingPackageID = package.id
        errorMessage = nil
        defer { buyingPackageID = nil }
        do {
            try await storeKitCredits.buy(package)
        } catch is CancellationError {
            return
        } catch {
            if !storeKitCredits.needsDeliveryRetry {
                errorMessage = error.localizedDescription
            }
        }
    }
}
