import AVFoundation
import Foundation
import Testing
@testable import NarratronKit

@Suite("OpusStreamEncoder")
struct OpusStreamEncoderTests {
    @Test("Encodes 48 kHz microphone PCM into 16 kHz mono raw Opus packets with valid RMS")
    func encodes48kHzInputToOpusPackets() throws {
        #expect(OpusStreamEncoder.isSystemOpusEncoderAvailable)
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
            // RFC 6716 TOC byte: bit 2 (0x04) is stereo flag; must be mono (0).
            #expect((packet[0] & 0x04) == 0)
        }

        let tail = try encoder.flush()
        #expect(tail.count <= 1)

        encoder.reset()
        let secondBatch = try encoder.encode(buffer: buffer)
        #expect(secondBatch.packets.count >= 4)
    }

    @Test("Downmixes 48 kHz stereo input and handles direct 16 kHz mono input")
    func encodesStereoAndDirect16kHzInput() throws {
        let encoder = try OpusStreamEncoder()

        let stereoFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 2, interleaved: false)!
        let stereoBuffer = AVAudioPCMBuffer(pcmFormat: stereoFormat, frameCapacity: 4800)!
        stereoBuffer.frameLength = 4800
        for i in 0..<4800 {
            let sample = Float(sin(2.0 * Double.pi * 440.0 * Double(i) / 48_000.0) * 0.4)
            stereoBuffer.floatChannelData![0][i] = sample
            stereoBuffer.floatChannelData![1][i] = sample
        }
        let stereoBatch = try encoder.encode(buffer: stereoBuffer)
        #expect(stereoBatch.packets.count >= 4)
        #expect(stereoBatch.rmsLevel > 0.15)
        for packet in stereoBatch.packets {
            #expect((packet[0] & 0x04) == 0)
        }

        encoder.reset()

        let directFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false)!
        let directBuffer = AVAudioPCMBuffer(pcmFormat: directFormat, frameCapacity: 1600)!
        directBuffer.frameLength = 1600
        for i in 0..<1600 {
            directBuffer.floatChannelData![0][i] = Float(sin(2.0 * Double.pi * 440.0 * Double(i) / 16_000.0) * 0.5)
        }
        let directBatch = try encoder.encode(buffer: directBuffer)
        #expect(directBatch.packets.count == 5)
        #expect(directBatch.rmsLevel > 0.3)

        let emptyBuffer = AVAudioPCMBuffer(pcmFormat: directFormat, frameCapacity: 320)!
        emptyBuffer.frameLength = 0
        let emptyBatch = try encoder.encode(buffer: emptyBuffer)
        #expect(emptyBatch.packets.isEmpty)
        #expect(emptyBatch.rmsLevel == 0)
    }
}
