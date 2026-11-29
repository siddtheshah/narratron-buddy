import type { GamePayload } from '../game/game-renderer.js';
import { initializeRemoteGame } from './remote-game.js';

interface GameStatus {
    readonly game_state: GamePayload | null;
    readonly is_orator: boolean;
    readonly is_contributor: boolean;
    readonly viewer_collab_enabled: boolean;
}

const theaterId = new URLSearchParams(location.search).get('theater_id');
const panel = document.getElementById('game-panel');
const status = document.getElementById('game-status');
if (!theaterId || !panel || !status) {
    throw new Error('Theater game page is missing its configuration.');
}

const statusUrl = `/api/theaters/${encodeURIComponent(theaterId)}/remote`;
const actionUrl = `/api/game/action?${new URLSearchParams({ theater_id: theaterId })}`;
let state: GameStatus | null = null;
let pollTimer: number | undefined;
let refreshSequence = 0;

const game = initializeRemoteGame({
    actionUrl: () => actionUrl,
    canEdit: () => state?.is_orator === true,
    canContribute: () => Boolean(state?.viewer_collab_enabled && state.is_contributor),
    refresh,
});

const render = (message: string): void => {
    const payload = state?.game_state ?? null;
    panel.hidden = !payload;
    status.hidden = Boolean(payload);
    if (!payload && status.textContent !== message) status.textContent = message;
    game.render(payload);
};

async function refresh(): Promise<void> {
    const sequence = ++refreshSequence;
    window.clearTimeout(pollTimer);
    try {
        const response = await fetch(statusUrl, { cache: 'no-store', signal: AbortSignal.timeout(10000) });
        const next = response.ok ? await response.json() as GameStatus : null;
        if (sequence !== refreshSequence) return;
        state = next;
        const message = response.status === 401 ? 'Sign in to view the game.'
            : response.status === 403 || response.status === 404 ? 'This theater is unavailable.'
            : response.ok ? 'There is no active game.'
            : 'Could not load the game. Retrying…';
        render(message);
    } catch {
        if (sequence !== refreshSequence) return;
        state = null;
        render('Could not load the game. Retrying…');
    } finally {
        if (sequence === refreshSequence && !document.hidden) {
            pollTimer = window.setTimeout(() => void refresh(), 2000);
        }
    }
}

document.addEventListener('visibilitychange', () => {
    if (document.hidden) window.clearTimeout(pollTimer);
    else void refresh();
});
void refresh();
