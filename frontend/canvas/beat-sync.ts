/** A lightweight local onset-energy/autocorrelation estimate, not a downbeat detector.
 * See site_docs/sound_effects.md for research and accuracy limits.
 */
export interface BeatGrid {
  readonly period: number;
  readonly phase: number;
  readonly confidence: number;
}

export function estimateBeatGrid(samples: Float32Array, sampleRate: number, offset = 0): BeatGrid | null {
  const hop = Math.max(1, Math.round(sampleRate * 0.01));
  const frames = Math.floor(samples.length / hop);
  if (frames < 400) return null;
  const onset = new Float64Array(frames);
  let previous = 0;
  let energy = 0;
  for (let frame = 0; frame < frames; frame++) {
    let square = 0;
    for (let sample = frame * hop; sample < (frame + 1) * hop; sample += 4) {
      square += samples[sample] ** 2;
    }
    const rms = Math.sqrt(square / Math.ceil(hop / 4));
    onset[frame] = Math.max(0, rms - previous);
    energy += onset[frame] ** 2;
    previous = rms;
  }
  if (energy < 1e-8) return null;
  let bestLag = 0;
  let confidence = 0;
  // 60–180 BPM; require recurring onsets rather than assuming a default tempo.
  for (let lag = 33; lag <= 100; lag++) {
    let correlation = 0;
    let leftEnergy = 0;
    let rightEnergy = 0;
    for (let i = lag; i < frames; i++) {
      correlation += onset[i] * onset[i - lag];
      leftEnergy += onset[i] ** 2;
      rightEnergy += onset[i - lag] ** 2;
    }
    const score = correlation / Math.sqrt(leftEnergy * rightEnergy || 1);
    if (score > confidence) { confidence = score; bestLag = lag; }
  }
  if (confidence < 0.35 || !bestLag) return null;
  let bestPhase = 0;
  let peak = 0;
  for (let phase = 0; phase < bestLag; phase++) {
    let strength = 0;
    for (let i = phase; i < frames; i += bestLag) strength += onset[i];
    if (strength > peak) { peak = strength; bestPhase = phase; }
  }
  return { period: bestLag * hop / sampleRate, phase: offset + bestPhase * hop / sampleRate, confidence };
}

export function nextBeatDelay(grid: BeatGrid | null, position: number, playbackRate = 1): number {
  if (!grid || grid.confidence < 0.35 || playbackRate <= 0) return 0;
  const beat = grid.phase + Math.ceil((position + 0.025 * playbackRate - grid.phase) / grid.period) * grid.period;
  const delay = (beat - position) / playbackRate;
  return delay >= 0 && delay <= 0.8 ? delay : 0;
}
