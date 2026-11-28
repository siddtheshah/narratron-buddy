import ActivityKit
import AppIntents
import NarratronKit
import SwiftUI
import WidgetKit

@main
struct NarratronWidgetsBundle: WidgetBundle {
    var body: some Widget {
        NarratronVoiceLiveActivity()
        if #available(iOS 18.0, *) {
            NarratronMicControlWidget()
        }
    }
}

struct NarratronVoiceLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: NarratronVoiceAttributes.self) { context in
            HStack(spacing: 12) {
                Image(systemName: context.state.isListening ? "mic.fill" : "mic.slash.fill")
                    .font(.title2.weight(.semibold))
                    .foregroundStyle(context.state.isListening ? .red : .mint)

                VStack(alignment: .leading, spacing: 2) {
                    Text(context.attributes.theaterName)
                        .font(.subheadline.bold())
                        .lineLimit(1)
                    Text(context.state.statusText)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                Spacer()

                Button(intent: ToggleNarratronMicIntent()) {
                    Image(systemName: context.state.isListening ? "mic.slash.fill" : "mic.fill")
                        .font(.subheadline.bold())
                        .padding(10)
                }
                .buttonStyle(.borderedProminent)
                .tint(context.state.isListening ? .red : .mint)

                Button(intent: EndVoiceSessionIntent()) {
                    Image(systemName: "xmark")
                        .font(.caption.bold())
                        .padding(10)
                }
                .buttonStyle(.bordered)
            }
            .padding(14)
            .activityBackgroundTint(Color(red: 16 / 255, green: 20 / 255, blue: 27 / 255))
            .activitySystemActionForegroundColor(.white)
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Label(
                        context.state.isListening ? "Live" : "Muted",
                        systemImage: context.state.isListening ? "mic.fill" : "mic.slash.fill"
                    )
                    .font(.caption.bold())
                    .foregroundStyle(context.state.isListening ? .red : .mint)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Text(context.attributes.theaterName)
                        .font(.caption.weight(.semibold))
                        .lineLimit(1)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    HStack(spacing: 12) {
                        Button(intent: ToggleNarratronMicIntent()) {
                            Label(
                                context.state.isListening ? "Mute Mic" : "Speak",
                                systemImage: context.state.isListening ? "mic.slash.fill" : "mic.fill"
                            )
                            .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(context.state.isListening ? .red : .mint)

                        Button(intent: EndVoiceSessionIntent()) {
                            Label("End", systemImage: "phone.down.fill")
                        }
                        .buttonStyle(.bordered)
                    }
                    .padding(.top, 4)
                }
            } compactLeading: {
                Image(systemName: context.state.isListening ? "mic.fill" : "mic.slash.fill")
                    .foregroundStyle(context.state.isListening ? .red : .mint)
            } compactTrailing: {
                Text(context.state.isListening ? "LIVE" : "MUTE")
                    .font(.caption2.bold())
                    .foregroundStyle(context.state.isListening ? .red : .secondary)
            } minimal: {
                Image(systemName: context.state.isListening ? "mic.fill" : "mic.slash.fill")
                    .foregroundStyle(context.state.isListening ? .red : .mint)
            }
        }
    }
}

@available(iOS 18.0, *)
struct NarratronMicControlWidget: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "app.narratron.mobile.control.mic") {
            ControlWidgetButton(action: ToggleNarratronMicIntent()) {
                Label("Narratron Mic", systemImage: "mic.fill")
            }
        }
        .displayName("Narratron Microphone")
        .description("Toggle live Narratron microphone from Control Center or the Lock Screen.")
    }
}
