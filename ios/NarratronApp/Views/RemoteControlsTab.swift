import NarratronKit
import SwiftUI

struct RemoteControlsTabView: View {
    @Bindable var store: TheaterRemoteStore
    @Bindable var voiceController: LiveVoiceController
    @Bindable var micSettings: MicrophoneSettingsStore
    let onOpenMusic: () -> Void
    let onOpenCommand: () -> Void
    let onOpenInputSettings: () -> Void
    let onOpenConfig: () -> Void
    let onPreviewClip: () -> Void

    @State private var micHoldStart: Date?

    var body: some View {
        ScrollView {
            VStack(spacing: 10) {
                agentBar
                collabBar
                sceneBar
                musicBar
                if store.status?.isAdventureMode == true {
                    storyDirectionBar
                }
                voiceControlCard
                clipRecordingCard
                settingsCard
            }
            .padding(12)
        }
    }

    private var agentBar: some View {
        HStack {
            Text("Agent")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(NarratronTheme.goldAccent)
                .frame(width: 72, alignment: .leading)
            Button {
                Task { await store.toggleAgent() }
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: "power")
                        .font(.title3.weight(.semibold))
                    Text(store.status?.agentRunning == true ? "On — Tap to Stop" : "Off — Tap to Start")
                        .font(.subheadline.weight(.semibold))
                }
                .frame(maxWidth: .infinity)
                .frame(height: 48)
                .background(
                    (store.status?.agentRunning == true ? NarratronTheme.dangerAccent : NarratronTheme.collabAccent)
                        .opacity(0.16),
                    in: RoundedRectangle(cornerRadius: 10)
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 10)
                        .stroke(
                            (store.status?.agentRunning == true ? NarratronTheme.dangerAccent : NarratronTheme.collabAccent)
                                .opacity(0.45),
                            lineWidth: 1
                        )
                )
                .foregroundStyle(store.status?.agentRunning == true ? NarratronTheme.dangerAccent : NarratronTheme.collabAccent)
            }
            .disabled(!store.canUseTheaterControls)
        }
        .narratronCard()
    }

    private var collabBar: some View {
        HStack {
            Text("Collab")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(NarratronTheme.collabAccent)
                .frame(width: 72, alignment: .leading)
            Button {
                Task { await store.toggleCollaboration() }
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: store.status?.viewerCollabEnabled == true ? "person.2.fill" : "person.2")
                    Text(store.status?.viewerCollabEnabled == true ? "Audience Collab On" : "Audience Collab Off")
                        .font(.subheadline.weight(.semibold))
                }
                .frame(maxWidth: .infinity)
                .frame(height: 44)
                .background(
                    NarratronTheme.collabAccent.opacity(store.status?.viewerCollabEnabled == true ? 0.24 : 0.08),
                    in: RoundedRectangle(cornerRadius: 10)
                )
                .foregroundStyle(NarratronTheme.collabAccent)
            }
            .disabled(!store.canUseTheaterControls)
        }
        .narratronCard()
    }

    private var sceneBar: some View {
        let tint = NarratronTheme.sceneAccent
        return mediaBar("Scene", tint: tint) {
            mediaArrow("Previous scene", systemImage: "arrow.left", tint: tint, action: .previousImage)
            mediaPin("scene", pinned: store.status?.pinned == true, tint: tint, action: .toggleCanvasPin)
            mediaArrow("Next scene", systemImage: "arrow.right", tint: tint, action: .nextImage)
            mediaGenerate("New image", tint: tint, action: .newImage)
        }
    }

    private var musicBar: some View {
        ViewThatFits(in: .horizontal) {
            musicBar(headingWidth: 76, arrowWidth: 48, spacing: 6)
            musicBar(headingWidth: 44, arrowWidth: 44, spacing: 4)
        }
    }

    private func musicBar(headingWidth: CGFloat, arrowWidth: CGFloat, spacing: CGFloat) -> some View {
        let tint = NarratronTheme.musicAccent
        return mediaBar("Music", tint: tint, headingWidth: headingWidth, spacing: spacing) {
            mediaArrow("Previous track", systemImage: "arrow.left", tint: tint, width: arrowWidth, action: .previousMusic)
            mediaPin("music", pinned: store.status?.musicPinned == true, tint: tint, action: .toggleMusicPin)
            mediaArrow("Next track", systemImage: "arrow.right", tint: tint, width: arrowWidth, action: .nextMusic)
            mediaButton(
                "Browse music",
                systemImage: "music.note.list",
                font: .system(size: 20),
                tint: tint,
                fill: .white.opacity(0.025),
                border: NarratronTheme.border,
                disabled: !store.canUseTheaterControls
            ) {
                onOpenMusic()
            }
            mediaGenerate("New music", tint: tint, action: .newMusic)
        }
    }

    private func mediaBar<Controls: View>(
        _ title: LocalizedStringKey,
        tint: Color,
        headingWidth: CGFloat = 76,
        spacing: CGFloat = 6,
        @ViewBuilder controls: () -> Controls
    ) -> some View {
        HStack(spacing: spacing) {
            Text(title)
                .font(.subheadline.weight(.semibold))
                .lineLimit(1)
                .minimumScaleFactor(0.7)
                .foregroundStyle(tint)
                .padding(.leading, 3)
                .frame(width: headingWidth, alignment: .leading)
                .accessibilityAddTraits(.isHeader)
            controls()
        }
        .narratronCard(padding: 6)
    }

    private var storyDirectionBar: some View {
        HStack {
            Text("Direction")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(NarratronTheme.goldAccent)
                .frame(width: 72, alignment: .leading)
            Button {
                Task { await store.triggerOratorAction(.updateStory) }
            } label: {
                Text("Update Story")
                    .font(.subheadline.weight(.semibold))
                    .frame(maxWidth: .infinity)
                    .frame(height: 40)
            }
            .buttonStyle(.bordered)
            .tint(NarratronTheme.goldAccent)
            .disabled(!store.canControlLiveAgent)
        }
        .narratronCard()
    }

    private var voiceControlCard: some View {
        VStack(spacing: 12) {
            HStack(spacing: 10) {
                // Ergonomic Push-to-Talk (hold > 350ms) + Tap-to-Toggle mic control with live VU ring
                ZStack {
                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                        .fill(
                            voiceController.isTransmitting
                                ? NarratronTheme.dangerAccent.opacity(0.24)
                                : NarratronTheme.surfaceElevated
                        )
                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                        .stroke(
                            voiceController.isTransmitting ? NarratronTheme.dangerAccent : NarratronTheme.border,
                            lineWidth: voiceController.isTransmitting ? 2 : 1
                        )
                    HStack(spacing: 10) {
                        ZStack {
                            if voiceController.isTransmitting {
                                Circle()
                                    .fill(NarratronTheme.dangerAccent.opacity(0.35))
                                    .frame(
                                        width: 28 + CGFloat(voiceController.inputLevel) * 18,
                                        height: 28 + CGFloat(voiceController.inputLevel) * 18
                                    )
                                    .animation(.linear(duration: 0.08), value: voiceController.inputLevel)
                            }
                            Image(systemName: voiceController.isTransmitting ? "mic.fill" : "mic")
                                .font(.title3.weight(.semibold))
                        }
                        VStack(alignment: .leading, spacing: 2) {
                            Text(voiceController.isTransmitting ? "Listening…" : "Microphone")
                                .font(.subheadline.weight(.bold))
                            Text(micControlSubtitle)
                                .font(.caption2)
                                .foregroundStyle(NarratronTheme.textMuted)
                        }
                    }
                    .foregroundStyle(voiceController.isTransmitting ? NarratronTheme.dangerAccent : NarratronTheme.textPrimary)
                    .padding(.horizontal, 12)
                }
                .frame(maxWidth: .infinity)
                .frame(height: 58)
                .opacity(store.canControlLiveAgent ? 1 : 0.4)
                .contentShape(Rectangle())
                .gesture(
                    DragGesture(minimumDistance: 0)
                        .onChanged { _ in
                            guard store.canControlLiveAgent, micHoldStart == nil else { return }
                            if !voiceController.hasAIDataSharingConsent {
                                micHoldStart = Date.distantPast
                                Task { await voiceController.startTransmitting(reason: "ios_button_press") }
                                return
                            }
                            micHoldStart = Date()
                            if micSettings.pushToTalkEnabled {
                                if !voiceController.isTransmitting {
                                    Task { await voiceController.startTransmitting(reason: "ios_ptt_press") }
                                }
                            } else if !voiceController.isTransmitting {
                                Task { await voiceController.startTransmitting(reason: "ios_button_press") }
                            } else {
                                Task { await voiceController.stopTransmitting(reason: "ios_button_toggle") }
                                // Mark hold as already handled so release doesn't double-toggle
                                micHoldStart = Date.distantPast
                            }
                        }
                        .onEnded { _ in
                            guard let started = micHoldStart else { return }
                            micHoldStart = nil
                            if started == Date.distantPast { return }
                            if micSettings.pushToTalkEnabled || Date().timeIntervalSince(started) > 0.35 {
                                Task { await voiceController.stopTransmitting(reason: "ios_ptt_release") }
                            }
                        }
                )

                Button {
                    onOpenCommand()
                } label: {
                    VStack(spacing: 4) {
                        Image(systemName: "keyboard")
                            .font(.title3)
                        Text("Type")
                            .font(.caption.weight(.semibold))
                    }
                    .frame(width: 74, height: 58)
                    .background(NarratronTheme.surfaceElevated, in: RoundedRectangle(cornerRadius: 12))
                    .overlay(
                        RoundedRectangle(cornerRadius: 12)
                            .stroke(NarratronTheme.border, lineWidth: 1)
                    )
                }
                .foregroundStyle(NarratronTheme.textPrimary)
                .disabled(!store.canControlLiveAgent)
            }

            // Native iOS Differentiator: Keep voice open when minimized / screen locked
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Keep Voice Open When Minimized")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Text("Route: \(voiceController.activeRouteDescription) · AirPods & Action Button ready")
                        .font(.caption2)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
                Spacer()
                Toggle(
                    "",
                    isOn: Binding(
                        get: { voiceController.isBackgroundVoiceArmed },
                        set: { newValue in
                            Task { await voiceController.setBackgroundVoiceArmed(newValue) }
                        }
                    )
                )
                .labelsHidden()
                .tint(NarratronTheme.collabAccent)
                .disabled(!store.canControlLiveAgent && !voiceController.isBackgroundVoiceArmed)
            }
            .padding(.top, 2)
        }
        .narratronCard(borderColor: voiceController.isTransmitting ? NarratronTheme.dangerAccent.opacity(0.55) : NarratronTheme.border)
    }

    private var micControlSubtitle: String {
        if micSettings.pushToTalkEnabled {
            return voiceController.isTransmitting ? "Release to mute" : "Hold to talk"
        }
        return voiceController.isTransmitting ? "Tap or release to mute" : "Tap to toggle · Hold to talk"
    }

    private var settingsCard: some View {
        HStack(alignment: .top) {
            Text("Settings")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(NarratronTheme.goldAccent)
                .frame(width: 72, alignment: .leading)
                .padding(.top, 12)
            VStack(spacing: 8) {
                Button {
                    onOpenInputSettings()
                } label: {
                    HStack(spacing: 8) {
                        Image(systemName: "mic.badge.plus")
                        Text("Input Settings")
                            .font(.subheadline.weight(.semibold))
                    }
                    .frame(maxWidth: .infinity)
                    .frame(height: 44)
                    .background(NarratronTheme.musicAccent.opacity(0.14), in: RoundedRectangle(cornerRadius: 10))
                    .overlay(
                        RoundedRectangle(cornerRadius: 10)
                            .stroke(NarratronTheme.musicAccent.opacity(0.4), lineWidth: 1)
                    )
                    .foregroundStyle(NarratronTheme.musicAccent)
                }

                if store.status?.isOwner == true {
                    Button {
                        onOpenConfig()
                    } label: {
                        HStack(spacing: 8) {
                            Image(systemName: "slider.horizontal.3")
                            Text("Theater Settings")
                                .font(.subheadline.weight(.semibold))
                        }
                        .frame(maxWidth: .infinity)
                        .frame(height: 44)
                        .background(NarratronTheme.goldAccent.opacity(0.14), in: RoundedRectangle(cornerRadius: 10))
                        .overlay(
                            RoundedRectangle(cornerRadius: 10)
                                .stroke(NarratronTheme.goldAccent.opacity(0.4), lineWidth: 1)
                        )
                        .foregroundStyle(NarratronTheme.goldAccent)
                    }
                }
            }
        }
        .narratronCard()
    }

    private var clipRecordingCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Text("Record")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(NarratronTheme.goldAccent)
                    .frame(width: 72, alignment: .leading)

                Button {
                    store.toggleClipRecording()
                } label: {
                    let isRecording: Bool = {
                        if case .recording = store.clipPhase { return true }
                        return false
                    }()
                    Text(isRecording ? "Stop" : (store.clipPhase == .idle ? "Start 30s Clip" : "Working…"))
                        .font(.subheadline.weight(.semibold))
                        .frame(maxWidth: .infinity)
                        .frame(height: 44)
                }
                .buttonStyle(.borderedProminent)
                .tint({
                    if case .recording = store.clipPhase { return NarratronTheme.dangerAccent }
                    return NarratronTheme.surfaceElevated
                }())
                .disabled(!store.isOrator || store.clipPhase == .starting || store.clipPhase == .processing)
            }

            if case .recording(let startedAt) = store.clipPhase {
                TimelineView(.periodic(from: startedAt, by: 0.2)) { context in
                    let elapsed = min(30, max(0, context.date.timeIntervalSince(startedAt)))
                    ProgressView(value: elapsed, total: 30)
                        .tint(NarratronTheme.dangerAccent)
                }
            }

            if !store.clipStatusMessage.isEmpty {
                Text(store.clipStatusMessage)
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.textMuted)
            }

            if let clipURL = store.recordedClipURL, store.clipPhase == .idle {
                HStack(spacing: 8) {
                    Button("Preview") {
                        onPreviewClip()
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(NarratronTheme.goldAccent)
                    .foregroundStyle(.black)

                    ShareLink(item: clipURL) {
                        Label("Share", systemImage: "square.and.arrow.up")
                    }
                    .buttonStyle(.bordered)

                    Button("Clear", role: .destructive) {
                        store.clearRecordedClip()
                    }
                    .buttonStyle(.bordered)
                }
            }
        }
        .narratronCard()
    }

    private func mediaArrow(
        _ label: LocalizedStringKey,
        systemImage: String,
        tint: Color,
        width: CGFloat = 48,
        action: OratorActionKind
    ) -> some View {
        mediaButton(
            label,
            systemImage: systemImage,
            font: .system(size: 23, weight: .bold),
            tint: tint,
            width: width,
            disabled: !store.canUseTheaterControls
        ) {
            Task { await store.triggerOratorAction(action) }
        }
    }

    private func mediaPin(_ media: String, pinned: Bool, tint: Color, action: OratorActionKind) -> some View {
        mediaButton(
            pinned ? "Unpin \(media)" : "Pin \(media)",
            systemImage: pinned ? "pin.fill" : "pin",
            font: .system(size: 18),
            tint: tint,
            fill: tint.opacity(pinned ? 0.28 : 0.14),
            border: tint.opacity(pinned ? 1 : 0.4),
            rotation: .degrees(pinned ? 0 : 35),
            disabled: !store.canUseTheaterControls
        ) {
            Task { await store.triggerOratorAction(action) }
        }
        .accessibilityAddTraits(pinned ? .isSelected : [])
    }

    private func mediaGenerate(_ label: LocalizedStringKey, tint: Color, action: OratorActionKind) -> some View {
        mediaButton(
            label,
            systemImage: "sparkles",
            font: .system(size: 22),
            tint: tint,
            width: nil,
            disabled: !store.canControlLiveAgent
        ) {
            Task { await store.triggerOratorAction(action) }
        }
    }

    private func mediaButton(
        _ label: LocalizedStringKey,
        systemImage: String,
        font: Font,
        tint: Color,
        width: CGFloat? = 44,
        fill: Color? = nil,
        border: Color? = nil,
        rotation: Angle = .zero,
        disabled: Bool,
        action: @escaping () -> Void
    ) -> some View {
        let shape = RoundedRectangle(cornerRadius: 6, style: .continuous)
        return Button(action: action) {
            Image(systemName: systemImage)
                .font(font)
                .foregroundStyle(tint)
                .rotationEffect(rotation)
                .frame(minWidth: width ?? 44, idealWidth: width ?? 44, maxWidth: width ?? .infinity)
                .frame(height: 44)
                .background(fill ?? tint.opacity(0.14), in: shape)
                .overlay(shape.strokeBorder(border ?? tint.opacity(0.4), lineWidth: 1))
                .contentShape(shape)
        }
        .buttonStyle(.plain)
        .accessibilityLabel(Text(label))
        .disabled(disabled)
        .opacity(disabled ? 0.38 : 1)
    }
}

struct CommandComposerSheet: View {
    @Bindable var store: TheaterRemoteStore
    @Environment(\.dismiss) private var dismiss
    @State private var text = ""
    @State private var isSending = false

    var body: some View {
        NavigationStack {
            VStack(spacing: 16) {
                TextEditor(text: $text)
                    .frame(minHeight: 120)
                    .padding(8)
                    .background(NarratronTheme.surface, in: RoundedRectangle(cornerRadius: 10))
                    .overlay(
                        RoundedRectangle(cornerRadius: 10)
                            .stroke(NarratronTheme.border, lineWidth: 1)
                    )
                Text("Tell Narratron what happens next, set a scene tone, or direct NPCs.")
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.textMuted)
                    .frame(maxWidth: .infinity, alignment: .leading)
                Spacer()
            }
            .padding()
            .background(NarratronTheme.background.ignoresSafeArea())
            .navigationTitle("Direct Narratron")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Send") {
                        isSending = true
                        Task {
                            let ok = await store.sendCommand(text)
                            isSending = false
                            if ok { dismiss() }
                        }
                    }
                    .disabled(isSending || text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
        }
        .presentationDetents([.medium])
    }
}

struct MirroringAndAudioSheet: View {
    @Bindable var externalDisplay: ExternalDisplayManager
    @Bindable var pipController: CanvasPictureInPictureController
    @Bindable var voiceController: LiveVoiceController
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                Section("AirPlay Audio & Video Routing") {
                    HStack {
                        Label("Select AirPlay Speaker / TV", systemImage: "airplayaudio")
                        Spacer()
                        AirPlayRoutePicker()
                            .frame(width: 36, height: 36)
                    }
                }

                Section("Second-Screen TV / Projector Mirroring") {
                    HStack {
                        Text("External Display")
                        Spacer()
                        Text(externalDisplay.isExternalDisplayConnected ? "Connected" : "Not Connected")
                            .foregroundStyle(externalDisplay.isExternalDisplayConnected ? NarratronTheme.collabAccent : NarratronTheme.textMuted)
                    }

                    Text("Connect with AirPlay Screen Mirroring or USB-C/HDMI to play the theater stage and its audio on the TV. The Remote controls stay on your iPhone.")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }

                Section("Multitasking Picture-in-Picture") {
                    Button {
                        pipController.togglePictureInPicture()
                    } label: {
                        Label(
                            pipController.isActive ? "Stop Floating Canvas PiP" : "Start Floating Canvas PiP",
                            systemImage: pipController.isActive ? "pip.exit" : "pip.enter"
                        )
                    }
                    .disabled(!pipController.isSupported)

                    Text("Float the live Narratron scene over other apps (like D&D Beyond or Notes) while background voice remains open.")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }

                Section("Hardware & Button Mic Controls") {
                    Label("AirPods / Headset Stem Press toggles mic mute", systemImage: "airpodspro")
                    Label("iPhone Action Button: assign \"Toggle Narratron Microphone\" in Settings → Action Button → Shortcut", systemImage: "button.programmable")
                    Label("Bluetooth Clicker / Gamepad: A = PTT Mic, L/R Bumpers = Prev/Next Scene", systemImage: "gamecontroller")
                    Label("Active Input: \(voiceController.activeRouteDescription)", systemImage: "mic")
                }
                .font(.caption)
            }
            .navigationTitle("Mirroring & Voice")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .presentationDetents([.medium, .large])
    }
}
