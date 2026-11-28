import NarratronKit
import SwiftUI

struct TheaterLobbyView: View {
    @Bindable var sessionStore: NarratronSessionStore
    @Binding var pendingTheaterRoute: TheaterRoute?

    @State private var navigationPath: [TheaterRoute] = []
    @State private var joinKeyInput = ""
    @State private var isJoining = false
    @State private var deployingAdventureID: String?

    var body: some View {
        NavigationStack(path: $navigationPath) {
            ZStack {
                NarratronTheme.backgroundGradient
                List {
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
                    await sessionStore.loadLobby()
                }
            }
            .navigationTitle("Narratron")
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
                            Task { await sessionStore.loadLobby() }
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
                        if theater.agentRunning == true {
                            Label("Live", systemImage: "circle.fill")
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
