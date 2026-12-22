import AVFoundation
import NarratronKit
import SwiftUI
import UIKit

struct InputSettingsSheet: View {
    @Bindable var micSettings: MicrophoneSettingsStore
    @Bindable var voiceController: LiveVoiceController
    let sessionStore: NarratronSessionStore
    @Environment(\.dismiss) private var dismiss

    @State private var tester = MicrophoneTester()
    @State private var deviceSelectionHint: String?
    @State private var copiedDiagnostics = false

    private var selectedDeviceBinding: Binding<String> {
        Binding(
            get: { micSettings.preferredInputUID ?? "" },
            set: { newValue in
                let uid = newValue.isEmpty ? nil : newValue
                micSettings.preferredInputUID = uid
                deviceSelectionHint = "Saved on this device. Used for live voice and mic tests."
            }
        )
    }

    private var sensitivityBinding: Binding<Double> {
        Binding(
            get: { Double(micSettings.sensitivityPercent) },
            set: { newValue in
                micSettings.sensitivityPercent = Int(newValue.rounded())
            }
        )
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Text("Choose your input, tune detection, and verify playback.")
                        .font(.subheadline)
                        .foregroundStyle(NarratronTheme.textMuted)
                        .padding(.horizontal, 2)

                    microphoneInputCard
                    sensitivityCard
                    microphoneTesterCard
                    diagnosticsCard
                    hardwareShortcutsCard
                }
                .padding(16)
            }
            .background(NarratronTheme.background.ignoresSafeArea())
            .navigationTitle("Input Configuration")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        dismiss()
                    }
                    .fontWeight(.semibold)
                }
            }
        }
        .presentationDetents([.large])
        .task {
            await tester.refreshAvailableInputs(
                requestPermission: false,
                liveSessionActive: voiceController.isSessionOpen
            )
        }
        .onDisappear {
            tester.stopAll()
            voiceController.updateExternalStageAudioCategory()
        }
    }

    private var microphoneInputCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label("Microphone Input", systemImage: "mic")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(NarratronTheme.textPrimary)
                Spacer()
                Button {
                    deviceSelectionHint = nil
                    Task {
                        await tester.refreshAvailableInputs(
                            requestPermission: true,
                            liveSessionActive: voiceController.isSessionOpen
                        )
                    }
                } label: {
                    Label("Refresh", systemImage: "arrow.clockwise")
                        .font(.caption.weight(.semibold))
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .tint(NarratronTheme.musicAccent)
            }

            HStack {
                Text("Input Device")
                    .font(.subheadline)
                    .foregroundStyle(NarratronTheme.textMuted)
                Spacer()
                Picker("Microphone Input", selection: selectedDeviceBinding) {
                    Text("System Default").tag("")
                    ForEach(tester.availableInputs) { option in
                        Text(option.name).tag(option.id)
                    }
                }
                .pickerStyle(.menu)
                .tint(NarratronTheme.textPrimary)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background(NarratronTheme.background.opacity(0.65), in: RoundedRectangle(cornerRadius: 8))
            .overlay(
                RoundedRectangle(cornerRadius: 8)
                    .stroke(NarratronTheme.border, lineWidth: 1)
            )

            Text(deviceSelectionHint ?? tester.deviceHint)
                .font(.caption)
                .foregroundStyle(NarratronTheme.textMuted)

            Divider()
                .overlay(NarratronTheme.border)
                .padding(.vertical, 2)

            Toggle(isOn: $micSettings.pushToTalkEnabled) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Push to Talk")
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(NarratronTheme.textPrimary)
                    Text("Hold the mic button to speak")
                        .font(.caption)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }
            .tint(NarratronTheme.collabAccent)
        }
        .narratronCard()
    }

    private var sensitivityCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label("Mic Sensitivity", systemImage: "slider.horizontal.3")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(NarratronTheme.textPrimary)
                Spacer()
                if micSettings.isSyncingSensitivity {
                    ProgressView()
                        .controlSize(.mini)
                }
                Text("\(micSettings.sensitivityPercent)%")
                    .font(.subheadline.weight(.semibold).monospacedDigit())
                    .foregroundStyle(NarratronTheme.musicAccent)
            }

            Slider(
                value: sensitivityBinding,
                in: 0...100,
                step: 1
            ) {
                Text("Mic Sensitivity")
            } onEditingChanged: { editing in
                if !editing {
                    Task {
                        await micSettings.persistSensitivityToServer(
                            apiClient: sessionStore.apiClient,
                            sessionStore: sessionStore
                        )
                    }
                }
            }
            .tint(NarratronTheme.musicAccent)

            HStack {
                Text("Strict Noise (Low)")
                Spacer()
                Text("Whisper (High)")
            }
            .font(.caption)
            .foregroundStyle(NarratronTheme.textMuted)
        }
        .narratronCard()
    }

    private var microphoneTesterCard: some View {
        let thresholdPos = MicrophoneTester.meterPosition(forRMS: micSettings.vadThreshold)
        let detected = tester.isVoiceDetected(threshold: micSettings.vadThreshold)

        return VStack(alignment: .leading, spacing: 12) {
            HStack {
                Label("Test Microphone", systemImage: "headphones")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(NarratronTheme.textPrimary)
                Spacer()
                if tester.isRecording {
                    HStack(spacing: 6) {
                        if detected {
                            Text("VOICE")
                                .font(.caption2.bold())
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(NarratronTheme.collabAccent.opacity(0.24), in: Capsule())
                                .foregroundStyle(NarratronTheme.collabAccent)
                        }
                        Text(String(format: "%.1fs / 10s", tester.recordingElapsed))
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(NarratronTheme.dangerAccent)
                    }
                }
            }

            // Live input level meter with sensitivity threshold marker
            VStack(alignment: .leading, spacing: 4) {
                GeometryReader { proxy in
                    let width = proxy.size.width
                    let fillWidth = max(0, min(width, width * tester.meterLevel))
                    let markerX = max(2, min(width - 2, width * thresholdPos))

                    ZStack(alignment: .leading) {
                        Capsule()
                            .fill(NarratronTheme.background.opacity(0.85))
                        Capsule()
                            .fill(detected ? NarratronTheme.collabAccent : NarratronTheme.goldAccent.opacity(0.75))
                            .frame(width: fillWidth)
                            .animation(.linear(duration: 0.06), value: tester.meterLevel)
                        Rectangle()
                            .fill(NarratronTheme.textPrimary)
                            .frame(width: 2, height: 14)
                            .offset(x: markerX - 1)
                    }
                }
                .frame(height: 10)
                .accessibilityLabel("Microphone input level")

                HStack {
                    Text(tester.isRecording ? "Active: \(tester.activeInputName)" : "Level meter & detection threshold")
                    Spacer()
                    Text("Threshold")
                }
                .font(.caption2)
                .foregroundStyle(NarratronTheme.textMuted)
            }

            HStack(spacing: 10) {
                Button {
                    Task {
                        await tester.toggleRecording(
                            preferredInputUID: micSettings.preferredInputUID,
                            liveSessionActive: voiceController.isSessionOpen
                        )
                    }
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: tester.isRecording ? "stop.circle.fill" : "record.circle")
                        Text(tester.isRecording ? "Stop Recording" : "Record Test")
                            .font(.subheadline.weight(.semibold))
                    }
                    .frame(maxWidth: .infinity)
                    .frame(height: 44)
                    .background(
                        (tester.isRecording ? NarratronTheme.dangerAccent : NarratronTheme.musicAccent).opacity(0.18),
                        in: RoundedRectangle(cornerRadius: 10)
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: 10)
                            .stroke(
                                (tester.isRecording ? NarratronTheme.dangerAccent : NarratronTheme.musicAccent).opacity(0.5),
                                lineWidth: 1
                            )
                    )
                    .foregroundStyle(tester.isRecording ? NarratronTheme.dangerAccent : NarratronTheme.musicAccent)
                }
                .buttonStyle(.plain)

                Button {
                    tester.togglePlayback(liveSessionActive: voiceController.isSessionOpen)
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: tester.isPlaying ? "stop.fill" : "play.fill")
                        Text(tester.isPlaying ? "Stop" : "Play Back")
                            .font(.subheadline.weight(.semibold))
                    }
                    .frame(maxWidth: .infinity)
                    .frame(height: 44)
                    .background(NarratronTheme.surfaceElevated, in: RoundedRectangle(cornerRadius: 10))
                    .overlay(
                        RoundedRectangle(cornerRadius: 10)
                            .stroke(NarratronTheme.border, lineWidth: 1)
                    )
                    .foregroundStyle(NarratronTheme.textPrimary)
                }
                .buttonStyle(.plain)
                .disabled(!tester.hasRecording || tester.isRecording)
                .opacity((!tester.hasRecording || tester.isRecording) ? 0.45 : 1)
            }

            Text(tester.statusMessage)
                .font(.caption)
                .foregroundStyle(NarratronTheme.textMuted)
                .fixedSize(horizontal: false, vertical: true)
        }
        .narratronCard(borderColor: tester.isRecording ? NarratronTheme.dangerAccent.opacity(0.45) : NarratronTheme.border)
    }

    private var diagnosticsCard: some View {
        let diag = tester.diagnostics
        let permissionColor: Color = {
            switch diag.permission {
            case .granted: return NarratronTheme.collabAccent
            case .denied: return NarratronTheme.dangerAccent
            case .undetermined: return NarratronTheme.goldAccent
            @unknown default: return NarratronTheme.textMuted
            }
        }()

        return VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label("Microphone Diagnostics", systemImage: "stethoscope")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(NarratronTheme.textPrimary)
                Spacer()
                Button {
                    tester.refreshDiagnostics()
                } label: {
                    Image(systemName: "arrow.clockwise")
                        .font(.caption.weight(.semibold))
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .tint(NarratronTheme.goldAccent)
                .accessibilityLabel("Refresh diagnostics")

                Button {
                    UIPasteboard.general.string = diag.formattedReport
                    copiedDiagnostics = true
                    Task {
                        try? await Task.sleep(for: .seconds(2))
                        copiedDiagnostics = false
                    }
                } label: {
                    Text(copiedDiagnostics ? "Copied" : "Copy")
                        .font(.caption.weight(.semibold))
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .tint(NarratronTheme.musicAccent)
            }

            VStack(alignment: .leading, spacing: 6) {
                diagnosticRow("Permission", value: diag.permissionLabel, valueColor: permissionColor)
                diagnosticRow(
                    "App Input Muted",
                    value: diag.isInputMuted ? "Yes (Muted)" : "No",
                    valueColor: diag.isInputMuted ? NarratronTheme.dangerAccent : NarratronTheme.collabAccent
                )
                diagnosticRow(
                    "Hardware Input",
                    value: diag.isInputAvailable ? "Available (Gain \(String(format: "%.2f", diag.inputGain)))" : "Unavailable",
                    valueColor: diag.isInputAvailable ? NarratronTheme.textPrimary : NarratronTheme.dangerAccent
                )
                diagnosticRow("Session", value: "\(diag.sessionCategory) · \(diag.sessionMode)")
                diagnosticRow("Rate / IO", value: "\(Int(diag.sessionSampleRate)) Hz · \(String(format: "%.1f", diag.ioBufferDurationMs)) ms")
                diagnosticRow("Input Route", value: diag.activeInputRoute)
                diagnosticRow("Output Route", value: diag.activeOutputRoute)
                diagnosticRow("Available Inputs", value: "\(diag.availableInputCount)")

                Divider()
                    .overlay(NarratronTheme.border)
                    .padding(.vertical, 2)

                diagnosticRow("Engine Running", value: diag.engineRunning ? "Yes" : "No")
                diagnosticRow("HW Format", value: diag.hardwareFormatSummary)
                diagnosticRow(
                    "Audio Callbacks",
                    value: "\(diag.callbackCount) (\(diag.totalFramesCaptured) frames)",
                    valueColor: diag.callbackCount > 0 ? NarratronTheme.collabAccent : NarratronTheme.textMuted
                )
                diagnosticRow("16 kHz Samples", value: "\(diag.resampledSampleCount)")
                diagnosticRow(
                    "RMS (Now / Peak)",
                    value: String(format: "%.5f / %.5f", diag.currentRMS, diag.peakRMS),
                    valueColor: diag.peakRMS > 0 ? NarratronTheme.collabAccent : NarratronTheme.textMuted
                )
                if let error = diag.lastError {
                    diagnosticRow("Last Error", value: error, valueColor: NarratronTheme.dangerAccent)
                }
            }

            HStack(spacing: 8) {
                if diag.permission == .undetermined {
                    Button {
                        Task { await tester.requestPermissionOnly() }
                    } label: {
                        Text("Request Permission")
                            .font(.caption.weight(.semibold))
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(NarratronTheme.musicAccent)
                    .foregroundStyle(.black)
                }

                if diag.isInputMuted {
                    Button {
                        tester.unmuteInput()
                    } label: {
                        Text("Unmute Input")
                            .font(.caption.weight(.semibold))
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(NarratronTheme.dangerAccent)
                }

                Button {
                    if let url = URL(string: UIApplication.openSettingsURLString) {
                        UIApplication.shared.open(url)
                    }
                } label: {
                    Label("Open iOS Settings", systemImage: "gear")
                        .font(.caption.weight(.semibold))
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .tint(NarratronTheme.goldAccent)
            }
            .padding(.top, 2)
        }
        .narratronCard(borderColor: diag.permission == .denied || diag.isInputMuted ? NarratronTheme.dangerAccent.opacity(0.5) : NarratronTheme.border)
    }

    private func diagnosticRow(_ label: String, value: String, valueColor: Color = NarratronTheme.textPrimary) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(label)
                .font(.caption)
                .foregroundStyle(NarratronTheme.textMuted)
            Spacer(minLength: 8)
            Text(value)
                .font(.caption.monospaced())
                .foregroundStyle(valueColor)
                .multilineTextAlignment(.trailing)
        }
    }

    private var hardwareShortcutsCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("Hardware & Shortcuts", systemImage: "gamecontroller")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(NarratronTheme.textPrimary)

            VStack(alignment: .leading, spacing: 6) {
                Label("AirPods / Headset stem press toggles mic mute", systemImage: "airpodspro")
                Label("Action Button: assign \"Toggle Narratron Microphone\" in Settings", systemImage: "button.programmable")
                Label("Bluetooth Clicker / Gamepad: A = PTT Mic, L/R = Prev/Next Scene", systemImage: "gamecontroller")
                Label("External Keyboard: Spacebar toggles mic", systemImage: "keyboard")
            }
            .font(.caption)
            .foregroundStyle(NarratronTheme.textMuted)
        }
        .narratronCard()
    }
}
