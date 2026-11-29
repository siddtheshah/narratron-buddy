import SwiftUI

public enum NarratronTheme {
    // Matches frontend/static/css/remote.css palette
    public static let background = Color(red: 16 / 255, green: 20 / 255, blue: 27 / 255) // #10141b
    public static let surface = Color(red: 26 / 255, green: 32 / 255, blue: 44 / 255) // #1a202c
    public static let surfaceElevated = Color(red: 34 / 255, green: 42 / 255, blue: 54 / 255) // #222a36
    public static let border = Color.white.opacity(0.08)
    public static let textPrimary = Color(red: 233 / 255, green: 237 / 255, blue: 245 / 255) // #e9edf5
    public static let textMuted = Color(red: 141 / 255, green: 154 / 255, blue: 175 / 255) // #8d9aaf

    public static let goldAccent = Color(red: 237 / 255, green: 198 / 255, blue: 140 / 255) // #edc68c
    public static let sceneAccent = Color(red: 205 / 255, green: 154 / 255, blue: 255 / 255) // #cd9aff
    public static let musicAccent = Color(red: 69 / 255, green: 224 / 255, blue: 255 / 255) // #45e0ff
    public static let collabAccent = Color(red: 147 / 255, green: 201 / 255, blue: 176 / 255) // #93c9b0
    public static let dangerAccent = Color(red: 239 / 255, green: 112 / 255, blue: 102 / 255)
    public static let brandOrange = Color(red: 251 / 255, green: 146 / 255, blue: 60 / 255)
    public static let brandRose = Color(red: 244 / 255, green: 63 / 255, blue: 94 / 255)

    public static var brandGradient: LinearGradient {
        LinearGradient(colors: [brandOrange, brandRose], startPoint: .leading, endPoint: .trailing)
    }

    public static var backgroundGradient: some View {
        ZStack {
            background
            RadialGradient(
                colors: [Color(red: 190 / 255, green: 140 / 255, blue: 65 / 255).opacity(0.14), .clear],
                center: .topLeading,
                startRadius: 20,
                endRadius: 360
            )
            RadialGradient(
                colors: [Color(red: 83 / 255, green: 103 / 255, blue: 150 / 255).opacity(0.08), .clear],
                center: .trailing,
                startRadius: 20,
                endRadius: 340
            )
        }
        .ignoresSafeArea()
    }
}

struct NarratronCardModifier: ViewModifier {
    var borderColor: Color = NarratronTheme.border
    var padding: CGFloat = 12

    func body(content: Content) -> some View {
        content
            .padding(padding)
            .background(
                LinearGradient(
                    colors: [NarratronTheme.surfaceElevated.opacity(0.82), NarratronTheme.surface.opacity(0.92)],
                    startPoint: .topLeading,
                    endPoint: .bottomTrailing
                )
            )
            .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .stroke(borderColor, lineWidth: 1)
            )
    }
}

extension View {
    func narratronCard(borderColor: Color = NarratronTheme.border, padding: CGFloat = 12) -> some View {
        modifier(NarratronCardModifier(borderColor: borderColor, padding: padding))
    }
}
