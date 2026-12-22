import AudioToolbox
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
    private let opusInputFormat: AVAudioFormat
    private let opusFormat: AVAudioFormat
    private let opusConverter: AVAudioConverter
    private let maxCompressedPacketSize: Int
    private let encodePCMBuffer: AVAudioPCMBuffer
    private let encodeCompressedBuffer: AVAudioCompressedBuffer
    private var resampler: AVAudioConverter?
    private var resamplerInputFormat: AVAudioFormat?
    private var resampledBuffer: AVAudioPCMBuffer?
    private var pendingSamples: [Float] = []
    private var pendingReadIndex: Int = 0
    private let lock = NSLock()

    /// Reports whether CoreAudio exposes an Opus encoder component in the current process.
    public static var isSystemOpusEncoderAvailable: Bool {
        var desc = AudioComponentDescription(
            componentType: kAudioEncoderComponentType,
            componentSubType: kAudioFormatOpus,
            componentManufacturer: 0,
            componentFlags: 0,
            componentFlagsMask: 0
        )
        return AudioComponentFindNext(nil, &desc) != nil
    }

    public init(bitRate: Int = OpusStreamEncoder.bitRate) throws {
        let monoLayout = AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_Mono)
        guard let pcm = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: Self.sampleRate,
            channels: 1,
            interleaved: false
        ) else {
            throw OpusEncoderError.formatCreationFailed
        }

        let (resolvedInput, resolvedOpus, converter) = try Self.makeOpusConverter(
            preferredFloatPCM: pcm,
            monoLayout: monoLayout,
            bitRate: bitRate
        )

        let maxPacketSize = max(1024, converter.maximumOutputPacketSize)
        guard let encodePCM = AVAudioPCMBuffer(
            pcmFormat: resolvedInput,
            frameCapacity: AVAudioFrameCount(Self.frameSamples)
        ) else {
            throw OpusEncoderError.formatCreationFailed
        }

        self.pcmFormat = pcm
        self.opusInputFormat = resolvedInput
        self.opusFormat = resolvedOpus
        self.opusConverter = converter
        self.maxCompressedPacketSize = maxPacketSize
        self.encodePCMBuffer = encodePCM
        self.encodeCompressedBuffer = AVAudioCompressedBuffer(
            format: resolvedOpus,
            packetCapacity: 1,
            maximumPacketSize: maxPacketSize
        )
    }

    private static func makeOpusFormat(
        framesPerPacket: UInt32,
        channelLayout: AVAudioChannelLayout?
    ) -> AVAudioFormat? {
        var asbd = AudioStreamBasicDescription(
            mSampleRate: Self.sampleRate,
            mFormatID: kAudioFormatOpus,
            mFormatFlags: 0,
            mBytesPerPacket: 0,
            mFramesPerPacket: framesPerPacket,
            mBytesPerFrame: 0,
            mChannelsPerFrame: 1,
            mBitsPerChannel: 0,
            mReserved: 0
        )
        if let channelLayout {
            return AVAudioFormat(streamDescription: &asbd, channelLayout: channelLayout)
        }
        return AVAudioFormat(streamDescription: &asbd)
    }

    private static func makeOpusConverter(
        preferredFloatPCM: AVAudioFormat,
        monoLayout: AVAudioChannelLayout?,
        bitRate: Int
    ) throws -> (AVAudioFormat, AVAudioFormat, AVAudioConverter) {
        let floatPCMWithLayout: AVAudioFormat? = monoLayout.map {
            AVAudioFormat(
                commonFormat: .pcmFormatFloat32,
                sampleRate: Self.sampleRate,
                interleaved: false,
                channelLayout: $0
            )
        }
        let int16PCM = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: Self.sampleRate,
            channels: 1,
            interleaved: true
        )

        var candidates: [(AVAudioFormat, AVAudioFormat)] = []
        if let floatPCMWithLayout, let opus320Layout = makeOpusFormat(framesPerPacket: UInt32(Self.frameSamples), channelLayout: monoLayout) {
            candidates.append((floatPCMWithLayout, opus320Layout))
        }
        if let opus320 = makeOpusFormat(framesPerPacket: UInt32(Self.frameSamples), channelLayout: nil) {
            candidates.append((preferredFloatPCM, opus320))
        }
        if let opusAuto = makeOpusFormat(framesPerPacket: 0, channelLayout: monoLayout) {
            candidates.append((floatPCMWithLayout ?? preferredFloatPCM, opusAuto))
        }
        if let int16PCM, let opus320 = makeOpusFormat(framesPerPacket: UInt32(Self.frameSamples), channelLayout: nil) {
            candidates.append((int16PCM, opus320))
        }
        if let int16PCM, let opusAuto = makeOpusFormat(framesPerPacket: 0, channelLayout: nil) {
            candidates.append((int16PCM, opusAuto))
        }

        guard !candidates.isEmpty else {
            throw OpusEncoderError.formatCreationFailed
        }

        for (inputFormat, outputFormat) in candidates {
            if let converter = AVAudioConverter(from: inputFormat, to: outputFormat) {
                converter.bitRate = bitRate
                return (inputFormat, outputFormat, converter)
            }
        }
        throw OpusEncoderError.converterCreationFailed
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

        guard buffer.frameLength > 0 else {
            return EncodedBatch(packets: [], rmsLevel: 0)
        }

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
        let availableFrames = (pendingSamples.count - pendingReadIndex) / Self.frameSamples
        if availableFrames > 0 {
            packets.reserveCapacity(availableFrames)
        }
        while pendingSamples.count - pendingReadIndex >= Self.frameSamples {
            let end = pendingReadIndex + Self.frameSamples
            let slice = pendingSamples[pendingReadIndex..<end]
            pendingReadIndex = end
            if let packet = try encodeFrame(slice) {
                packets.append(packet)
            }
        }
        compactPendingSamplesIfNeeded()
        return EncodedBatch(packets: packets, rmsLevel: rms)
    }

    public func flush() throws -> [Data] {
        lock.lock()
        defer { lock.unlock() }

        let remaining = pendingSamples.count - pendingReadIndex
        guard remaining > 0 else {
            pendingSamples.removeAll(keepingCapacity: true)
            pendingReadIndex = 0
            return []
        }
        var padded = Array(pendingSamples[pendingReadIndex...])
        if padded.count < Self.frameSamples {
            padded.append(contentsOf: repeatElement(Float(0), count: Self.frameSamples - padded.count))
        }
        pendingSamples.removeAll(keepingCapacity: true)
        pendingReadIndex = 0
        if let packet = try encodeFrame(padded.prefix(Self.frameSamples)) {
            return [packet]
        }
        return []
    }

    public func reset() {
        lock.lock()
        defer { lock.unlock() }
        pendingSamples.removeAll(keepingCapacity: true)
        pendingReadIndex = 0
        opusConverter.reset()
        resampler?.reset()
    }

    /// Computes RMS energy directly from an input PCM buffer without resampling or encoding.
    public static func rmsLevel(of buffer: AVAudioPCMBuffer) -> Float {
        let count = Int(buffer.frameLength)
        guard count > 0 else { return 0 }
        let channels = max(1, Int(buffer.format.channelCount))

        if let floatData = buffer.floatChannelData {
            var sumSquares: Float = 0
            if buffer.format.isInterleaved {
                let total = count * channels
                let ptr = floatData[0]
                for i in 0..<total {
                    let s = ptr[i]
                    sumSquares += s * s
                }
                return sqrt(sumSquares / Float(total))
            } else {
                for ch in 0..<channels {
                    let ptr = floatData[ch]
                    for i in 0..<count {
                        let s = ptr[i]
                        sumSquares += s * s
                    }
                }
                return sqrt(sumSquares / Float(count * channels))
            }
        }

        if let int16Data = buffer.int16ChannelData {
            let scale = 1.0 / Float(Int16.max)
            var sumSquares: Float = 0
            if buffer.format.isInterleaved {
                let total = count * channels
                let ptr = int16Data[0]
                for i in 0..<total {
                    let s = Float(ptr[i]) * scale
                    sumSquares += s * s
                }
                return sqrt(sumSquares / Float(total))
            } else {
                for ch in 0..<channels {
                    let ptr = int16Data[ch]
                    for i in 0..<count {
                        let s = Float(ptr[i]) * scale
                        sumSquares += s * s
                    }
                }
                return sqrt(sumSquares / Float(count * channels))
            }
        }

        return 0
    }

    private func compactPendingSamplesIfNeeded() {
        if pendingReadIndex == pendingSamples.count {
            pendingSamples.removeAll(keepingCapacity: true)
            pendingReadIndex = 0
        } else if pendingReadIndex >= 4096 {
            pendingSamples.removeFirst(pendingReadIndex)
            pendingReadIndex = 0
        }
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
        let output: AVAudioPCMBuffer
        if let existing = resampledBuffer, existing.frameCapacity >= capacity {
            output = existing
        } else {
            guard let allocated = AVAudioPCMBuffer(pcmFormat: pcmFormat, frameCapacity: capacity) else {
                throw OpusEncoderError.formatCreationFailed
            }
            resampledBuffer = allocated
            output = allocated
        }
        output.frameLength = 0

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

    private func encodeFrame(_ samples: ArraySlice<Float>) throws -> Data? {
        let pcm = encodePCMBuffer
        pcm.frameLength = AVAudioFrameCount(Self.frameSamples)
        let startIndex = samples.startIndex
        if opusInputFormat.commonFormat == .pcmFormatInt16, let dst = pcm.int16ChannelData?[0] {
            for i in 0..<Self.frameSamples {
                let clamped = max(-1.0, min(1.0, samples[startIndex + i]))
                dst[i] = Int16((clamped * Float(Int16.max)).rounded())
            }
        } else if let dst = pcm.floatChannelData?[0] {
            samples.withUnsafeBufferPointer { src in
                if let base = src.baseAddress {
                    dst.update(from: base, count: Self.frameSamples)
                }
            }
        }

        let compressed = encodeCompressedBuffer
        compressed.packetCount = 0
        compressed.byteLength = 0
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
