import NarratronKit
import SwiftUI
import UIKit

struct PartyTabView: View {
    @Bindable var store: TheaterRemoteStore
    @State private var showReportSheet = false

    var body: some View {
        ScrollView {
            VStack(spacing: 12) {
                if store.isOwner || !store.joinKey.isEmpty {
                    joinKeyCard
                }
                batonHolderCard
                connectedViewersCard
                contributorsCard
                reportContentCard
            }
            .padding(12)
        }
        .refreshable {
            await store.refreshBatonState()
        }
        .sheet(isPresented: $showReportSheet) {
            TheaterReportSheet(store: store)
        }
    }

    private var joinKeyCard: some View {
        HStack {
            VStack(alignment: .leading, spacing: 4) {
                Text("Theater Key")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(NarratronTheme.textMuted)
                Text(store.joinKey.isEmpty ? "Unavailable" : store.joinKey)
                    .font(.title3.monospaced().bold())
                    .foregroundStyle(NarratronTheme.goldAccent)
            }
            Spacer()
            if !store.joinKey.isEmpty {
                Button {
                    UIPasteboard.general.string = store.joinKey
                    store.showToast("Theater key copied!", kind: .info)
                } label: {
                    Label("Copy", systemImage: "doc.on.doc")
                        .font(.caption.bold())
                }
                .buttonStyle(.bordered)

                ShareLink(item: "Join my Narratron theater with key: \(store.joinKey)") {
                    Image(systemName: "square.and.arrow.up")
                }
                .buttonStyle(.bordered)
            }
        }
        .narratronCard()
    }

    private var batonHolderCard: some View {
        let holder = store.batonState?.activeOrator ?? store.batonState?.owner
        return HStack {
            Label("Orator: @\(holder?.displayName ?? "Unknown")", systemImage: "crown.fill")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(NarratronTheme.goldAccent)
            Spacer()
            if store.isOwner && !store.isOrator {
                Button("Take Back Baton") {
                    Task { await store.takeBackBaton() }
                }
                .font(.caption.bold())
                .buttonStyle(.borderedProminent)
                .tint(NarratronTheme.dangerAccent)
            }
        }
        .narratronCard()
    }

    private var connectedViewersCard: some View {
        let ownerID = store.batonState?.owner?.id
        let contributorIDs = Set((store.batonState?.contributors ?? []).map(\.id))
        let viewers = (store.batonState?.activeViewers ?? []).filter { $0.id != ownerID }

        return VStack(alignment: .leading, spacing: 10) {
            Text("Connected Viewers")
                .font(.headline)
                .foregroundStyle(NarratronTheme.textPrimary)

            if viewers.isEmpty {
                Text("No other connected viewers online.")
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.textMuted)
            } else {
                ForEach(viewers) { viewer in
                    HStack {
                        Label("@\(viewer.displayName)", systemImage: "person.fill")
                            .font(.subheadline)
                        Spacer()
                        if contributorIDs.contains(viewer.id) {
                            Text("Contributor")
                                .font(.caption2.bold())
                                .padding(.horizontal, 8)
                                .padding(.vertical, 4)
                                .background(NarratronTheme.collabAccent.opacity(0.2), in: Capsule())
                                .foregroundStyle(NarratronTheme.collabAccent)
                        } else if store.isOwner {
                            Button("+ Contributor") {
                                Task { await store.addContributor(viewer.id) }
                            }
                            .font(.caption.bold())
                            .buttonStyle(.bordered)
                            .tint(NarratronTheme.collabAccent)
                        }
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .narratronCard()
    }

    private var contributorsCard: some View {
        let contributors = store.batonState?.contributors ?? []
        let activeOratorID = store.batonState?.activeOrator?.id
        let pendingTargetID = store.batonState?.batonRequest?.targetUserID

        return VStack(alignment: .leading, spacing: 10) {
            Text("Contributors")
                .font(.headline)
                .foregroundStyle(NarratronTheme.textPrimary)

            if contributors.isEmpty {
                Text("No contributors added yet.")
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.textMuted)
            } else {
                ForEach(contributors) { user in
                    HStack {
                        Label("@\(user.displayName)", systemImage: "mic")
                            .font(.subheadline)
                        Spacer()
                        if user.id == activeOratorID {
                            Text("Active Orator")
                                .font(.caption2.bold())
                                .padding(.horizontal, 8)
                                .padding(.vertical, 4)
                                .background(NarratronTheme.goldAccent.opacity(0.22), in: Capsule())
                                .foregroundStyle(NarratronTheme.goldAccent)
                        } else if user.id == pendingTargetID {
                            Text("Pending 30s…")
                                .font(.caption2.bold())
                                .foregroundStyle(NarratronTheme.musicAccent)
                        } else if store.isOwner {
                            Button("Pass Baton") {
                                Task { await store.requestBatonPass(to: user.id) }
                            }
                            .font(.caption.bold())
                            .buttonStyle(.borderedProminent)
                            .tint(NarratronTheme.goldAccent)
                            .foregroundStyle(.black)
                        }

                        if store.isOwner && user.id != activeOratorID {
                            Button(role: .destructive) {
                                Task { await store.removeContributor(user.id) }
                            } label: {
                                Image(systemName: "trash")
                                    .font(.caption)
                            }
                            .buttonStyle(.bordered)
                        }
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .narratronCard()
    }

    private var reportContentCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Safety & Feedback")
                .font(.headline)
                .foregroundStyle(NarratronTheme.textPrimary)
            Text("Report inappropriate content in this theater, file a bug, or share feedback.")
                .font(.caption)
                .foregroundStyle(NarratronTheme.textMuted)
            Button {
                showReportSheet = true
            } label: {
                Label("Report Content", systemImage: "flag")
                    .font(.subheadline.weight(.semibold))
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(.bordered)
            .tint(NarratronTheme.dangerAccent)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .narratronCard()
    }
}

private struct TheaterReportSheet: View {
    @Environment(\.dismiss) private var dismiss
    let store: TheaterRemoteStore

    @State private var selectedType: TheaterReportType = .harmfulContent
    @State private var details = ""
    @State private var isSubmitting = false
    @State private var errorMessage: String?

    private var trimmedDetails: String {
        details.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Picker("Report type", selection: $selectedType) {
                        Section("Malicious activity") {
                            ForEach(TheaterReportType.contentReasons) { reason in
                                Text(reason.title).tag(reason)
                            }
                        }
                        Section("Product feedback") {
                            ForEach(TheaterReportType.feedbackCategories) { category in
                                Text(category.title).tag(category)
                            }
                        }
                    }
                    .disabled(isSubmitting)
                } footer: {
                    Text(selectedType.descriptionText)
                }

                Section("What happened?") {
                    ZStack(alignment: .topLeading) {
                        if details.isEmpty {
                            Text(selectedType.placeholderText)
                                .foregroundStyle(.tertiary)
                                .padding(.top, 8)
                                .padding(.leading, 4)
                                .allowsHitTesting(false)
                        }
                        TextEditor(text: $details)
                            .frame(minHeight: 130)
                            .disabled(isSubmitting)
                            .onChange(of: details) { _, next in
                                if next.count > 4000 {
                                    details = String(next.prefix(4000))
                                }
                            }
                    }
                }

                if let errorMessage {
                    Section {
                        Text(errorMessage)
                            .font(.footnote)
                            .foregroundStyle(NarratronTheme.dangerAccent)
                    }
                }

                Section {
                    Button {
                        Task { await submit() }
                    } label: {
                        HStack {
                            Spacer()
                            if isSubmitting {
                                ProgressView()
                            } else {
                                Text("Send Report")
                                    .fontWeight(.semibold)
                            }
                            Spacer()
                        }
                    }
                    .disabled(isSubmitting || trimmedDetails.isEmpty)
                }
            }
            .navigationTitle("Report Content")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                        .disabled(isSubmitting)
                }
            }
        }
        .interactiveDismissDisabled(isSubmitting)
    }

    private func submit() async {
        guard !isSubmitting else { return }
        guard !trimmedDetails.isEmpty else {
            errorMessage = "Describe the problem before sending your report."
            return
        }
        isSubmitting = true
        errorMessage = nil
        defer { isSubmitting = false }
        do {
            try await store.submitReport(type: selectedType, details: trimmedDetails)
            dismiss()
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}
