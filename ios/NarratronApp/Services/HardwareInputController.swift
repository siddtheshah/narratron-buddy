import Foundation
import GameController

/// Connects external Bluetooth clickers, foot pedals, or game controllers (`GCController`)
/// to Narratron's microphone (PTT / toggle) and scene navigation.
@MainActor
public final class HardwareInputController {
    public var onMicPressed: (() -> Void)?
    public var onMicReleased: (() -> Void)?
    public var onNextScene: (() -> Void)?
    public var onPreviousScene: (() -> Void)?
    public var onGenerateImage: (() -> Void)?

    private nonisolated(unsafe) var connectObserver: NSObjectProtocol?

    public init() {
        connectObserver = NotificationCenter.default.addObserver(
            forName: .GCControllerDidConnect,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            guard let controller = notification.object as? GCController else { return }
            Task { @MainActor in
                self?.bind(controller)
            }
        }
        for controller in GCController.controllers() {
            bind(controller)
        }
    }

    deinit {
        if let connectObserver {
            NotificationCenter.default.removeObserver(connectObserver)
        }
    }

    private func bind(_ controller: GCController) {
        if let gamepad = controller.extendedGamepad {
            gamepad.buttonA.pressedChangedHandler = { [weak self] _, _, pressed in
                Task { @MainActor in
                    if pressed {
                        self?.onMicPressed?()
                    } else {
                        self?.onMicReleased?()
                    }
                }
            }
            gamepad.rightShoulder.pressedChangedHandler = { [weak self] _, _, pressed in
                guard pressed else { return }
                Task { @MainActor in self?.onNextScene?() }
            }
            gamepad.leftShoulder.pressedChangedHandler = { [weak self] _, _, pressed in
                guard pressed else { return }
                Task { @MainActor in self?.onPreviousScene?() }
            }
            gamepad.buttonY.pressedChangedHandler = { [weak self] _, _, pressed in
                guard pressed else { return }
                Task { @MainActor in self?.onGenerateImage?() }
            }
        } else if let micro = controller.microGamepad {
            micro.buttonA.pressedChangedHandler = { [weak self] _, _, pressed in
                Task { @MainActor in
                    if pressed {
                        self?.onMicPressed?()
                    } else {
                        self?.onMicReleased?()
                    }
                }
            }
        }
    }
}
