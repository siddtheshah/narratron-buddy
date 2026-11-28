import AVFoundation
import Foundation

public enum OpusEncoderError: Error, LocalizedError {
    case formatCreationFailed
    case converterCreationFailed
    case encodingFailed(String)

    public var errorDescription: String? {
        switch self {
        case .formatCreationFailed:
            return "Could not initialize 16 kHz Opus audio format."
        case .converterCreationFailed:
            return "Could not initialize CoreAudio Opus converter."
        case .encodingFailed(let message):
            return "Opus encoding error: \(message)"
        }
    }
}

/// Resamples incoming microphone PCM buffers to 16 kHz mono and encodes 20ms (320-sample)
/// raw Opus packets compatible with Narratron's backend `LiveAudioDecoder`.
public final class OpusStreamEncoder: @unchecked Sendable {
    public static let sampleRate: Double = 16_000
    public static let frameSamples: Int = 320 // 20ms at 16 kHz
    public static let bitRate: Int = 24_000

    private let pcmFormat: AVAudioFormat
    private let opusFormat: AVAudioFormat
    private let opusConverter: AVAudioConverter
    private var resampler: AVAudioConverter?
    private var resamplerInputFormat: AVAudioFormat?
    private var pendingSamples: [Float] = []
    private let lock = NSLock()

    public init(bitRate: Int = OpusStreamEncoder.bitRate) throws {
        guard let pcm = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: Self.sampleRate,
            channels: 1,
            interleaved: false
        ) else {
            throw OpusEncoderError.formatCreationFailed
        }

        var asbd = AudioStreamBasicDescription(
            mSampleRate: Self.sampleRate,
            mFormatID: kAudioFormatOpus,
            mFormatFlags: 0,
            mBytesPerPacket: 0,
            mFramesPerPacket: UInt32(Self.frameSamples),
            mBytesPerFrame: 0,
            mChannelsPerFrame: 1,
            mBitsPerChannel: 0,
            mReserved: 0
        )
        guard let opus = AVAudioFormat(streamDescription: &asbd) else {
            throw OpusEncoderError.formatCreationFailed
        }
        guard let converter = AVAudioConverter(from: pcm, to: opus) else {
            throw OpusEncoderError.converterCreationFailed
        }
        converter.bitRate = bitRate

        self.pcmFormat = pcm
        self.opusFormat = opus
        self.opusConverter = converter
    }

    public struct EncodedBatch: Sendable {
        public let packets: [Data]
        public let rmsLevel: Float

        public init(packets: [Data], rmsLevel: Float) {
            self.packets = packets
            self.rmsLevel = rmsLevel
        }
    }

    public func encode(buffer: AVAudioPCMBuffer) throws -> EncodedBatch {
        lock.lock()
        defer { lock.unlock() }

        let mono16k = try convertToMono16k(buffer)
        guard let channelData = mono16k.floatChannelData?[0], mono16k.frameLength > 0 else {
            return EncodedBatch(packets: [], rmsLevel: 0)
        }

        let count = Int(mono16k.frameLength)
        var sumSquares: Float = 0
        pendingSamples.reserveCapacity(pendingSamples.count + count)
        for i in 0..<count {
            let s = channelData[i]
            sumSquares += s * s
            pendingSamples.append(s)
        }
        let rms = sqrt(sumSquares / Float(count))

        var packets: [Data] = []
        while pendingSamples.count >= Self.frameSamples {
            let chunk = Array(pendingSamples.prefix(Self.frameSamples))
            pendingSamples.removeFirst(Self.frameSamples)
            if let packet = try encodeFrame(chunk) {
                packets.append(packet)
            }
        }
        return EncodedBatch(packets: packets, rmsLevel: rms)
    }

    public func flush() throws -> [Data] {
        lock.lock()
        defer { lock.unlock() }

        guard !pendingSamples.isEmpty else { return [] }
        var padded = pendingSamples
        if padded.count < Self.frameSamples {
            padded.append(contentsOf: repeatElement(Float(0), count: Self.frameSamples - padded.count))
        }
        pendingSamples.removeAll(keepingCapacity: true)
        if let packet = try encodeFrame(Array(padded.prefix(Self.frameSamples))) {
            return [packet]
        }
        return []
    }

    public func reset() {
        lock.lock()
        defer { lock.unlock() }
        pendingSamples.removeAll(keepingCapacity: true)
        opusConverter.reset()
        resampler?.reset()
    }

    private func convertToMono16k(_ buffer: AVAudioPCMBuffer) throws -> AVAudioPCMBuffer {
        if buffer.format.sampleRate == Self.sampleRate
            && buffer.format.channelCount == 1
            && buffer.format.commonFormat == .pcmFormatFloat32
            && !buffer.format.isInterleaved {
            return buffer
        }

        if resampler == nil || resamplerInputFormat != buffer.format {
            guard let newResampler = AVAudioConverter(from: buffer.format, to: pcmFormat) else {
                throw OpusEncoderError.converterCreationFailed
            }
            resampler = newResampler
            resamplerInputFormat = buffer.format
        }

        guard let resampler else {
            throw OpusEncoderError.converterCreationFailed
        }

        let ratio = Self.sampleRate / max(buffer.format.sampleRate, 1)
        let capacity = AVAudioFrameCount(ceil(Double(buffer.frameLength) * ratio)) + 32
        guard let output = AVAudioPCMBuffer(pcmFormat: pcmFormat, frameCapacity: capacity) else {
            throw OpusEncoderError.formatCreationFailed
        }

        var provided = false
        var err: NSError?
        let status = resampler.convert(to: output, error: &err) { _, outStatus in
            if provided {
                outStatus.pointee = .noDataNow
                return nil
            }
            provided = true
            outStatus.pointee = .haveData
            return buffer
        }
        if let err {
            throw OpusEncoderError.encodingFailed(err.localizedDescription)
        }
        if status == .error {
            throw OpusEncoderError.encodingFailed("PCM resampling failed.")
        }
        return output
    }

    private func encodeFrame(_ samples: [Float]) throws -> Data? {
        guard let pcm = AVAudioPCMBuffer(pcmFormat: pcmFormat, frameCapacity: AVAudioFrameCount(Self.frameSamples)) else {
            throw OpusEncoderError.formatCreationFailed
        }
        pcm.frameLength = AVAudioFrameCount(Self.frameSamples)
        if let dst = pcm.floatChannelData?[0] {
            samples.withUnsafeBufferPointer { src in
                if let base = src.baseAddress {
                    dst.update(from: base, count: Self.frameSamples)
                }
            }
        }

        let compressed = AVAudioCompressedBuffer(
            format: opusFormat,
            packetCapacity: 1,
            maximumPacketSize: 1024
        )
        var provided = false
        var err: NSError?
        let status = opusConverter.convert(to: compressed, error: &err) { _, outStatus in
            if provided {
                outStatus.pointee = .noDataNow
                return nil
            }
            provided = true
            outStatus.pointee = .haveData
            return pcm
        }
        if let err {
            throw OpusEncoderError.encodingFailed(err.localizedDescription)
        }
        guard status == .haveData, compressed.packetCount > 0, compressed.byteLength > 0 else {
            return nil
        }
        return Data(bytes: compressed.data, count: Int(compressed.byteLength))
    }
}
