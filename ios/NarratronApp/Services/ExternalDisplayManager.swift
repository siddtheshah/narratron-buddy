import Foundation
import NarratronKit
import Observation
import SwiftUI
import UIKit

/// Coordinates Second-Screen Theater Mode whenever an external display is attached via
/// AirPlay Screen Mirroring or USB-C/Lightning HDMI. The TV/projector receives a dedicated
/// Narratron stage while the iPhone stays on the private Remote controller.
@MainActor
@Observable
public final class ExternalDisplayManager {
    public static let shared = ExternalDisplayManager()

    public private(set) var isExternalDisplayConnected: Bool = false
    public private(set) var stageURL: URL?
    public private(set) var activeEnvironment: ServerEnvironment = .production
    public private(set) var activeBearerToken: String?

    public var isPresentingStage: Bool {
        isExternalDisplayConnected && stageURL != nil
    }

    private var externalWindow: UIWindow?

    private init() {}

    public func attach(windowScene: UIWindowScene) {
        let window = UIWindow(windowScene: windowScene)
        let hosting = UIHostingController(rootView: ExternalStageView(manager: self))
        hosting.view.backgroundColor = .black
        window.rootViewController = hosting
        window.isHidden = false
        self.externalWindow = window
        self.isExternalDisplayConnected = true
    }

    public func detach(windowScene: UIWindowScene) {
        guard externalWindow?.windowScene === windowScene else { return }
        externalWindow?.isHidden = true
        externalWindow?.rootViewController = nil
        externalWindow = nil
        isExternalDisplayConnected = false
    }

    public func updateStage(
        theaterID: String,
        environment: ServerEnvironment,
        bearerToken: String?,
        joinKey: String
    ) {
        var query = [
            URLQueryItem(name: "theater_id", value: theaterID),
            URLQueryItem(name: "tv", value: "1"),
        ]
        if !joinKey.isEmpty {
            query.append(URLQueryItem(name: "join_key", value: joinKey))
        }
        activeEnvironment = environment
        activeBearerToken = bearerToken
        stageURL = environment.apiURL(path: "/obs", queryItems: query)
    }

    public func clearStage() {
        stageURL = nil
        activeBearerToken = nil
    }
}
