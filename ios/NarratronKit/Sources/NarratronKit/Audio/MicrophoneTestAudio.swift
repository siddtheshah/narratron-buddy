import AVFoundation
import Foundation

/// Accumulates 16 kHz mono 16-bit PCM samples for local microphone testing and
/// packages them into an in-memory RIFF/WAV buffer for `AVAudioPlayer` playback.
public final class MicrophoneTestPCMBuffer: @unchecked Sendable {
    public static let sampleRate: Double = 16_000
    public static let maxDurationSeconds: TimeInterval = 10.0
    public static let maxSampleCount: Int = Int(sampleRate * maxDurationSeconds)

    private let targetFormat: AVAudioFormat
    private var resampler: AVAudioConverter?
    private var resamplerInputFormat: AVAudioFormat?
    private var resampledBuffer: AVAudioPCMBuffer?
    private var samples: [Int16] = []
    private let lock = NSLock()

    public init() {
        self.targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: Self.sampleRate,
            channels: 1,
            interleaved: false
        )!
    }

    public var sampleCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return samples.count
    }

    public var durationSeconds: TimeInterval {
        Double(sampleCount) / Self.sampleRate
    }

    public var isEmpty: Bool {
        sampleCount == 0
    }

    public func reset() {
        lock.lock()
        defer { lock.unlock() }
        samples.removeAll(keepingCapacity: true)
        resampler?.reset()
    }

    /// Resamples the incoming microphone buffer to 16 kHz mono Int16 PCM and appends it
    /// up to `maxSampleCount`. Returns `true` when the maximum duration has been reached.
    @discardableResult
    public func append(buffer: AVAudioPCMBuffer) -> Bool {
        lock.lock()
        defer { lock.unlock() }

        guard samples.count < Self.maxSampleCount else { return true }
        guard buffer.frameLength > 0 else { return false }
        guard let mono16k = convertToMono16k(buffer),
              let channelData = mono16k.floatChannelData?[0],
              mono16k.frameLength > 0 else {
            return false
        }

        let remaining = Self.maxSampleCount - samples.count
        let count = min(Int(mono16k.frameLength), remaining)
        samples.reserveCapacity(samples.count + count)
        for i in 0..<count {
            let clamped = max(-1.0, min(1.0, channelData[i]))
            samples.append(Int16((clamped * Float(Int16.max)).rounded()))
        }
        return samples.count >= Self.maxSampleCount
    }

    /// Builds a 16 kHz, 16-bit signed little-endian mono RIFF/WAV file in memory.
    public func makeWAVData() -> Data? {
        lock.lock()
        let copy = samples
        lock.unlock()
        guard !copy.isEmpty else { return nil }
        return Self.encodeWAV(samples: copy, sampleRate: UInt32(Self.sampleRate))
    }

    public static func encodeWAV(samples: [Int16], sampleRate: UInt32 = UInt32(sampleRate)) -> Data {
        let numChannels: UInt16 = 1
        let bitsPerSample: UInt16 = 16
        let byteRate: UInt32 = sampleRate * UInt32(numChannels) * UInt32(bitsPerSample / 8)
        let blockAlign: UInt16 = numChannels * (bitsPerSample / 8)
        let dataSize = UInt32(samples.count * MemoryLayout<Int16>.size)
        let riffChunkSize = 36 + dataSize

        var data = Data(capacity: 44 + Int(dataSize))
        data.append(contentsOf: [0x52, 0x49, 0x46, 0x46]) // "RIFF"
        appendLittleEndian(riffChunkSize, to: &data)
        data.append(contentsOf: [0x57, 0x41, 0x56, 0x45]) // "WAVE"

        // fmt subchunk
        data.append(contentsOf: [0x66, 0x6D, 0x74, 0x20]) // "fmt "
        appendLittleEndian(UInt32(16), to: &data) // PCM subchunk size
        appendLittleEndian(UInt16(1), to: &data) // PCM audio format
        appendLittleEndian(numChannels, to: &data)
        appendLittleEndian(sampleRate, to: &data)
        appendLittleEndian(byteRate, to: &data)
        appendLittleEndian(blockAlign, to: &data)
        appendLittleEndian(bitsPerSample, to: &data)

        // data subchunk
        data.append(contentsOf: [0x64, 0x61, 0x74, 0x61]) // "data"
        appendLittleEndian(dataSize, to: &data)
        samples.withUnsafeBufferPointer { ptr in
            guard let base = ptr.baseAddress else { return }
            let raw = UnsafeRawBufferPointer(start: base, count: samples.count * MemoryLayout<Int16>.size)
            data.append(raw.bindMemory(to: UInt8.self))
        }
        return data
    }

    private static func appendLittleEndian<T: FixedWidthInteger>(_ value: T, to data: inout Data) {
        var le = value.littleEndian
        withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
    }

    private func convertToMono16k(_ buffer: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
        if buffer.format.sampleRate == Self.sampleRate
            && buffer.format.channelCount == 1
            && buffer.format.commonFormat == .pcmFormatFloat32
            && !buffer.format.isInterleaved {
            return buffer
        }

        if resampler == nil || resamplerInputFormat != buffer.format {
            guard let newResampler = AVAudioConverter(from: buffer.format, to: targetFormat) else {
                return nil
            }
            resampler = newResampler
            resamplerInputFormat = buffer.format
        }

        guard let resampler else { return nil }
        let ratio = Self.sampleRate / max(buffer.format.sampleRate, 1)
        let capacity = AVAudioFrameCount(ceil(Double(buffer.frameLength) * ratio)) + 32
        let output: AVAudioPCMBuffer
        if let existing = resampledBuffer, existing.frameCapacity >= capacity {
            output = existing
        } else {
            guard let allocated = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: capacity) else {
                return nil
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
        if err != nil || status == .error {
            return nil
        }
        return output
    }
}
