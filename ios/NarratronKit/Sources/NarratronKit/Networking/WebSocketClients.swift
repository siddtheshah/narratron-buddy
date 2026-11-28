import Foundation

public enum LiveAgentSocketEvent: Sendable {
    case connected
    case setupComplete
    case insufficientCredits(String)
    case agentFailed
    case disconnected(String?)
}

public final class AgentLiveSocketClient: @unchecked Sendable {
    private let session: URLSession
    private var webSocketTask: URLSessionWebSocketTask?
    private var receiveTask: Task<Void, Never>?
    private var pingTask: Task<Void, Never>?
    private let lock = NSLock()
    private var onEvent: (@Sendable (LiveAgentSocketEvent) -> Void)?

    public init(session: URLSession = .shared) {
        self.session = session
    }

    public var isConnected: Bool {
        lock.lock()
        defer { lock.unlock() }
        return webSocketTask?.state == .running
    }

    public func connect(
        environment: ServerEnvironment,
        theaterID: String,
        bearerToken: String?,
        onEvent: @escaping @Sendable (LiveAgentSocketEvent) -> Void
    ) {
        disconnect()
        let encodedID = theaterID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? theaterID
        let url = environment.webSocketURL(path: "/ws/\(encodedID)/agent")
        var request = URLRequest(url: url)
        request.setValue("native", forHTTPHeaderField: "X-Narratron-Client")
        if let bearerToken, !bearerToken.isEmpty {
            request.setValue("Bearer \(bearerToken)", forHTTPHeaderField: "Authorization")
        }

        let task = session.webSocketTask(with: request)
        lock.lock()
        self.webSocketTask = task
        self.onEvent = onEvent
        lock.unlock()

        task.resume()
        onEvent(.connected)
        startPingLoop(for: task)
        startReceiveLoop(for: task)
    }

    public func sendActivityStart(reason: String = "ios_mic") {
        let payload: [String: Any] = [
            "type": "activity_start",
            "reason": reason,
            "ts": ISO8601DateFormatter().string(from: Date()),
        ]
        sendJSON(payload)
    }

    public func sendActivityEnd(reason: String = "user_stop") {
        let payload: [String: Any] = [
            "type": "activity_end",
            "reason": reason,
            "ts": ISO8601DateFormatter().string(from: Date()),
        ]
        sendJSON(payload)
    }

    public func sendOpusPacket(_ data: Data) {
        lock.lock()
        let task = webSocketTask
        lock.unlock()
        guard let task, task.state == .running else { return }
        task.send(.data(data)) { _ in }
    }

    public func sendImageFrame(jpegData: Data) {
        let payload: [String: Any] = [
            "type": "image",
            "mimeType": "image/jpeg",
            "data": jpegData.base64EncodedString(),
        ]
        sendJSON(payload)
    }

    public func disconnect() {
        lock.lock()
        let task = webSocketTask
        webSocketTask = nil
        let rx = receiveTask
        receiveTask = nil
        let ping = pingTask
        pingTask = nil
        onEvent = nil
        lock.unlock()

        ping?.cancel()
        rx?.cancel()
        task?.cancel(with: .normalClosure, reason: nil)
    }

    private func sendJSON(_ object: [String: Any]) {
        lock.lock()
        let task = webSocketTask
        lock.unlock()
        guard let task, task.state == .running,
              let data = try? JSONSerialization.data(withJSONObject: object),
              let text = String(data: data, encoding: .utf8) else {
            return
        }
        task.send(.string(text)) { _ in }
    }

    private func startPingLoop(for task: URLSessionWebSocketTask) {
        pingTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(5))
                guard !Task.isCancelled else { break }
                let ts = Int(Date().timeIntervalSince1970 * 1000)
                self?.sendJSON(["type": "ping", "ts": ts])
            }
        }
    }

    private func startReceiveLoop(for task: URLSessionWebSocketTask) {
        let decoder = JSONDecoder()
        receiveTask = Task { [weak self] in
            while !Task.isCancelled {
                do {
                    let message = try await task.receive()
                    if case .string(let text) = message,
                       let data = text.data(using: .utf8),
                       let event = try? decoder.decode(AgentSocketEvent.self, from: data) {
                        self?.handleDecodedEvent(event)
                    }
                } catch {
                    self?.emitIfCurrent(task: task, event: .disconnected(error.localizedDescription))
                    break
                }
            }
        }
    }

    private func handleDecodedEvent(_ event: AgentSocketEvent) {
        lock.lock()
        let handler = onEvent
        lock.unlock()
        if event.setupComplete == true {
            handler?(.setupComplete)
        } else if event.type == "insufficient_credits" {
            handler?(.insufficientCredits(event.detail ?? "The theater owner has insufficient credits."))
        } else if event.type == "agent_failed" {
            handler?(.agentFailed)
        }
    }

    private func emitIfCurrent(task: URLSessionWebSocketTask, event: LiveAgentSocketEvent) {
        lock.lock()
        let isCurrent = (webSocketTask === task)
        let handler = isCurrent ? onEvent : nil
        if isCurrent {
            webSocketTask = nil
            pingTask?.cancel()
            pingTask = nil
        }
        lock.unlock()
        handler?(event)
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
        task.resume()

        struct StatusMsg: Decodable {
            let type: String
            let message: String?
        }

        let decoder = JSONDecoder()
        receiveTask = Task { [weak self] in
            while !Task.isCancelled {
                do {
                    let message = try await task.receive()
                    switch message {
                    case .data(let mp4Data):
                        onEvent(.finished(mp4Data))
                        self?.cancel()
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
                            self?.cancel()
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
                    self?.cancel()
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
        lock.lock()
        let task = wsTask
        wsTask = nil
        let rx = receiveTask
        receiveTask = nil
        lock.unlock()
        rx?.cancel()
        task?.cancel(with: .normalClosure, reason: nil)
    }
}
