import Foundation

public enum LiveAgentSocketEvent: Sendable {
    case setupComplete
    case insufficientCredits(String)
    case agentFailed
    case disconnected(String?)
}

@MainActor
public final class AgentLiveSocketClient {
    private let session: URLSession
    private var webSocketTask: URLSessionWebSocketTask?
    private var outbound: AsyncStream<URLSessionWebSocketTask.Message>.Continuation?
    private var receiveTask: Task<Void, Never>?
    private var sendTask: Task<Void, Never>?
    private var pingTask: Task<Void, Never>?
    private var onEvent: ((LiveAgentSocketEvent) -> Void)?
    public private(set) var isConnected = false

    public init(session: URLSession = .shared) {
        self.session = session
    }

    public func connect(
        environment: ServerEnvironment,
        theaterID: String,
        bearerToken: String?,
        onEvent: @escaping (LiveAgentSocketEvent) -> Void
    ) {
        disconnect()
        let url = environment.webSocketURL(path: "/ws/\(theaterID)/agent")
        var request = URLRequest(url: url)
        request.timeoutInterval = 12
        for (key, value) in environment.requestHeaders(for: environment.baseURL, bearerToken: bearerToken) {
            request.setValue(value, forHTTPHeaderField: key)
        }

        let task = session.webSocketTask(with: request)
        let (messages, continuation) = AsyncStream.makeStream(
            of: URLSessionWebSocketTask.Message.self,
            bufferingPolicy: .bufferingOldest(250)
        )
        webSocketTask = task
        outbound = continuation
        self.onEvent = onEvent
        task.resume()
        startSending(messages, on: task)

        let decoder = JSONDecoder()
        receiveTask = Task { [weak self] in
            do {
                while !Task.isCancelled {
                    let message = try await task.receive()
                    guard let self, self.webSocketTask === task else { return }
                    guard case .string(let text) = message,
                          let event = try? decoder.decode(AgentSocketEvent.self, from: Data(text.utf8)) else { continue }
                    if event.setupComplete == true {
                        self.isConnected = true
                        self.onEvent?(.setupComplete)
                    } else if event.type == "insufficient_credits" {
                        self.onEvent?(.insufficientCredits(event.detail ?? "The theater owner has insufficient credits."))
                    } else if event.type == "agent_failed" {
                        self.onEvent?(.agentFailed)
                    }
                }
            } catch {
                self?.failIfCurrent(task, detail: error.localizedDescription)
            }
        }
    }

    public func sendActivityStart(reason: String = "ios_mic") {
        sendActivity(type: "activity_start", reason: reason)
    }

    public func sendActivityEnd(reason: String = "user_stop") {
        sendActivity(type: "activity_end", reason: reason)
    }

    public func sendOpusPacket(_ data: Data) {
        enqueue(.data(data))
    }

    public func sendImageFrame(jpegData: Data) {
        sendJSON(["type": "image", "mimeType": "image/jpeg", "data": jpegData.base64EncodedString()])
    }

    public func disconnect(finishSending: Bool = false) {
        let task = webSocketTask
        let sender = sendTask
        let receiver = receiveTask
        webSocketTask = nil
        sendTask = nil
        isConnected = false
        onEvent = nil
        pingTask?.cancel()
        pingTask = nil
        receiveTask = nil
        outbound?.finish()
        outbound = nil

        if !finishSending || sender == nil {
            sender?.cancel()
            receiver?.cancel()
            task?.cancel(with: .normalClosure, reason: nil)
        }
    }

    private func startSending(
        _ messages: AsyncStream<URLSessionWebSocketTask.Message>,
        on task: URLSessionWebSocketTask
    ) {
        sendTask = Task { [weak self] in
            defer { task.cancel(with: .normalClosure, reason: nil) }
            do {
                for await message in messages {
                    try await task.send(message)
                }
            } catch {
                self?.failIfCurrent(task, detail: error.localizedDescription)
            }
        }
        pingTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(5))
                guard !Task.isCancelled, let self, self.webSocketTask === task else { return }
                self.sendJSON(["type": "ping", "ts": Int(Date().timeIntervalSince1970 * 1000)])
            }
        }
    }

    private func sendActivity(type: String, reason: String) {
        sendJSON(["type": type, "reason": reason, "ts": ISO8601DateFormatter().string(from: Date())])
    }

    private func sendJSON(_ payload: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: payload) else { return }
        enqueue(.string(String(decoding: data, as: UTF8.self)))
    }

    private func enqueue(_ message: URLSessionWebSocketTask.Message) {
        if case .dropped = outbound?.yield(message), let task = webSocketTask {
            let detail = "The connection is too slow to stream live audio."
            Task { [weak self] in self?.failIfCurrent(task, detail: detail) }
        }
    }

    private func failIfCurrent(_ task: URLSessionWebSocketTask, detail: String) {
        guard webSocketTask === task else { return }
        let handler = onEvent
        disconnect()
        handler?(.disconnected(detail))
    }
}

public final class TheaterWebSocketStream<Event: Decodable & Sendable>: @unchecked Sendable {
    private let session: URLSession
    private var task: URLSessionWebSocketTask?
    private var loopTask: Task<Void, Never>?
    private let lock = NSLock()

    public init(session: URLSession = .shared) {
        self.session = session
    }

    public func connect(
        url: URL,
        bearerToken: String?,
        onEvent: @escaping @Sendable (Event) -> Void,
        onClose: @escaping @Sendable () -> Void
    ) {
        disconnect()
        var request = URLRequest(url: url)
        request.setValue("native", forHTTPHeaderField: "X-Narratron-Client")
        if let bearerToken, !bearerToken.isEmpty {
            request.setValue("Bearer \(bearerToken)", forHTTPHeaderField: "Authorization")
        }

        let wsTask = session.webSocketTask(with: request)
        lock.lock()
        self.task = wsTask
        lock.unlock()
        wsTask.resume()

        let decoder = JSONDecoder()
        loopTask = Task { [weak self] in
            while !Task.isCancelled {
                do {
                    let message = try await wsTask.receive()
                    guard !Task.isCancelled else { return }
                    if case .string(let text) = message,
                       let data = text.data(using: .utf8),
                       let decoded = try? decoder.decode(Event.self, from: data) {
                        onEvent(decoded)
                    }
                } catch {
                    self?.clearIfCurrent(wsTask)
                    if !Task.isCancelled {
                        onClose()
                    }
                    break
                }
            }
        }
    }

    public func disconnect() {
        lock.lock()
        let current = task
        task = nil
        let loop = loopTask
        loopTask = nil
        lock.unlock()
        loop?.cancel()
        current?.cancel(with: .normalClosure, reason: nil)
    }

    private func clearIfCurrent(_ wsTask: URLSessionWebSocketTask) {
        lock.lock()
        if task === wsTask {
            task = nil
        }
        lock.unlock()
    }
}

public enum ClipRecordingEvent: Sendable {
    case recording
    case processing
    case finished(Data)
    case error(String)
}

public final class ClipRecordingSocketClient: @unchecked Sendable {
    private let session: URLSession
    private var wsTask: URLSessionWebSocketTask?
    private var receiveTask: Task<Void, Never>?
    private let lock = NSLock()

    public init(session: URLSession = .shared) {
        self.session = session
    }

    public func start(
        environment: ServerEnvironment,
        theaterID: String,
        bearerToken: String?,
        onEvent: @escaping @Sendable (ClipRecordingEvent) -> Void
    ) {
        cancel()
        let url = environment.webSocketURL(
            path: "/ws/clip-recording",
            queryItems: [URLQueryItem(name: "theater_id", value: theaterID)]
        )
        var request = URLRequest(url: url)
        request.setValue("native", forHTTPHeaderField: "X-Narratron-Client")
        if let bearerToken, !bearerToken.isEmpty {
            request.setValue("Bearer \(bearerToken)", forHTTPHeaderField: "Authorization")
        }

        let task = session.webSocketTask(with: request)
        lock.lock()
        wsTask = task
        lock.unlock()
        // The server sends the entire 30-second MP4 as a single WebSocket message.
        task.maximumMessageSize = 16 * 1024 * 1024
        task.resume()

        struct StatusMsg: Decodable {
            let type: String
            let message: String?
        }

        let decoder = JSONDecoder()
        receiveTask = Task { [weak self] in
            defer { self?.cancel(ifCurrent: task) }
            while !Task.isCancelled {
                do {
                    let message = try await task.receive()
                    guard !Task.isCancelled else { return }
                    switch message {
                    case .data(let mp4Data):
                        onEvent(.finished(mp4Data))
                        return
                    case .string(let text):
                        guard let data = text.data(using: .utf8),
                              let parsed = try? decoder.decode(StatusMsg.self, from: data) else { continue }
                        switch parsed.type {
                        case "recording":
                            onEvent(.recording)
                        case "processing":
                            onEvent(.processing)
                        case "error":
                            onEvent(.error(parsed.message ?? "Clip recording failed."))
                            return
                        default:
                            break
                        }
                    @unknown default:
                        break
                    }
                } catch {
                    if !Task.isCancelled {
                        onEvent(.error("Recording connection lost. Try again."))
                    }
                    return
                }
            }
        }
    }

    public func stop() {
        lock.lock()
        let task = wsTask
        lock.unlock()
        task?.send(.string("stop")) { _ in }
    }

    public func cancel() {
        cancel(ifCurrent: nil)
    }

    private func cancel(ifCurrent expectedTask: URLSessionWebSocketTask?) {
        lock.lock()
        if let expectedTask, wsTask !== expectedTask {
            lock.unlock()
            return
        }
        let task = wsTask
        wsTask = nil
        let rx = receiveTask
        receiveTask = nil
        lock.unlock()
        rx?.cancel()
        task?.cancel(with: .normalClosure, reason: nil)
    }
}
