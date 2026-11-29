import Foundation
import NarratronKit
import Observation
import SwiftUI
import UIKit

public enum ExternalStageDisplayMode: String, CaseIterable, Identifiable, Sendable {
    case nativeCleanStage = "Native Clean Stage"
    case fullOBSStage = "Full OBS Stage (Doodles & Effects)"

    public var id: String { rawValue }
}

/// Coordinates Second-Screen Theater Mode whenever an external display is attached via
/// AirPlay Screen Mirroring or USB-C/Lightning HDMI. The TV/projector receives a dedicated
/// clean 16:9 Narratron stage while the iPhone stays on the private Remote controller.
@MainActor
@Observable
public final class ExternalDisplayManager {
    public static let shared = ExternalDisplayManager()

    public private(set) var isExternalDisplayConnected: Bool = false
    public var displayMode: ExternalStageDisplayMode = .nativeCleanStage

    public var activeTheaterID: String?
    public var activeEnvironment: ServerEnvironment = .production
    public var activeBearerToken: String?
    public var activeJoinKey: String = ""
    public var previewImageURL: URL?
    public var stageLatest: StageLatestState?
    public var agentThought: RemoteAgentThought?
    public var isAgentRunning: Bool = false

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
        if externalWindow?.windowScene === windowScene {
            externalWindow?.isHidden = true
            externalWindow = nil
        }
        isExternalDisplayConnected = false
    }

    public func updateStage(
        theaterID: String,
        environment: ServerEnvironment,
        bearerToken: String?,
        joinKey: String,
        status: RemoteStatus?,
        latest: StageLatestState?
    ) {
        self.activeTheaterID = theaterID
        self.activeEnvironment = environment
        self.activeBearerToken = bearerToken
        self.activeJoinKey = joinKey
        self.previewImageURL = environment.resolveMediaURL(latest?.latest ?? status?.previewURL)
        self.stageLatest = latest
        self.agentThought = status?.agentThought
        self.isAgentRunning = status?.agentRunning ?? false
    }

    public func clearStage() {
        activeTheaterID = nil
        activeBearerToken = nil
        activeJoinKey = ""
        previewImageURL = nil
        stageLatest = nil
        agentThought = nil
        isAgentRunning = false
    }
}
