import { mountAvatar, type AvatarPlayback } from '../canvas/avatar.js';

declare global {
    interface Window {
        setNarratronAvatarAction(action: string, sequence: number): void;
    }
}

const params = new URLSearchParams(location.search);
const theaterId = params.get('theater_id');
const packageId = params.get('package');
const mount = document.getElementById('avatar');
const status = document.getElementById('avatar-status');
if (!theaterId || !packageId || !/^[a-z0-9][a-z0-9_-]*$/i.test(packageId) || !mount || !status) {
    throw new Error('Theater avatar page is missing its configuration.');
}

let playback: AvatarPlayback | null = null;
let latestAction = '';
let latestSequence = 0;
let playedSequence = 0;

function syncAction(): void {
    if (!playback || latestSequence === playedSequence) return;
    playedSequence = latestSequence;
    playback.playAction(latestSequence > 0 ? latestAction : playback.idle);
}

window.setNarratronAvatarAction = (action, sequence) => {
    latestAction = action;
    latestSequence = action && sequence > 0 ? sequence : 0;
    syncAction();
};

const packagePath = `/theaters/${encodeURIComponent(theaterId)}/avatars/${encodeURIComponent(packageId)}/`;
void mountAvatar(mount, packagePath).then((avatar) => {
    playback = avatar;
    if (avatar || mount.querySelector('img')) {
        status.hidden = true;
    } else {
        status.textContent = 'Avatar unavailable.';
    }
    syncAction();
}).catch((error: unknown) => {
    status.textContent = 'Could not load the avatar.';
    console.warn('Could not load theater avatar', error);
});
