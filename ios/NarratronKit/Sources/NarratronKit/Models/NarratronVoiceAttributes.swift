import Foundation

#if canImport(ActivityKit) && os(iOS)
import ActivityKit

public struct NarratronVoiceAttributes: ActivityAttributes {
    public struct ContentState: Codable, Hashable, Sendable {
        public var isListening: Bool
        public var isAgentRunning: Bool
        public var statusText: String
        public var activeRoute: String

        public init(
            isListening: Bool,
            isAgentRunning: Bool,
            statusText: String,
            activeRoute: String
        ) {
            self.isListening = isListening
            self.isAgentRunning = isAgentRunning
            self.statusText = statusText
            self.activeRoute = activeRoute
        }
    }

    public var theaterID: String
    public var theaterName: String

    public init(theaterID: String, theaterName: String) {
        self.theaterID = theaterID
        self.theaterName = theaterName
    }
}
#endif
