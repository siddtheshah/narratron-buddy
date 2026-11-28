import NarratronKit
import SwiftUI
import UIKit

struct PartyTabView: View {
    @Bindable var store: TheaterRemoteStore

    var body: some View {
        ScrollView {
            VStack(spacing: 12) {
                joinKeyCard
                batonHolderCard
                connectedViewersCard
                contributorsCard
            }
            .padding(12)
        }
        .refreshable {
            await store.refreshBatonState()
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
}
