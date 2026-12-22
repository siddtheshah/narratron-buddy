import NarratronKit
import Network
import SwiftUI
import UIKit

struct TheaterWorkspaceView: View {
    let route: TheaterRoute
    let sessionStore: NarratronSessionStore
    @Environment(\.scenePhase) private var scenePhase

    @State private var store: TheaterRemoteStore
    @State private var voiceController: LiveVoiceController
    @State private var micSettings = MicrophoneSettingsStore()
    @State private var watchAudio = WatchAudioPlayer()
    @State private var pipController = CanvasPictureInPictureController()
    @State private var liveActivity = LiveActivityManager()
    @State private var hardwareInput = HardwareInputController()
    @State private var externalDisplay: ExternalDisplayManager

    @State private var showMusicSheet = false
    @State private var showCommandSheet = false
    @State private var showInputSettingsSheet = false
    @State private var showConfigSheet = false
    @State private var showMirroringSheet = false
    @State private var showClipPreview = false
    @State private var pendingConsentAction: AIDataSharingAction?
    @State private var actionToResumeAfterConsent: AIDataSharingAction?
    @State private var pathMonitor: NWPathMonitor?
    @State private var previewImage: UIImage?
    @FocusState private var isChatDraftFocused: Bool

    init(route: TheaterRoute, sessionStore: NarratronSessionStore) {
        self.route = route
        self.sessionStore = sessionStore
        let externalDisplay = ExternalDisplayManager.shared
        _externalDisplay = State(initialValue: externalDisplay)
        _voiceController = State(initialValue: LiveVoiceController(externalDisplay: externalDisplay))
        _store = State(
            initialValue: TheaterRemoteStore(
                theaterID: route.theaterID,
                joinKey: route.joinKey,
                currentUser: sessionStore.currentUser,
                apiClient: sessionStore.apiClient,
                aiConsentStore: sessionStore.aiConsentStore
            )
        )
    }

    var body: some View {
        ZStack(alignment: .bottom) {
            NarratronTheme.backgroundGradient

            VStack(spacing: 0) {
                statusHeaderBar
                if store.selectedTab != .watch {
                    ToolActivityTrayView(indicators: store.activeToolIndicators, style: .compactBar)
                }
                tabSelectorBar
                activeTabContent
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }

            // Hidden PiP host layer so Picture-in-Picture works from any tab
            PiPHostLayerView(displayLayer: pipController.displayLayer)
                .frame(width: 1, height: 1)
                .opacity(0.01)
                .allowsHitTesting(false)

            if let toast = store.toast {
                toastBanner(toast)
                    .transition(.move(edge: .bottom).combined(with: .opacity))
                    .padding(.horizontal, 16)
                    .padding(.bottom, 14)
            }
        }
        .navigationTitle(route.theaterName)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItemGroup(placement: .topBarTrailing) {
                if pipController.isSupported {
                    Button {
                        pipController.togglePictureInPicture()
                    } label: {
                        Image(systemName: pipController.isActive ? "pip.exit" : "pip.enter")
                            .foregroundStyle(pipController.isActive ? NarratronTheme.musicAccent : NarratronTheme.textPrimary)
                    }
                    .accessibilityLabel("Picture in Picture canvas")
                }

                Button {
                    showMirroringSheet = true
                } label: {
                    Image(systemName: externalDisplay.isExternalDisplayConnected ? "tv.fill" : "tv")
                        .foregroundStyle(
                            externalDisplay.isExternalDisplayConnected
                                ? NarratronTheme.collabAccent
                                : NarratronTheme.textPrimary
                        )
                }
                .accessibilityLabel("Screen Mirroring and AirPlay")
            }
        }
        .sheet(isPresented: $showMusicSheet) {
            MusicBrowserSheet(store: store)
        }
        .sheet(isPresented: $showCommandSheet) {
            CommandComposerSheet(store: store)
        }
        .sheet(isPresented: $showInputSettingsSheet) {
            InputSettingsSheet(
                micSettings: micSettings,
                voiceController: voiceController,
                sessionStore: sessionStore
            )
        }
        .sheet(isPresented: $showConfigSheet) {
            TheaterSettingsSheet(apiClient: store.apiClient, theaterID: store.theaterID)
        }
        .sheet(isPresented: $showMirroringSheet) {
            MirroringAndAudioSheet(
                externalDisplay: externalDisplay,
                pipController: pipController,
                voiceController: voiceController
            )
        }
        .sheet(item: $pendingConsentAction, onDismiss: {
            if let action = actionToResumeAfterConsent {
                actionToResumeAfterConsent = nil
                if sessionStore.aiConsentStore.hasConsent {
                    resumeActionAfterConsent(action)
                }
            }
        }) { action in
            AIDataConsentSheet(
                consentStore: sessionStore.aiConsentStore,
                mode: .prompt(
                    context: action.promptContextText,
                    onAllow: { actionToResumeAfterConsent = action }
                )
            )
        }
        .fullScreenCover(isPresented: $showClipPreview) {
            if let clipURL = store.recordedClipURL {
                ClipPreviewSheet(clipURL: clipURL) {
                    showClipPreview = false
                }
            }
        }
        .overlay {
            if let request = store.incomingBatonRequest {
                batonRequestOverlay(request)
            }
        }
        .onKeyPress(.space) {
            guard !isChatDraftFocused, !showCommandSheet, !showInputSettingsSheet, !showConfigSheet, store.canControlLiveAgent else { return .ignored }
            Task { await voiceController.toggleMicrophone(reason: "keyboard_space") }
            return .handled
        }
        .onChange(of: micSettings.vadThreshold) { _, newThreshold in
            voiceController.applyMicrophoneSettings(
                vadThreshold: newThreshold,
                preferredInputUID: micSettings.preferredInputUID
            )
        }
        .onChange(of: micSettings.preferredInputUID) { _, newUID in
            voiceController.applyMicrophoneSettings(
                vadThreshold: micSettings.vadThreshold,
                preferredInputUID: newUID
            )
        }
        .task {
            await configureServices()
            if !Task.isCancelled { store.start() }
        }
        .task(id: store.status?.previewURL) {
            await updatePreviewImage()
        }
        .onChange(of: externalDisplay.isPresentingStage) { _, _ in
            if NarratronCommandRouter.shared.activeRemoteStore === store {
                voiceController.updateExternalStageAudioCategory()
            }
        }
        .onChange(of: shouldPlayWatchAudio, initial: true) { _, active in
            watchAudio.update(status: store.status, active: active)
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .background && !voiceController.isBackgroundVoiceArmed {
                voiceController.syncWarmAgentConnection(shouldStayWarm: false)
                voiceController.endVoiceSession(reason: "app_backgrounded")
            } else if phase == .active {
                voiceController.syncWarmAgentConnection(
                    shouldStayWarm: store.canControlLiveAgent && sessionStore.aiConsentStore.hasConsent
                )
            }
        }
        .onChange(of: store.isOrator) { _, isOrator in
            if !isOrator {
                voiceController.syncWarmAgentConnection(shouldStayWarm: false)
                voiceController.endVoiceSession(reason: "baton_changed")
            } else {
                voiceController.syncWarmAgentConnection(
                    shouldStayWarm: scenePhase == .active && store.canControlLiveAgent && sessionStore.aiConsentStore.hasConsent
                )
            }
        }
        .onChange(of: sessionStore.aiConsentStore.hasConsent) { wasConsented, isConsented in
            if wasConsented && !isConsented {
                handleConsentRevoked()
            } else if isConsented {
                voiceController.syncWarmAgentConnection(
                    shouldStayWarm: scenePhase == .active && store.canControlLiveAgent
                )
            }
        }
        .onDisappear {
            store.stop()
            watchAudio.stopAll()
            pipController.stop()
            let router = NarratronCommandRouter.shared
            if router.activeRemoteStore === store {
                let wasPresentingStage = externalDisplay.isPresentingStage
                externalDisplay.clearStage()
                if wasPresentingStage { voiceController.updateExternalStageAudioCategory() }
                router.activeRemoteStore = nil
                router.activeVoiceController = nil
            }
            voiceController.syncWarmAgentConnection(shouldStayWarm: false)
            voiceController.endVoiceSession(reason: "view_closed")
            voiceController.clearConsentObserver()
            voiceController.canStartVoice = nil
            voiceController.onAIDataSharingConsentRequired = nil
            voiceController.onStateChanged = nil
            voiceController.onToast = nil
            store.onAIDataSharingConsentRequired = nil
            store.onSpeechReady = nil
            store.onStatusUpdated = nil
            hardwareInput.onMicPressed = nil
            hardwareInput.onMicReleased = nil
            hardwareInput.onNextScene = nil
            hardwareInput.onPreviousScene = nil
            hardwareInput.onGenerateImage = nil
            pathMonitor?.cancel()
            pathMonitor = nil
        }
    }

    private var statusHeaderBar: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(store.isConnected ? NarratronTheme.collabAccent : NarratronTheme.goldAccent)
                .frame(width: 8, height: 8)
                .accessibilityHidden(true)
            Text(connectionLabel)
                .font(.caption.weight(.semibold))
                .foregroundStyle(NarratronTheme.textMuted)

            Spacer()

            if voiceController.isSessionOpen {
                HStack(spacing: 5) {
                    Image(systemName: voiceController.isTransmitting ? "mic.fill" : "mic.slash.fill")
                    Text(voiceController.isTransmitting ? "LIVE" : "ARMED")
                }
                .font(.caption2.bold())
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(
                    (voiceController.isTransmitting ? NarratronTheme.dangerAccent : NarratronTheme.collabAccent)
                        .opacity(0.22),
                    in: Capsule()
                )
                .foregroundStyle(voiceController.isTransmitting ? NarratronTheme.dangerAccent : NarratronTheme.collabAccent)
            }

            if externalDisplay.isExternalDisplayConnected {
                Label("TV Stage", systemImage: "airplayvideo")
                    .font(.caption2.bold())
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(NarratronTheme.musicAccent.opacity(0.2), in: Capsule())
                    .foregroundStyle(NarratronTheme.musicAccent)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 6)
        .background(NarratronTheme.surface.opacity(0.85))
    }

    private var connectionLabel: String {
        guard store.isConnected else { return "Reconnecting…" }
        return store.status?.agentRunning == true ? "Connected · Agent On" : "Connected · Agent Off"
    }

    private var tabSelectorBar: some View {
        HStack(spacing: 6) {
            ForEach(store.visibleTabs) { tab in
                let selected = store.selectedTab == tab
                Button {
                    withAnimation(.snappy(duration: 0.2)) {
                        store.selectedTab = tab
                    }
                    onTabSelected(tab)
                } label: {
                    HStack(spacing: 5) {
                        Image(systemName: tab.systemImage)
                            .font(.caption)
                        Text(tab.title)
                            .font(.subheadline.weight(.semibold))
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 9)
                    .background(
                        selected
                            ? NarratronTheme.goldAccent.opacity(0.18)
                            : Color.white.opacity(0.03),
                        in: RoundedRectangle(cornerRadius: 8, style: .continuous)
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .stroke(selected ? NarratronTheme.goldAccent.opacity(0.55) : NarratronTheme.border, lineWidth: 1)
                    )
                    .foregroundStyle(selected ? NarratronTheme.goldAccent : NarratronTheme.textMuted)
                }
                .buttonStyle(.plain)
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
    }

    @ViewBuilder
    private var activeTabContent: some View {
        switch store.selectedTab {
        case .assets:
            AssetsTabView(
                store: store,
                environment: sessionStore.environment,
                onOpenMusic: {
                    showMusicSheet = true
                    Task { await store.loadPlaylists() }
                }
            )
        case .remote:
            RemoteControlsTabView(
                store: store,
                voiceController: voiceController,
                micSettings: micSettings,
                onOpenMusic: {
                    showMusicSheet = true
                    Task { await store.loadPlaylists() }
                },
                onOpenCommand: { openCommandComposerIfConsented() },
                onOpenInputSettings: { showInputSettingsSheet = true },
                onOpenConfig: { showConfigSheet = true },
                onPreviewClip: { showClipPreview = true }
            )
        case .watch:
            WatchTabView(
                store: store,
                voiceController: voiceController,
                watchAudio: watchAudio,
                previewImage: previewImage,
                isCasting: externalDisplay.isPresentingStage,
                isChatDraftFocused: $isChatDraftFocused,
                onOpenCommand: { openCommandComposerIfConsented() }
            )
        case .party:
            PartyTabView(store: store)
        }
    }

    private func batonRequestOverlay(_ request: BatonRequest) -> some View {
        ZStack {
            Color.black.opacity(0.7).ignoresSafeArea()
            VStack(spacing: 16) {
                Image(systemName: "mic.badge.plus")
                    .font(.system(size: 40))
                    .foregroundStyle(NarratronTheme.goldAccent)
                Text("Baton Pass Request!")
                    .font(.title3.bold())
                Text("The theater owner is passing you the microphone baton.")
                    .font(.subheadline)
                    .foregroundStyle(NarratronTheme.textMuted)
                    .multilineTextAlignment(.center)
                ProgressView(
                    value: store.batonSecondsRemaining,
                    total: Double(request.timeoutSeconds ?? 30)
                )
                .tint(NarratronTheme.goldAccent)
                HStack(spacing: 12) {
                    Button("Decline", role: .cancel) {
                        Task { await store.declineBatonPass() }
                    }
                    .buttonStyle(.bordered)
                    .frame(maxWidth: .infinity)

                    Button("Accept Baton") {
                        Task { await store.acceptBatonPass() }
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(NarratronTheme.collabAccent)
                    .foregroundStyle(.black)
                    .frame(maxWidth: .infinity)
                }
            }
            .padding(24)
            .narratronCard(borderColor: NarratronTheme.goldAccent.opacity(0.5))
            .padding(28)
        }
    }

    private func toastBanner(_ toast: RemoteToast) -> some View {
        HStack(spacing: 10) {
            Image(systemName: toast.kind == .error ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                .foregroundStyle(toast.kind == .error ? NarratronTheme.dangerAccent : NarratronTheme.collabAccent)
            Text(toast.message)
                .font(.footnote.weight(.medium))
                .foregroundStyle(NarratronTheme.textPrimary)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button {
                store.toast = nil
            } label: {
                Image(systemName: "xmark")
                    .font(.caption.bold())
                    .foregroundStyle(NarratronTheme.textMuted)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(NarratronTheme.surfaceElevated, in: RoundedRectangle(cornerRadius: 12))
        .overlay(
            RoundedRectangle(cornerRadius: 12)
                .stroke(
                    (toast.kind == .error ? NarratronTheme.dangerAccent : NarratronTheme.collabAccent).opacity(0.5),
                    lineWidth: 1
                )
        )
        .shadow(radius: 12)
    }

    private var shouldPlayWatchAudio: Bool {
        !externalDisplay.isPresentingStage && (store.selectedTab == .watch || !watchAudio.isMuted)
    }

    private func onTabSelected(_ tab: RemoteTab) {
        if tab == .assets && store.isOrator {
            Task { await store.loadAssets() }
        } else if tab == .party {
            Task { await store.refreshBatonState() }
        } else if tab == .watch {
            Task {
                await store.refreshChat()
                if store.selectedWatchSubtab == .story {
                    await store.refreshStoryLog()
                }
            }
        }
    }

    private func updatePreviewImage() async {
        guard let url = sessionStore.environment.resolveMediaURL(store.status?.previewURL) else {
            previewImage = nil
            pipController.clearSceneImage()
            return
        }
        if let data = try? await store.apiClient.fetchData(from: url),
           !Task.isCancelled, let image = UIImage(data: data) {
            previewImage = image
            pipController.updateSceneImage(image)
        }
    }

    private func configureServices() async {
        let token = await sessionStore.apiClient.currentToken()
        guard !Task.isCancelled else { return }
        let env = sessionStore.environment
        voiceController.configure(
            theaterID: route.theaterID,
            environment: env,
            bearerToken: token,
            aiConsentStore: sessionStore.aiConsentStore
        )
        micSettings.syncFromUser(sessionStore.currentUser)
        voiceController.applyMicrophoneSettings(
            vadThreshold: micSettings.vadThreshold,
            preferredInputUID: micSettings.preferredInputUID
        )
        voiceController.canStartVoice = { [weak store] in
            store?.canControlLiveAgent == true
        }
        voiceController.onAIDataSharingConsentRequired = { action in
            presentConsentPrompt(for: action)
        }
        store.onAIDataSharingConsentRequired = { action in
            presentConsentPrompt(for: action)
        }
        watchAudio.configure(environment: env, bearerToken: token)
        let router = NarratronCommandRouter.shared
        if externalDisplay.isPresentingStage, router.activeVoiceController !== voiceController {
            router.activeVoiceController?.endVoiceSession(reason: "external_stage_changed")
        }
        router.activeVoiceController = voiceController
        router.activeRemoteStore = store
        externalDisplay.updateStage(
            theaterID: route.theaterID,
            environment: env,
            bearerToken: token,
            joinKey: store.joinKey
        )

        voiceController.onToast = { message, kind in
            store.showToast(message, kind: kind)
        }
        voiceController.onStateChanged = { [weak store, weak voiceController] mode in
            guard let store, let voiceController else { return }
            Task {
                await liveActivity.sync(
                    theaterID: route.theaterID,
                    theaterName: route.theaterName,
                    mode: mode,
                    agentRunning: store.status?.agentRunning ?? false,
                    route: voiceController.activeRouteDescription
                )
            }
        }

        store.onSpeechReady = { audioURL, generation in
            watchAudio.enqueueSpeech(audioURL: audioURL, speechGeneration: generation)
        }
        store.onStatusUpdated = { next in
            watchAudio.update(status: next, active: shouldPlayWatchAudio)
            if !next.agentRunning || !store.isOrator {
                voiceController.syncWarmAgentConnection(shouldStayWarm: false)
                voiceController.endVoiceSession(reason: "agent_unavailable")
            } else {
                voiceController.syncWarmAgentConnection(
                    shouldStayWarm: (scenePhase == .active || voiceController.isBackgroundVoiceArmed)
                        && sessionStore.aiConsentStore.hasConsent
                )
            }
            if router.activeRemoteStore === store {
                externalDisplay.updateStage(
                    theaterID: route.theaterID,
                    environment: env,
                    bearerToken: token,
                    joinKey: store.joinKey
                )
            }
            if voiceController.isSessionOpen {
                Task {
                    await liveActivity.sync(
                        theaterID: route.theaterID,
                        theaterName: route.theaterName,
                        mode: voiceController.mode,
                        agentRunning: next.agentRunning,
                        route: voiceController.activeRouteDescription
                    )
                }
            }
        }

        hardwareInput.onMicPressed = {
            guard store.canControlLiveAgent else { return }
            Task { await voiceController.startTransmitting(reason: "bluetooth_button_down") }
        }
        hardwareInput.onMicReleased = {
            Task { await voiceController.stopTransmitting(reason: "bluetooth_button_up") }
        }
        hardwareInput.onNextScene = {
            guard store.canUseTheaterControls else { return }
            Task { await store.triggerOratorAction(.nextImage) }
        }
        hardwareInput.onPreviousScene = {
            guard store.canUseTheaterControls else { return }
            Task { await store.triggerOratorAction(.previousImage) }
        }
        hardwareInput.onGenerateImage = {
            guard store.canControlLiveAgent else { return }
            Task { await store.triggerOratorAction(.newImage) }
        }

        pathMonitor?.cancel()
        let monitor = NWPathMonitor()
        pathMonitor = monitor
        monitor.pathUpdateHandler = { [weak store, weak voiceController] path in
            if path.status == .satisfied {
                Task { @MainActor in
                    store?.reconnectAfterNetworkChange()
                    if let store, let voiceController, store.canControlLiveAgent, voiceController.hasAIDataSharingConsent {
                        voiceController.syncWarmAgentConnection(shouldStayWarm: true)
                    }
                }
            }
        }
        monitor.start(queue: DispatchQueue.global(qos: .utility))
    }

    private func openCommandComposerIfConsented() {
        if store.requireAIDataSharingConsent(for: .typedDirection) {
            showCommandSheet = true
        }
    }

    private func presentConsentPrompt(for action: AIDataSharingAction) {
        if showCommandSheet {
            showCommandSheet = false
        }
        if showConfigSheet {
            showConfigSheet = false
        }
        if pendingConsentAction == nil {
            pendingConsentAction = action
        }
    }

    private func resumeActionAfterConsent(_ action: AIDataSharingAction) {
        switch action {
        case .startAgent:
            Task { await store.toggleAgent() }
        case .liveVoice:
            Task { await voiceController.startTransmitting(reason: "ai_consent_granted") }
        case .backgroundVoice:
            Task { await voiceController.setBackgroundVoiceArmed(true) }
        case .typedDirection:
            showCommandSheet = true
        case .configUpdate:
            showConfigSheet = true
        case .chatSuggestion:
            store.showToast("AI data sharing allowed. Tap Send to submit your suggestion.", kind: .info)
        case .generateMedia(let kind):
            Task { await store.triggerOratorAction(kind) }
        }
    }

    private func handleConsentRevoked() {
        showCommandSheet = false
        showConfigSheet = false
        actionToResumeAfterConsent = nil
        pendingConsentAction = nil
        voiceController.syncWarmAgentConnection(shouldStayWarm: false)
        voiceController.endVoiceSession(reason: "ai_consent_revoked")
        Task { await store.stopAgentForConsentRevocation() }
    }
}
