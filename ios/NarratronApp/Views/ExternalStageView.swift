import NarratronKit
import SwiftUI

/// Presents the live web stage on the TV while the iPhone remains the remote.
struct ExternalStageView: View {
    let manager: ExternalDisplayManager

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()

            if let url = manager.stageURL {
                AuthenticatedWebView(
                    url: url,
                    bearerToken: manager.activeBearerToken,
                    serverOrigin: manager.activeEnvironment.baseURL,
                    isInteractive: false
                )
                .ignoresSafeArea()
            } else {
                VStack(spacing: 16) {
                    Image(systemName: "sparkles.tv")
                        .font(.system(size: 72))
                        .foregroundStyle(NarratronTheme.brandGradient)
                    Text("Narratron Theater Stage")
                        .font(.largeTitle.bold())
                        .foregroundStyle(.white)
                    Text("Open a theater on your iPhone to project the live canvas here.")
                        .font(.title3)
                        .foregroundStyle(NarratronTheme.textMuted)
                }
            }
        }
    }
}
