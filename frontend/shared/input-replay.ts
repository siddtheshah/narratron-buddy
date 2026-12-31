/**
 * Buffers the most recent orator voice clip or text input and auto-replays it
 * once if no visible stage or agent-activity change occurs within a timeout.
 */

const WEBSOCKET_OPEN = 1;
const DEFAULT_NO_CHANGE_TIMEOUT_MS = 15_000;
const DEFAULT_QUEUED_GRACE_MS = 15_000;
const DEFAULT_MAX_REPLAYS = 1;
const DEFAULT_MAX_VOICE_BYTES = 512 * 1024;
const DEFAULT_MIN_VOICE_BYTES = 64;

export interface ReplaySocket {
  readonly readyState: number;
  send(data: string | ArrayBuffer): void;
}

export interface BufferedVoiceInput {
  readonly kind: 'voice';
  readonly chunks: readonly ArrayBuffer[];
  readonly totalBytes: number;
}

export interface BufferedTextInput {
  readonly kind: 'text';
  readonly text: string;
}

export type BufferedInput = BufferedVoiceInput | BufferedTextInput;

export interface VisibleStateSnapshot {
  readonly imageKey?: string | null;
  readonly animationKey?: string | null;
  readonly agentThoughtText?: string | null;
  readonly agentThoughtTime?: number | null;
  readonly narrationKey?: string | null;
  readonly musicKey?: string | null;
  readonly soundEffectKey?: string | null;
  readonly interactiveKey?: string | null;
  readonly stickyNotesKey?: string | null;
  readonly gameRevision?: string | number | null;
}

export interface CreateInputReplayOptions {
  readonly getSocket: () => ReplaySocket | null | undefined;
  readonly canReplay?: () => boolean;
  readonly noChangeTimeoutMs?: number;
  readonly queuedGraceMs?: number;
  readonly maxReplays?: number;
  readonly maxVoiceBytes?: number;
  readonly minVoiceBytes?: number;
  readonly onReplay?: (input: BufferedInput, attempt: number) => void;
  readonly setTimeoutFn?: (fn: () => void, ms: number) => number;
  readonly clearTimeoutFn?: (id: number) => void;
}

export interface InputReplayController {
  beginVoiceClip(): void;
  appendVoiceChunk(chunk: ArrayBuffer): void;
  endVoiceClip(allowReplay?: boolean): void;
  recordTextInput(text: string): void;
  markInputQueued(): void;
  observeVisibleState(signature: string, hasActiveTool?: boolean): void;
  markVisibleChange(): void;
  onSocketReady(): void;
  clear(): void;
  destroy(): void;
  hasBufferedInput(): boolean;
  getReplayAttempts(): number;
}

/**
 * Build a stable comparison key for visible stage state.
 * Excludes the error sentinel "wandering" so agent failures do not count as a
 * successful visible change.
 */
export function buildVisibleStateSignature(snapshot: VisibleStateSnapshot): string {
  const rawThought = (snapshot.agentThoughtText ?? '').trim();
  const isErrorThought = rawThought.toLowerCase() === 'wandering';
  const normalizedThought = isErrorThought ? '' : rawThought;
  const normalizedThoughtTime = isErrorThought ? 0 : (snapshot.agentThoughtTime ?? 0);
  return JSON.stringify([
    snapshot.imageKey ?? '',
    snapshot.animationKey ?? '',
    normalizedThought,
    normalizedThoughtTime,
    snapshot.narrationKey ?? '',
    snapshot.musicKey ?? '',
    snapshot.soundEffectKey ?? '',
    snapshot.interactiveKey ?? '',
    snapshot.stickyNotesKey ?? '',
    snapshot.gameRevision ?? '',
  ]);
}

export function createInputReplayController(
  options: CreateInputReplayOptions,
): InputReplayController {
  const {
    getSocket,
    canReplay = (): boolean => true,
    noChangeTimeoutMs = DEFAULT_NO_CHANGE_TIMEOUT_MS,
    queuedGraceMs = DEFAULT_QUEUED_GRACE_MS,
    maxReplays = DEFAULT_MAX_REPLAYS,
    maxVoiceBytes = DEFAULT_MAX_VOICE_BYTES,
    minVoiceBytes = DEFAULT_MIN_VOICE_BYTES,
    onReplay,
    setTimeoutFn = (fn: () => void, ms: number): number => window.setTimeout(fn, ms),
    clearTimeoutFn = (id: number): void => window.clearTimeout(id),
  } = options;

  let destroyed = false;
  let capturingVoice = false;
  let voiceChunks: ArrayBuffer[] = [];
  let voiceBytes = 0;
  let voiceTruncated = false;

  let bufferedInput: BufferedInput | null = null;
  let replayAttempts = 0;
  let pendingChange = false;
  let awaitingSocket = false;
  let queuedGraceApplied = false;
  let latestSignature: string | null = null;
  let baselineSignature: string | null = null;
  let replayTimer: number | null = null;

  function cancelTimer(): void {
    if (replayTimer !== null) {
      clearTimeoutFn(replayTimer);
      replayTimer = null;
    }
  }

  function scheduleTimer(delayMs: number): void {
    cancelTimer();
    replayTimer = setTimeoutFn(() => {
      replayTimer = null;
      executeReplay();
    }, Math.max(0, delayMs));
  }

  function executeReplay(): void {
    if (
      destroyed ||
      !pendingChange ||
      capturingVoice ||
      !bufferedInput ||
      replayAttempts >= maxReplays
    ) {
      return;
    }
    if (!canReplay()) {
      pendingChange = false;
      awaitingSocket = false;
      return;
    }
    const socket = getSocket();
    if (!socket || socket.readyState !== WEBSOCKET_OPEN) {
      awaitingSocket = true;
      return;
    }
    awaitingSocket = false;
    replayAttempts += 1;
    pendingChange = false;

    const input = bufferedInput;
    try {
      if (input.kind === 'voice') {
        const ts = new Date().toISOString();
        socket.send(
          JSON.stringify({
            type: 'activity_start',
            reason: 'auto_replay',
            ts,
          }),
        );
        for (const chunk of input.chunks) {
          socket.send(chunk.slice(0));
        }
        socket.send(
          JSON.stringify({
            type: 'activity_end',
            reason: 'auto_replay',
            ts: new Date().toISOString(),
          }),
        );
      } else {
        socket.send(
          JSON.stringify({
            type: 'text',
            text: input.text,
          }),
        );
      }
      onReplay?.(input, replayAttempts);
    } catch (err: unknown) {
      console.warn('[InputReplay] Failed to replay buffered input:', err);
    }
  }

  function armReplay(input: BufferedInput): void {
    if (destroyed) return;
    cancelTimer();
    bufferedInput = input;
    replayAttempts = 0;
    baselineSignature = latestSignature;
    pendingChange = true;
    awaitingSocket = false;
    queuedGraceApplied = false;
    scheduleTimer(noChangeTimeoutMs);
  }

  function markInputQueued(): void {
    if (destroyed || !pendingChange || capturingVoice || queuedGraceApplied || replayTimer === null) {
      return;
    }
    queuedGraceApplied = true;
    scheduleTimer(queuedGraceMs);
  }

  function beginVoiceClip(): void {
    if (destroyed) return;
    cancelTimer();
    pendingChange = false;
    awaitingSocket = false;
    capturingVoice = true;
    voiceChunks = [];
    voiceBytes = 0;
    voiceTruncated = false;
  }

  function appendVoiceChunk(chunk: ArrayBuffer): void {
    if (destroyed || !capturingVoice || voiceTruncated || chunk.byteLength === 0) return;
    if (voiceBytes + chunk.byteLength > maxVoiceBytes) {
      voiceTruncated = true;
      voiceChunks = [];
      voiceBytes = 0;
      return;
    }
    voiceChunks.push(chunk.slice(0));
    voiceBytes += chunk.byteLength;
  }

  function endVoiceClip(allowReplay = true): void {
    if (!capturingVoice) return;
    capturingVoice = false;
    const chunks = voiceChunks;
    const totalBytes = voiceBytes;
    const truncated = voiceTruncated;
    voiceChunks = [];
    voiceBytes = 0;
    voiceTruncated = false;

    if (!allowReplay || truncated || chunks.length === 0 || totalBytes < minVoiceBytes) {
      return;
    }
    armReplay({
      kind: 'voice',
      chunks,
      totalBytes,
    });
  }

  function recordTextInput(text: string): void {
    if (destroyed) return;
    const trimmed = text.trim();
    if (!trimmed) return;
    armReplay({
      kind: 'text',
      text,
    });
  }

  function markVisibleChange(): void {
    cancelTimer();
    pendingChange = false;
    awaitingSocket = false;
  }

  function observeVisibleState(signature: string, hasActiveTool = false): void {
    latestSignature = signature;
    if (!pendingChange) return;
    if (hasActiveTool) {
      markVisibleChange();
      return;
    }
    if (baselineSignature === null) {
      baselineSignature = signature;
      return;
    }
    if (signature !== baselineSignature) {
      markVisibleChange();
    }
  }

  function onSocketReady(): void {
    if (awaitingSocket && pendingChange && !capturingVoice && !destroyed) {
      executeReplay();
    }
  }

  function clear(): void {
    cancelTimer();
    capturingVoice = false;
    voiceChunks = [];
    voiceBytes = 0;
    voiceTruncated = false;
    bufferedInput = null;
    replayAttempts = 0;
    pendingChange = false;
    awaitingSocket = false;
    queuedGraceApplied = false;
    baselineSignature = null;
  }

  function destroy(): void {
    destroyed = true;
    clear();
  }

  return {
    beginVoiceClip,
    appendVoiceChunk,
    endVoiceClip,
    recordTextInput,
    markInputQueued,
    observeVisibleState,
    markVisibleChange,
    onSocketReady,
    clear,
    destroy,
    hasBufferedInput: (): boolean => bufferedInput !== null,
    getReplayAttempts: (): number => replayAttempts,
  };
}
