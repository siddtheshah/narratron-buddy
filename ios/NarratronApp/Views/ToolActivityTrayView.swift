import NarratronKit
import SwiftUI

/// Displays active agent tool indicators (painting, writing, music, SFX, dice, reference),
/// matching the web canvas `#agent-activity-tray` palette and animations.
struct ToolActivityTrayView: View {
    enum PresentationStyle {
        /// Circular icon badges overlaid on the Watch canvas preview.
        case canvasOverlay
        /// Compact labeled pills shown below the status bar on non-Watch tabs.
        case compactBar
    }

    let indicators: [ToolActivityIndicator]
    let style: PresentationStyle

    var body: some View {
        if !indicators.isEmpty {
            switch style {
            case .canvasOverlay:
                HStack(spacing: 6) {
                    ForEach(indicators) { indicator in
                        ToolActivityBadgeView(indicator: indicator, compact: false)
                            .transition(.scale(scale: 0.75).combined(with: .opacity))
                    }
                }
                .animation(.snappy(duration: 0.22), value: indicators)
                .allowsHitTesting(false)
                .accessibilityElement(children: .contain)
                .accessibilityLabel("Agent activity")

            case .compactBar:
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(indicators) { indicator in
                            ToolActivityBadgeView(indicator: indicator, compact: true)
                                .transition(.scale(scale: 0.85).combined(with: .opacity))
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 5)
                }
                .background(NarratronTheme.surface.opacity(0.72))
                .animation(.snappy(duration: 0.22), value: indicators)
                .accessibilityElement(children: .contain)
                .accessibilityLabel("Agent activity")
            }
        }
    }
}

private struct ToolActivityBadgeView: View {
    let indicator: ToolActivityIndicator
    let compact: Bool

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var isPulsing = false

    private static let darkSlate = Color(red: 15 / 255, green: 23 / 255, blue: 42 / 255)

    var body: some View {
        let activeColor = resolvedAccentColor

        Group {
            if compact {
                HStack(spacing: 5) {
                    iconView(color: activeColor, size: 11)
                    Text(indicator.shortLabel)
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(activeColor)
                        .lineLimit(1)
                }
                .padding(.horizontal, 9)
                .padding(.vertical, 4)
                .background(Self.darkSlate.opacity(0.86), in: Capsule())
                .overlay(
                    Capsule()
                        .stroke(activeColor.opacity(isPulsing ? 0.9 : 0.55), lineWidth: 1)
                )
                .shadow(color: activeColor.opacity(isPulsing ? 0.45 : 0.15), radius: isPulsing ? 6 : 2)
            } else {
                iconView(color: activeColor, size: 15)
                    .frame(width: 34, height: 34)
                    .background(Self.darkSlate.opacity(0.84), in: Circle())
                    .overlay(
                        Circle()
                            .stroke(activeColor.opacity(isPulsing ? 0.95 : 0.65), lineWidth: 1.25)
                    )
                    .shadow(color: activeColor.opacity(isPulsing ? 0.55 : 0.2), radius: isPulsing ? 8 : 3)
                    .scaleEffect(scaleAmount)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(indicator.accessibilityLabel)
        .onAppear {
            startAnimationIfNeeded()
        }
        .onChange(of: reduceMotion) { _, reduced in
            if reduced {
                isPulsing = false
            } else {
                startAnimationIfNeeded()
            }
        }
    }

    @ViewBuilder
    private func iconView(color: Color, size: CGFloat) -> some View {
        Image(systemName: symbolName)
            .font(.system(size: size, weight: .semibold))
            .foregroundStyle(color)
            .rotationEffect(indicator.kind == .dice && !reduceMotion ? .degrees(isPulsing ? 18 : -18) : .zero)
    }

    private func startAnimationIfNeeded() {
        guard !reduceMotion else { return }
        let duration: Double = indicator.kind == .dice ? 0.36 : 0.85
        withAnimation(.easeInOut(duration: duration).repeatForever(autoreverses: true)) {
            isPulsing = true
        }
    }

    private var scaleAmount: CGFloat {
        guard !reduceMotion else { return 1 }
        return isPulsing ? 1.06 : 0.98
    }

    private var symbolName: String {
        switch indicator.kind {
        case .drawing: return "paintbrush.pointed.fill"
        case .writing: return "book.pages.fill"
        case .music: return "music.note"
        case .soundEffect: return "speaker.wave.2.fill"
        case .dice: return "die.face.5.fill"
        case .reference: return "person.crop.rectangle.fill"
        }
    }

    private var resolvedAccentColor: Color {
        switch indicator.kind {
        case .drawing:
            return Color(red: 251 / 255, green: 191 / 255, blue: 36 / 255) // #fbbf24
        case .writing:
            return Color(red: 196 / 255, green: 181 / 255, blue: 253 / 255) // #c4b5fd
        case .music:
            return Color(red: 249 / 255, green: 168 / 255, blue: 212 / 255) // #f9a8d4
        case .soundEffect:
            return Color(red: 45 / 255, green: 212 / 255, blue: 191 / 255) // #2dd4bf
        case .reference:
            return Color(red: 56 / 255, green: 189 / 255, blue: 248 / 255) // #38bdf8
        case .dice:
            guard let tier = indicator.diceTier else { return .white }
            if !reduceMotion && !isPulsing {
                return .white
            }
            switch tier {
            case .low:
                return Color(red: 239 / 255, green: 68 / 255, blue: 68 / 255) // #ef4444
            case .middle:
                return Color(red: 250 / 255, green: 204 / 255, blue: 21 / 255) // #facc15
            case .high:
                return Color(red: 34 / 255, green: 197 / 255, blue: 94 / 255) // #22c55e
            }
        }
    }
}
