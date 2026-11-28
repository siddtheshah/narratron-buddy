import NarratronKit
import SwiftUI
import UIKit

struct AssetsTabView: View {
    @Bindable var store: TheaterRemoteStore
    let onOpenMusic: () -> Void
    private let haptic = UIImpactFeedbackGenerator(style: .light)

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Button {
                    onOpenMusic()
                } label: {
                    HStack {
                        Label("Browse music", systemImage: "music.note.list")
                            .font(.subheadline.weight(.semibold))
                        Spacer()
                        Image(systemName: "chevron.right")
                    }
                    .foregroundStyle(NarratronTheme.musicAccent)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 6)
                }
                .narratronCard(borderColor: NarratronTheme.musicAccent.opacity(0.35))
                .disabled(!store.canUseTheaterControls)

                Text("Double-tap a card to send it to the canvas.")
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.textMuted)

                if let err = store.assetErrorMessage {
                    HStack {
                        Text(err)
                            .font(.caption)
                            .foregroundStyle(NarratronTheme.dangerAccent)
                        Spacer()
                        Button("Retry") {
                            Task { await store.loadAssets(force: true) }
                        }
                        .buttonStyle(.bordered)
                    }
                }

                assetCarouselSection(kind: .scenes, items: store.scenes)
                assetCarouselSection(kind: .characters, items: store.characters)
                assetCarouselSection(kind: .animations, items: store.animations)
            }
            .padding(12)
        }
        .refreshable {
            await store.loadAssets(force: true)
        }
        .task {
            if store.scenes.isEmpty && store.characters.isEmpty && store.animations.isEmpty {
                await store.loadAssets()
            }
        }
    }

    private func assetCarouselSection(kind: VisualAssetKind, items: [RemoteSceneAsset]) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(kind.title)
                .font(.headline)
                .foregroundStyle(NarratronTheme.goldAccent)

            if store.isLoadingAssets && items.isEmpty {
                ProgressView()
                    .padding(.vertical, 20)
            } else if items.isEmpty {
                Text(kind.emptyMessage)
                    .font(.caption)
                    .foregroundStyle(NarratronTheme.textMuted)
                    .padding(.vertical, 8)
            } else {
                ScrollView(.horizontal, showsIndicators: false) {
                    LazyHStack(spacing: 10) {
                        ForEach(items) { item in
                            assetCard(item: item, kind: kind)
                        }
                    }
                }
            }
        }
    }

    private func assetCard(item: RemoteSceneAsset, kind: VisualAssetKind) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            ZStack {
                Color.black.opacity(0.45)
                if item.isVideo {
                    VStack(spacing: 4) {
                        Image(systemName: "play.rectangle.fill")
                            .font(.title2)
                            .foregroundStyle(NarratronTheme.sceneAccent)
                        Text("Animation")
                            .font(.caption2)
                            .foregroundStyle(NarratronTheme.textMuted)
                    }
                } else {
                    AuthenticatedImageView(
                        url: resolvedMediaURL(item.mediaPath),
                        apiClient: store.apiClient,
                        contentMode: .fill
                    )
                }
            }
            .frame(width: 148, height: 96)
            .clipped()
            .clipShape(RoundedRectangle(cornerRadius: 8))

            Text(item.name)
                .font(.caption.weight(.semibold))
                .foregroundStyle(NarratronTheme.textPrimary)
                .lineLimit(2)
        }
        .frame(width: 148)
        .narratronCard()
        .onTapGesture(count: 2) {
            guard store.canUseTheaterControls else { return }
            haptic.impactOccurred()
            Task { await store.pushAsset(item, kind: kind) }
        }
        .accessibilityHint("Double-tap to send \(item.name) to the canvas")
    }

    private func resolvedMediaURL(_ rawPath: String?) -> URL? {
        guard let rawPath, !rawPath.isEmpty else { return nil }
        if let absolute = URL(string: rawPath), absolute.scheme != nil {
            return absolute
        }
        let saved = UserDefaults.standard.string(forKey: "narratron.ios.server_origin")
        let env = saved.flatMap(ServerEnvironment.parse) ?? .production
        return env.resolveMediaURL(rawPath)
    }
}

struct MusicBrowserSheet: View {
    @Bindable var store: TheaterRemoteStore
    @Environment(\.dismiss) private var dismiss
    @State private var selectedPlaylist: RemotePlaylistGroup?

    var body: some View {
        NavigationStack {
            List {
                if let playlist = selectedPlaylist {
                    Section {
                        Button {
                            Task {
                                await store.playPlaylistOrTrack(id: playlist.id, label: playlist.name)
                                dismiss()
                            }
                        } label: {
                            Label("Play entire playlist", systemImage: "play.fill")
                                .font(.headline)
                                .foregroundStyle(NarratronTheme.musicAccent)
                        }
                        .disabled(playlist.tracks.isEmpty)

                        ForEach(playlist.tracks) { track in
                            Button(track.name) {
                                Task {
                                    await store.playPlaylistOrTrack(id: track.id, label: track.name)
                                    dismiss()
                                }
                            }
                        }
                    }
                } else {
                    Section {
                        Button(role: .destructive) {
                            Task {
                                await store.playPlaylistOrTrack(id: "no_music", label: "No music")
                                dismiss()
                            }
                        } label: {
                            Label("No music (Stop)", systemImage: "speaker.slash")
                        }
                    }

                    Section("Playlists") {
                        if store.isLoadingPlaylists && store.playlists.isEmpty {
                            ProgressView("Loading playlists…")
                        } else if store.playlists.isEmpty {
                            Text("No playlists available.")
                                .foregroundStyle(NarratronTheme.textMuted)
                        } else {
                            ForEach(store.playlists) { group in
                                Button {
                                    selectedPlaylist = group
                                } label: {
                                    HStack {
                                        Text(group.name)
                                            .foregroundStyle(NarratronTheme.textPrimary)
                                        Spacer()
                                        Text("\(group.tracks.count) \(group.tracks.count == 1 ? "track" : "tracks")")
                                            .font(.caption)
                                            .foregroundStyle(NarratronTheme.textMuted)
                                        Image(systemName: "chevron.right")
                                            .font(.caption)
                                            .foregroundStyle(NarratronTheme.textMuted)
                                    }
                                }
                            }
                        }
                    }
                }
            }
            .navigationTitle(selectedPlaylist?.name ?? "Music")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if selectedPlaylist != nil {
                    ToolbarItem(placement: .topBarLeading) {
                        Button("Playlists") {
                            selectedPlaylist = nil
                        }
                    }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Close") { dismiss() }
                }
            }
        }
        .presentationDetents([.medium, .large])
    }
}
