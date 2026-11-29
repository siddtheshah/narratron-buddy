import Foundation

/// Compile-time and injectable feature flags for Narratron iOS releases.
public struct NarratronFeatureFlags: Equatable, Sendable {
    /// Hosted interactive game panels (`Watch -> Game` WKWebView) are disabled in iOS 1.0
    /// to avoid App Store Review Guideline 4.7 exposure while keeping web game panels intact.
    public static let hostedGamePanelsEnabled: Bool = false

    public static let `default` = NarratronFeatureFlags()

    public var hostedGamePanelsEnabled: Bool

    public init(hostedGamePanelsEnabled: Bool = Self.hostedGamePanelsEnabled) {
        self.hostedGamePanelsEnabled = hostedGamePanelsEnabled
    }
}
