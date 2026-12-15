import { estimateBeatGrid, nextBeatDelay, type BeatGrid } from './beat-sync.js';
import type { MusicPlaybackSnapshot } from './music-player.js';

export interface SoundEffectEvent {
  readonly id: string;
  readonly url: string;
  readonly loop: boolean;
  readonly created_at: number;
  readonly expires_at: number | null;
}
export interface SoundEffectsState {
  readonly epoch: string;
  readonly revision: number;
  readonly events: readonly SoundEffectEvent[];
  readonly loop: SoundEffectEvent | null;
}
export interface SoundEffectsOptions {
  readonly getMusic: () => MusicPlaybackSnapshot;
  readonly createContext?: () => AudioContext;
  readonly resolveUrl?: (url: string) => string;
}
interface Voice {
  readonly source: AudioBufferSourceNode;
  readonly gain: GainNode;
  readonly track: string | null;
  readonly position: number;
  readonly rate: number;
  readonly scheduledAt: number;
  readonly sampledAt: number;
}

export function createSoundEffectsPlayer(options: SoundEffectsOptions): {
  apply(state: SoundEffectsState | null | undefined): void;
  prepareTrack(url: string): void;
  destroy(): void;
} {
  let context: AudioContext | null = null;
  let destroyed = false;
  let lastRevision = -1;
  let epoch: string | null = null;
  const retiredEpochs = new Set<string>();
  let loop: SoundEffectEvent | null = null;
  const openedAt = Date.now() / 1000;
  const seen = new Set<string>();
  const pending = new Map<string, AbortController>();
  const voices = new Map<string, Voice>();
  const retryAfter = new Map<string, number>();
  let trackUrl: string | null = null;
  let trackBuffer: Promise<AudioBuffer | null> | null = null;
  let trackAbort: AbortController | null = null;

  function audioContext(): AudioContext {
    context ??= options.createContext?.() ?? new AudioContext();
    return context;
  }

  async function decode(url: string, signal: AbortSignal): Promise<AudioBuffer> {
    const response = await fetch(options.resolveUrl?.(url) ?? url, { signal });
    if (!response.ok) throw new Error(`Audio download failed (${response.status})`);
    const data = await response.arrayBuffer();
    if (data.byteLength > 32 * 1024 * 1024) throw new Error('Audio too large for local synchronization');
    return audioContext().decodeAudioData(data);
  }

  function prepareTrack(url: string): void {
    url = new URL(url, location.href).href;
    if (destroyed || trackUrl === url) return;
    trackAbort?.abort();
    trackAbort = new AbortController();
    trackUrl = url;
    trackBuffer = decode(url, trackAbort.signal).catch(error => {
      if (error.name !== 'AbortError') console.warn('Beat analysis unavailable:', error);
      return null;
    });
  }

  async function beatGrid(music: MusicPlaybackSnapshot): Promise<BeatGrid | null> {
    if (!music.playing || !music.track) return null;
    prepareTrack(music.track);
    // Analysis must not hold narration effects indefinitely on a slow download.
    let timer = 0;
    const buffer = await Promise.race([
      trackBuffer,
      new Promise<null>(resolve => { timer = window.setTimeout(() => resolve(null), 500); }),
    ]);
    clearTimeout(timer);
    if (!buffer) return null;
    const offset = Math.max(0, music.position - 4);
    const start = Math.floor(offset * buffer.sampleRate);
    const end = Math.min(buffer.length, start + 12 * buffer.sampleRate);
    const samples = buffer.getChannelData(0).subarray(start, end);
    return estimateBeatGrid(samples, buffer.sampleRate, offset);
  }

  function stop(id: string): void {
    pending.get(id)?.abort();
    pending.delete(id);
    const voice = voices.get(id);
    if (voice) {
      voice.source.onended = null;
      voice.source.stop();
      voice.source.disconnect();
      voice.gain.disconnect();
      voices.delete(id);
    }
  }

  function remember(id: string): void {
    seen.add(id);
    if (seen.size > 256) seen.delete(seen.values().next().value!);
  }

  async function play(event: SoundEffectEvent, job: AbortController): Promise<void> {
    try {
      const ctx = audioContext();
      const buffer = await decode(event.url, job.signal);
      if (ctx.state === 'suspended') await ctx.resume();
      if (destroyed || job.signal.aborted) return;
      const sampledMusic = options.getMusic();
      const grid = await beatGrid(sampledMusic);
      const music = options.getMusic();
      if (destroyed || job.signal.aborted || music.muted || music.volume <= 0
        || (event.expires_at !== null && event.expires_at <= Date.now() / 1000)) return;
      // Re-read local media position after all network and decode work.
      const delay = music.playing && music.track === sampledMusic.track
        ? nextBeatDelay(grid, music.position, music.playbackRate) : 0;
      const source = ctx.createBufferSource();
      const gain = ctx.createGain();
      source.buffer = buffer;
      source.loop = event.loop;
      gain.gain.value = music.volume;
      source.connect(gain).connect(ctx.destination);
      const scheduledAt = ctx.currentTime + delay;
      voices.set(event.id, {
        source, gain, track: music.playing ? music.track : null,
        position: music.position, rate: music.playbackRate,
        scheduledAt, sampledAt: ctx.currentTime,
      });
      source.onended = () => {
        source.disconnect();
        gain.disconnect();
        voices.delete(event.id);
      };
      source.start(scheduledAt);
    } catch (error) {
      retryAfter.set(event.id, Date.now() + 5000);
      if (!job.signal.aborted) console.warn('Sound effect playback failed:', error);
    } finally {
      if (pending.get(event.id) === job) pending.delete(event.id);
    }
  }

  function start(event: SoundEffectEvent): void {
    const music = options.getMusic();
    if (music.muted || music.volume <= 0 || pending.has(event.id) || voices.has(event.id)
      || Date.now() < (retryAfter.get(event.id) ?? 0)) return;
    const job = new AbortController();
    pending.set(event.id, job);
    void play(event, job);
  }

  function apply(state: SoundEffectsState | null | undefined): void {
    if (!state || destroyed) return;
    if (state.epoch !== epoch) {
      if (retiredEpochs.has(state.epoch)) return;
      if (epoch !== null) retiredEpochs.add(epoch);
      for (const id of [...pending.keys(), ...voices.keys()]) stop(id);
      seen.clear();
      retryAfter.clear();
      lastRevision = -1;
      epoch = state.epoch;
    }
    if (state.revision < lastRevision) return;
    lastRevision = state.revision;
    loop = state.loop;
    const ids = new Set(state.events.map(event => event.id));
    if (loop) ids.add(loop.id);
    for (const id of [...pending.keys(), ...voices.keys()]) if (!ids.has(id)) stop(id);
    for (const id of retryAfter.keys()) if (!ids.has(id)) retryAfter.delete(id);
    for (const event of state.events) {
      if (seen.has(event.id)) continue;
      remember(event.id);
      // Reconnecting/late viewers must not replay an earlier one-shot.
      if (event.created_at < openedAt - 2 || (event.expires_at !== null && event.expires_at <= Date.now() / 1000)) continue;
      start(event);
    }
    if (loop) start(loop);
  }

  // A short control timer handles mute, volume and changes made during the
  // scheduling look-ahead; actual onset timing is owned by the audio clock.
  const monitor = window.setInterval(() => {
    const music = options.getMusic();
    for (const [id, voice] of voices) {
      if (music.muted || music.volume <= 0) { stop(id); continue; }
      voice.gain.gain.setTargetAtTime(music.volume, audioContext().currentTime, 0.015);
      if (voice.scheduledAt > audioContext().currentTime) {
        const expectedPosition = voice.position + (audioContext().currentTime - voice.sampledAt) * voice.rate;
        if (!music.playing || music.track !== voice.track || music.playbackRate !== voice.rate
          || Math.abs(music.position - expectedPosition) > 0.15) {
          // Seek, pause, track switch: discard the old beat prediction and play now.
          voice.source.onended = null;
          voice.source.stop();
          voice.source.disconnect();
          voices.delete(id);
          const source = audioContext().createBufferSource();
          source.buffer = voice.source.buffer;
          source.loop = voice.source.loop;
          source.connect(voice.gain);
          voices.set(id, { ...voice, source, scheduledAt: audioContext().currentTime });
          source.onended = () => { source.disconnect(); voice.gain.disconnect(); voices.delete(id); };
          source.start();
        }
      }
    }
    if (loop && !music.muted && music.volume > 0) start(loop);
  }, 25);

  const unlock = (): void => { if (context?.state === 'suspended') void context.resume().catch(console.warn); };
  document.addEventListener('pointerdown', unlock);
  document.addEventListener('keydown', unlock);
  function destroy(): void {
    destroyed = true;
    clearInterval(monitor);
    trackAbort?.abort();
    for (const id of [...pending.keys(), ...voices.keys()]) stop(id);
    document.removeEventListener('pointerdown', unlock);
    document.removeEventListener('keydown', unlock);
    window.removeEventListener('pagehide', onPageHide);
    if (context) void context.close();
  }
  function onPageHide(event: PageTransitionEvent): void {
    if (!event.persisted) { destroy(); return; }
    // A page restored from the back/forward cache keeps its controller usable.
    loop = null;
    for (const id of [...pending.keys(), ...voices.keys()]) stop(id);
  }
  window.addEventListener('pagehide', onPageHide);
  return { apply, prepareTrack, destroy };
}
