import NarratronKit
import SwiftUI
import UIKit

struct WatchTabView: View {
    @Bindable var store: TheaterRemoteStore
    @Bindable var voiceController: LiveVoiceController
    @Bindable var watchAudio: WatchAudioPlayer
    let previewImage: UIImage?
    let isCasting: Bool
    @FocusState.Binding var isChatDraftFocused: Bool
    let onOpenCommand: () -> Void

    @State private var chatDraft = ""
    @State private var bearerToken: String?
    @State private var serverEnv: ServerEnvironment?
    @State private var pendingBlockUsername: String?

    var body: some View {
        VStack(spacing: 8) {
            previewFrame
            subtabPicker
            activeSubtabView
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .padding(.horizontal, 12)
        .padding(.bottom, 8)
        .task {
            bearerToken = await store.apiClient.currentToken()
            serverEnv = await store.apiClient.environment
            await store.refreshChat()
        }
        .alert(
            "Block @\(pendingBlockUsername ?? "")?",
            isPresented: Binding(
                get: { pendingBlockUsername != nil },
                set: { if !$0 { pendingBlockUsername = nil } }
            )
        ) {
            Button("Block User", role: .destructive) {
                if let username = pendingBlockUsername {
                    pendingBlockUsername = nil
                    Task { _ = await store.blockUser(username: username) }
                }
            }
            Button("Cancel", role: .cancel) {
                pendingBlockUsername = nil
            }
        } message: {
            Text("Their chat messages and suggestions will be immediately hidden from your view. You can unblock them anytime from Blocked Users.")
        }
    }

    private var previewFrame: some View {
        ZStack(alignment: .topTrailing) {
            ZStack {
                Color.black
                if let previewImage {
                    Image(uiImage: previewImage)
                        .resizable()
                        .scaledToFit()
                } else {
                    Text(store.isConnected ? "No scene on the canvas yet." : "Waiting for the canvas…")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }

                if let flash = watchAudio.lastMuteFlashText {
                    Text(flash)
                        .font(.subheadline.bold())
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                        .background(.ultraThinMaterial, in: Capsule())
                        .transition(.opacity)
                }
            }
            .frame(maxWidth: .infinity)
            .aspectRatio(16 / 9, contentMode: .fit)
            .clipShape(RoundedRectangle(cornerRadius: 12))
            .overlay(
                RoundedRectangle(cornerRadius: 12)
                    .stroke(NarratronTheme.border, lineWidth: 1)
            )
            .overlay(alignment: .topLeading) {
                ToolActivityTrayView(indicators: store.activeToolIndicators, style: .canvasOverlay)
                    .padding(8)
            }
            .contentShape(Rectangle())
            .onTapGesture {
                if !isCasting { watchAudio.toggleMute() }
            }

            Group {
                if isCasting {
                    Label("TV Audio", systemImage: "airplayaudio")
                        .foregroundStyle(NarratronTheme.musicAccent)
                } else {
                    Label(watchAudio.isMuted ? "Muted" : "Audio", systemImage: watchAudio.isMuted ? "speaker.slash.fill" : "speaker.wave.2.fill")
                        .foregroundStyle(watchAudio.isMuted ? NarratronTheme.textMuted : NarratronTheme.musicAccent)
                }
            }
            .font(.caption2.bold())
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
            .background(.black.opacity(0.65), in: Capsule())
            .padding(8)
            .allowsHitTesting(false)
        }
    }

    private var subtabPicker: some View {
        Picker("Watch Section", selection: $store.selectedWatchSubtab) {
            ForEach(store.visibleWatchSubtabs) { subtab in
                Text(subtab.title).tag(subtab)
            }
        }
        .pickerStyle(.segmented)
        .onChange(of: store.selectedWatchSubtab) { _, next in
            if next == .story {
                Task { await store.refreshStoryLog() }
            } else if next == .chat {
                Task { await store.refreshChat() }
            }
        }
    }

    @ViewBuilder
    private var activeSubtabView: some View {
        switch store.selectedWatchSubtab {
        case .chat:
            chatSubtab
        case .agent:
            agentSubtab
        case .story:
            storySubtab
        case .game:
            if store.featureFlags.hostedGamePanelsEnabled {
                gameSubtab
            } else {
                chatSubtab
            }
        }
    }

    private var chatSubtab: some View {
        let visibleMessages = store.visibleChatMessages
        return VStack(spacing: 8) {
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 8) {
                        ForEach(visibleMessages) { msg in
                            chatRow(msg)
                                .id(msg.id)
                        }
                    }
                    .padding(.vertical, 4)
                }
                .onChange(of: visibleMessages.count) { _, _ in
                    if let last = visibleMessages.last {
                        withAnimation {
                            proxy.scrollTo(last.id, anchor: .bottom)
                        }
                    }
                }
            }

            HStack(spacing: 8) {
                TextField("Type an idea…", text: $chatDraft)
                    .textFieldStyle(.roundedBorder)
                    .focused($isChatDraftFocused)
                    .submitLabel(.send)
                    .onSubmit { sendChat(asSuggestion: false) }

                Button {
                    sendChat(asSuggestion: true)
                } label: {
                    Image(systemName: "lightbulb.fill")
                        .foregroundStyle(NarratronTheme.goldAccent)
                }
                .buttonStyle(.bordered)
                .disabled(chatDraft.trimmingCharacters(in: .whitespaces).isEmpty)
                .accessibilityLabel("Send as suggestion")

                Button {
                    sendChat(asSuggestion: false)
                } label: {
                    Image(systemName: "paperplane.fill")
                }
                .buttonStyle(.borderedProminent)
                .tint(NarratronTheme.goldAccent)
                .foregroundStyle(.black)
                .disabled(chatDraft.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .narratronCard()
    }

    private func chatRow(_ msg: ChatMessageItem) -> some View {
        let blockable = store.currentUser != nil
            ? msg.blockableUsername(currentUsername: store.currentUser?.username)
            : nil
        return HStack(alignment: .top, spacing: 6) {
            VStack(alignment: .leading, spacing: 4) {
                if msg.type == "suggestion" {
                    HStack(alignment: .top) {
                        Text("💡 \(msg.author) suggests: ")
                            .font(.caption.bold())
                            .foregroundStyle(NarratronTheme.goldAccent)
                            + Text(msg.text)
                            .font(.caption)
                            .foregroundStyle(NarratronTheme.textPrimary)
                    }
                    HStack(spacing: 8) {
                        if msg.status == "accepted" {
                            Text("✓ Accepted")
                                .font(.caption2.bold())
                                .foregroundStyle(NarratronTheme.collabAccent)
                        } else {
                            if msg.author != store.currentUser?.effectiveDisplayName {
                                Button("👍 +1") {
                                    Task { await store.upvoteSuggestion(author: msg.author) }
                                }
                                .font(.caption2.bold())
                                .buttonStyle(.bordered)
                            } else {
                                Button("Withdraw") {
                                    Task { await store.withdrawMySuggestion() }
                                }
                                .font(.caption2)
                                .buttonStyle(.bordered)
                            }
                        }
                    }
                } else {
                    Text("\(msg.author): ")
                        .font(.caption.bold())
                        .foregroundStyle(msg.author.lowercased() == "narratron" || msg.author.lowercased() == "agent" ? .white : NarratronTheme.musicAccent)
                        + Text(msg.text)
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textPrimary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)

            if let blockable {
                Menu {
                    Button(role: .destructive) {
                        pendingBlockUsername = blockable
                    } label: {
                        Label("Block @\(blockable)", systemImage: "hand.raised.slash")
                    }
                } label: {
                    Image(systemName: "ellipsis")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                        .frame(minWidth: 28, minHeight: 24)
                        .contentShape(Rectangle())
                }
                .accessibilityLabel("Moderation options for \(blockable)")
            }
        }
        .contextMenu {
            if let blockable {
                Button(role: .destructive) {
                    pendingBlockUsername = blockable
                } label: {
                    Label("Block @\(blockable)", systemImage: "hand.raised.slash")
                }
            }
        }
    }

    private var agentSubtab: some View {
        ScrollView {
            VStack(spacing: 12) {
                let thought = store.status?.agentThought ?? RemoteAgentThought()
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Label("Narratron Thought", systemImage: "brain.head.profile")
                            .font(.caption.bold())
                            .foregroundStyle(thought.highlighted ? NarratronTheme.goldAccent : NarratronTheme.textMuted)
                        Spacer()
                        if store.status?.agentRunning == true {
                            Text("ACTIVE")
                                .font(.caption2.bold())
                                .foregroundStyle(NarratronTheme.collabAccent)
                        }
                    }
                    Text(thought.displayText)
                        .font(.body)
                        .foregroundStyle(thought.isWandering ? NarratronTheme.goldAccent : NarratronTheme.textPrimary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .narratronCard(borderColor: thought.highlighted ? NarratronTheme.goldAccent.opacity(0.75) : NarratronTheme.border)

                if let avatar = store.status?.avatar, avatar.hasValidPackage, store.status?.agentRunning == true,
                   let serverEnv {
                    let query = [
                        URLQueryItem(name: "theater_id", value: store.theaterID),
                        URLQueryItem(name: "package", value: avatar.package),
                        store.joinKey.isEmpty ? nil : URLQueryItem(name: "join_key", value: store.joinKey),
                    ].compactMap { $0 }
                    VStack(spacing: 8) {
                        AuthenticatedWebView(
                            url: serverEnv.apiURL(path: "/remote/avatar", queryItems: query),
                            bearerToken: bearerToken,
                            serverOrigin: serverEnv.baseURL,
                            avatar: avatar
                        )
                        .frame(height: 240)
                        if let action = avatar.action, !action.isEmpty {
                            Text("Action: \(action)")
                                .font(.caption.monospaced())
                                .foregroundStyle(NarratronTheme.textMuted)
                        }
                    }
                    .frame(maxWidth: .infinity)
                    .narratronCard()
                }
            }
        }
    }

    private var storySubtab: some View {
        VStack(spacing: 8) {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 10) {
                    if store.storyTurns.isEmpty {
                        Text("No story actions have been recorded yet.")
                            .font(.caption)
                            .foregroundStyle(NarratronTheme.textMuted)
                            .padding(.top, 12)
                    } else {
                        ForEach(store.storyTurns) { turn in
                            VStack(alignment: .leading, spacing: 6) {
                                if let action = turn.action {
                                    Text("Player action")
                                        .font(.caption2.bold())
                                        .foregroundStyle(NarratronTheme.goldAccent)
                                    Text(action.action ?? "")
                                        .font(.subheadline)
                                        .foregroundStyle(NarratronTheme.textPrimary)
                                }
                                if let plan = turn.plan?.output {
                                    ForEach(Array(plan.dieRolls.enumerated()), id: \.offset) { _, roll in
                                        Text(roll.formattedSummary)
                                            .font(.caption.monospaced())
                                            .foregroundStyle(NarratronTheme.sceneAccent)
                                    }
                                    if let narration = plan.narration, !narration.isEmpty {
                                        Text(narration)
                                            .font(.subheadline)
                                            .foregroundStyle(NarratronTheme.textPrimary)
                                    }
                                    ForEach(Array(plan.dialogue.enumerated()), id: \.offset) { _, line in
                                        Text("\(line.speaker.map { "\($0): " } ?? "")\(line.text ?? "")")
                                            .font(.caption)
                                            .foregroundStyle(NarratronTheme.musicAccent)
                                    }
                                }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .narratronCard()
                        }
                    }
                }
            }

            if store.isOrator {
                HStack(spacing: 10) {
                    Button {
                        Task { await voiceController.toggleMicrophone(reason: "story_mic") }
                    } label: {
                        Label(
                            voiceController.isTransmitting ? "Listening…" : "Speak",
                            systemImage: voiceController.isTransmitting ? "mic.fill" : "mic"
                        )
                        .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(voiceController.isTransmitting ? NarratronTheme.dangerAccent : NarratronTheme.surfaceElevated)
                    .disabled(!store.canControlLiveAgent)

                    Button {
                        onOpenCommand()
                    } label: {
                        Label("Type", systemImage: "keyboard")
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.bordered)
                    .disabled(!store.canControlLiveAgent)
                }
            }
        }
    }

    @ViewBuilder
    private var gameSubtab: some View {
        if let serverEnv {
            let query = [
                URLQueryItem(name: "theater_id", value: store.theaterID),
                store.joinKey.isEmpty ? nil : URLQueryItem(name: "join_key", value: store.joinKey),
            ].compactMap { $0 }
            AuthenticatedWebView(
                url: serverEnv.apiURL(path: "/remote/game", queryItems: query),
                bearerToken: bearerToken,
                serverOrigin: serverEnv.baseURL
            )
            .clipShape(RoundedRectangle(cornerRadius: 12))
            .overlay(
                RoundedRectangle(cornerRadius: 12)
                    .stroke(NarratronTheme.border, lineWidth: 1)
            )
        } else {
            ProgressView("Loading game…")
        }
    }

    private func sendChat(asSuggestion: Bool) {
        let outgoing = chatDraft
        Task {
            let sent = await store.sendChatMessage(outgoing, asSuggestion: asSuggestion)
            if sent {
                chatDraft = ""
            }
        }
    }
}
