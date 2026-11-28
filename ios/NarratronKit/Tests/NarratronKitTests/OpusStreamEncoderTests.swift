import AVFoundation
import Foundation
import Testing
@testable import NarratronKit

@Suite("OpusStreamEncoder")
struct OpusStreamEncoderTests {
    @Test("Encodes 48 kHz microphone PCM into 16 kHz raw Opus packets with valid RMS")
    func encodes48kHzInputToOpusPackets() throws {
        let encoder = try OpusStreamEncoder()
        let micFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 1, interleaved: false)!
        // 100ms at 48 kHz = 4800 samples -> 5 Opus frames of 20ms (320 samples @ 16 kHz)
        let buffer = AVAudioPCMBuffer(pcmFormat: micFormat, frameCapacity: 4800)!
        buffer.frameLength = 4800
        let ch = buffer.floatChannelData![0]
        for i in 0..<4800 {
            let t = Double(i) / 48_000.0
            ch[i] = Float(sin(2.0 * Double.pi * 440.0 * t) * 0.5)
        }

        let batch = try encoder.encode(buffer: buffer)
        #expect(batch.packets.count >= 4)
        #expect(batch.rmsLevel > 0.2)
        for packet in batch.packets {
            #expect(packet.count > 10 && packet.count < 256)
        }

        let tail = try encoder.flush()
        #expect(tail.count <= 1)
    }
}
