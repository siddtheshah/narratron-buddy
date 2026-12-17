/** Premade Adventures page: catalog fetch, search/tag filtering, and instant deploy. */

import type {} from '../shared/auth-flow.js';

interface AdventureScore {
  readonly score: number;
  readonly upvotes: number;
  readonly total_votes: number;
  readonly my_vote: -1 | 0 | 1;
}

export interface AdventureSummary extends AdventureScore {
  readonly id: string;
  readonly title?: string;
  readonly description?: string;
  readonly genre?: string;
  readonly tags?: readonly string[];
  readonly created_at?: string;
  readonly lore_count?: number;
  readonly track_count?: number;
  readonly reference_count?: number;
  readonly difficulty?: string;
  readonly version?: string;
  readonly has_game?: boolean;
  readonly age_rating: number;
}

interface DeployTheaterResponse {
  readonly theater_id?: string;
  readonly theater?: {
    readonly theater_id?: string;
  };
  readonly detail?: unknown;
}

export interface AdventuresController {
  loadAdventures(): Promise<void>;
  selectTag(tag: string): void;
  filterAdventures(): void;
  deployAndPlay(adventureId: string, title?: string): Promise<void>;
  destroy(): void;
}

export function formatAdventureDate(isoStr: string | undefined): string {
  if (!isoStr) return 'Recently Added';
  const parsed = new Date(isoStr);
  if (Number.isNaN(parsed.getTime())) return 'Recently Added';
  return parsed.toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
}

function getButtonTag(button: HTMLElement): string {
  if (button.dataset.tag) {
    return button.dataset.tag;
  }
  const text = button.textContent?.trim() ?? '';
  if (text.includes('All')) return 'all';
  if (text === 'Norse') return 'Norse Fantasy';
  return text;
}

function createMetaPill(text: string, title: string): HTMLSpanElement {
  const pill = document.createElement('span');
  pill.className = 'meta-pill';
  pill.title = title;
  pill.textContent = text;
  return pill;
}

function formatAdventureVersion(version: string): string {
  const trimmed = version.trim();
  if (!trimmed) return '';
  return trimmed.startsWith('v') || trimmed.startsWith('V') ? trimmed : `v${trimmed}`;
}

export function formatAgeRating(ageRating: number): string {
  if (!Number.isInteger(ageRating) || ageRating <= 0) {
    throw new Error(`Invalid adventure age_rating: ${String(ageRating)}`);
  }
  return `${ageRating}+`;
}

export function calculateApprovalPercentage(upvotes: number, totalVotes: number): number | null {
  if (totalVotes <= 0) return null;
  return Math.round((upvotes / totalVotes) * 100);
}

export function formatVoteCount(totalVotes: number): string {
  if (totalVotes <= 0) return 'No votes yet';
  return totalVotes === 1 ? '1 vote' : `${totalVotes} votes`;
}

function createThumbSvg(direction: 'up' | 'down', size = 15): SVGSVGElement {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2.1');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');

  const path = document.createElementNS(ns, 'path');
  if (direction === 'up') {
    path.setAttribute(
      'd',
      'M7 10v12M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z',
    );
  } else {
    path.setAttribute(
      'd',
      'M17 14V2M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z',
    );
  }
  svg.append(path);
  return svg;
}

export function initAdventuresPage(): AdventuresController | null {
  const rawGrid = document.getElementById('adventuresGrid');
  const rawSearch = document.getElementById('searchInput');
  const rawOverlay = document.getElementById('deployOverlay');
  const rawOverlayTitle = document.getElementById('deployModalTitle');
  if (
    !(rawGrid instanceof HTMLElement) ||
    !(rawSearch instanceof HTMLInputElement) ||
    !(rawOverlay instanceof HTMLElement) ||
    !(rawOverlayTitle instanceof HTMLElement)
  ) {
    return null;
  }

  const grid = rawGrid;
  const searchInput = rawSearch;
  const deployOverlay = rawOverlay;
  const deployModalTitle = rawOverlayTitle;

  let allAdventures: AdventureSummary[] = [];
  const voteControls = new WeakMap<AdventureSummary, HTMLDivElement>();
  let catalogRequest = 0;
  let activeTag = 'all';
  let pendingDeployAdventureId: string | null = null;

  function renderLoadError(message: string): void {
    const box = document.createElement('div');
    box.style.cssText =
      'grid-column: 1 / -1; text-align: center; padding: 3rem; background: var(--glass-bg); border-radius: var(--radius);';

    const icon = document.createElement('div');
    icon.style.cssText = 'font-size: 2.5rem; margin-bottom: 0.75rem;';
    icon.textContent = '⚠️';

    const heading = document.createElement('h3');
    heading.style.cssText = 'margin-bottom: 0.5rem; color: #fff;';
    heading.textContent = 'Could not load adventures';

    const detail = document.createElement('p');
    detail.style.cssText = 'color: var(--text-secondary); margin-bottom: 1rem;';
    detail.textContent = message || 'Please check your connection and try again.';

    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.className = 'btn btn-secondary';
    retryBtn.textContent = '↻ Retry';
    retryBtn.addEventListener('click', () => {
      void loadAdventures();
    });

    box.append(icon, heading, detail, retryBtn);
    grid.replaceChildren(box);
  }

  function renderEmptyState(): void {
    const empty = document.createElement('div');
    empty.style.cssText =
      'grid-column: 1 / -1; text-align: center; padding: 4rem 1rem; background: var(--glass-bg); border-radius: var(--radius); border: 1px dashed var(--glass-border);';

    const icon = document.createElement('div');
    icon.style.cssText = 'font-size: 2.5rem; margin-bottom: 0.75rem;';
    icon.textContent = '🔍';

    const heading = document.createElement('h3');
    heading.style.cssText = 'margin-bottom: 0.5rem; color: #fff;';
    heading.textContent = 'No adventures matched your search';

    const copy = document.createElement('p');
    copy.style.cssText = 'color: var(--text-secondary); margin-bottom: 1.2rem;';
    copy.textContent = 'Try searching for a different keyword or genre.';

    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'btn btn-secondary btn-sm';
    clearBtn.textContent = 'Clear Filters';
    clearBtn.addEventListener('click', () => {
      searchInput.value = '';
      selectTag('all');
    });

    empty.append(icon, heading, copy, clearBtn);
    grid.replaceChildren(empty);
  }

  function buildVoteControls(adv: AdventureSummary): HTMLDivElement {
    // Reuse the controls across filters, including while a request is pending.
    const existing = voteControls.get(adv);
    if (existing) return existing;

    const group = document.createElement('div');
    group.className = 'adventure-votes';
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', `Votes for ${adv.title || adv.id}`);

    const meter = document.createElement('output');
    meter.className = 'vote-meter';

    const meterHeader = document.createElement('div');
    meterHeader.className = 'vote-meter-header';

    const badge = document.createElement('span');
    badge.className = 'vote-badge';
    badge.setAttribute('aria-hidden', 'true');

    const percentEl = document.createElement('span');
    percentEl.className = 'vote-percent';

    const totalEl = document.createElement('span');
    totalEl.className = 'vote-total';

    meterHeader.append(badge, percentEl, totalEl);

    const barTrack = document.createElement('div');
    barTrack.className = 'vote-bar-track';
    barTrack.setAttribute('aria-hidden', 'true');

    const barFill = document.createElement('div');
    barFill.className = 'vote-bar-fill';
    barTrack.append(barFill);

    meter.append(meterHeader, barTrack);

    const voteActions = document.createElement('div');
    voteActions.className = 'vote-actions';

    function button(direction: 'up' | 'down'): HTMLButtonElement {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `vote-btn vote-btn-${direction}`;
      btn.append(createThumbSvg(direction, 15));
      const label = direction === 'up' ? 'Upvote' : 'Downvote';
      btn.setAttribute('aria-label', label);
      btn.title = label;
      btn.addEventListener('click', () => void vote(direction));
      return btn;
    }

    const up = button('up');
    const down = button('down');
    voteActions.append(up, down);

    let currentScore: AdventureScore = adv;
    function show(result: AdventureScore): void {
      currentScore = result;
      const pct = calculateApprovalPercentage(result.upvotes, result.total_votes);
      const countText = formatVoteCount(result.total_votes);
      if (pct === null) {
        group.dataset.ratingState = 'unrated';
        badge.replaceChildren(createThumbSvg('up', 14));
        percentEl.textContent = '—';
        totalEl.textContent = countText;
        barFill.style.width = '0%';
        meter.setAttribute('aria-label', 'No votes yet');
      } else {
        const fresh = pct >= 60;
        group.dataset.ratingState = fresh ? 'fresh' : 'rotten';
        badge.replaceChildren(createThumbSvg(fresh ? 'up' : 'down', 14));
        percentEl.textContent = `${pct}%`;
        totalEl.textContent = countText;
        barFill.style.width = `${pct}%`;
        meter.setAttribute('aria-label', `${pct}% positive from ${countText}`);
      }
      up.setAttribute('aria-pressed', String(result.my_vote === 1));
      down.setAttribute('aria-pressed', String(result.my_vote === -1));
      up.title = result.my_vote === 1 ? 'Remove upvote' : 'Upvote';
      down.title = result.my_vote === -1 ? 'Remove downvote' : 'Downvote';
      up.disabled = false;
      down.disabled = false;
    }

    async function vote(direction: 'up' | 'down'): Promise<void> {
      if (!window.currentUser) {
        window.openAuthModal?.('login');
        return;
      }
      up.disabled = down.disabled = true;
      try {
        const res = await fetch(`/api/adventures/${encodeURIComponent(adv.id)}/vote`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ direction }),
        });
        if (res.status === 401) {
          show(currentScore);
          window.openAuthModal?.('login');
          return;
        }
        if (!res.ok) throw new Error('Vote failed');
        show((await res.json()) as AdventureScore);
      } catch {
        show(currentScore);
        window.alert('Could not confirm your vote. Please try again.');
      }
    }

    group.append(meter, voteActions);
    show(adv);
    voteControls.set(adv, group);
    return group;
  }

  function buildAdventureCard(adv: AdventureSummary): HTMLDivElement {
    const card = document.createElement('div');
    card.className = 'card';
    card.id = `card-${adv.id}`;

    const coverContainer = document.createElement('div');
    coverContainer.className = 'card-cover-container';

    const coverImg = document.createElement('img');
    coverImg.className = 'card-cover';
    coverImg.src = `/api/adventures/${encodeURIComponent(adv.id)}/cover`;
    coverImg.alt = adv.title || adv.id;

    const placeholder = document.createElement('div');
    placeholder.className = 'card-cover-placeholder';
    placeholder.style.display = 'none';
    placeholder.textContent = '🗺️';

    coverImg.addEventListener('error', () => {
      coverImg.style.display = 'none';
      placeholder.style.display = 'flex';
    });

    const overlay = document.createElement('div');
    overlay.className = 'card-cover-overlay';

    const badges = document.createElement('div');
    badges.className = 'card-badges';

    const dateBadge = document.createElement('span');
    dateBadge.className = 'badge-date';
    dateBadge.textContent = `📅 ${formatAdventureDate(adv.created_at)}`;

    const genreBadge = document.createElement('span');
    genreBadge.className = 'badge-genre';
    genreBadge.textContent = adv.genre || 'Adventure';

    badges.append(dateBadge, genreBadge);
    coverContainer.append(coverImg, placeholder, overlay, badges, buildVoteControls(adv));

    const body = document.createElement('div');
    body.className = 'card-body';

    const title = document.createElement('h2');
    title.className = 'card-title';
    title.textContent = adv.title || adv.id;

    const desc = document.createElement('p');
    desc.className = 'card-desc';
    desc.textContent = adv.description || 'Step into this premade Narratron adventure experience.';

    const pills = document.createElement('div');
    pills.className = 'card-meta-pills';

    const ageRatingLabel = formatAgeRating(adv.age_rating);
    const agePill = createMetaPill(ageRatingLabel, `Rated ${ageRatingLabel}`);
    agePill.classList.add('meta-pill-age');
    if (adv.age_rating >= 18) {
      agePill.classList.add('meta-pill-age-mature');
    }
    pills.append(agePill);

    if (adv.has_game === true) {
      const gamePill = createMetaPill('🎮 Game', 'Includes interactive game');
      gamePill.classList.add('meta-pill-game');
      pills.append(gamePill);
    }
    if (adv.difficulty) {
      pills.append(createMetaPill(`⚡ ${adv.difficulty}`, 'Difficulty'));
    }
    if (adv.version) {
      const formattedVersion = formatAdventureVersion(adv.version);
      if (formattedVersion) {
        const versionPill = createMetaPill(formattedVersion, `Version ${adv.version}`);
        versionPill.classList.add('meta-pill-version');
        pills.append(versionPill);
      }
    }

    const actions = document.createElement('div');
    actions.className = 'card-actions';

    const playBtn = document.createElement('button');
    playBtn.type = 'button';
    playBtn.className = 'btn btn-primary';
    const playLabel = document.createElement('span');
    playLabel.textContent = '🚀 Play Adventure';
    playBtn.append(playLabel);
    playBtn.addEventListener('click', () => {
      void deployAndPlay(adv.id, adv.title);
    });

    const deployerLink = document.createElement('a');
    deployerLink.href = `/deploy?creation_path=adventure&preset=${encodeURIComponent(adv.id)}`;
    deployerLink.className = 'btn btn-secondary btn-sm';
    deployerLink.title = 'Configure settings before deploying';
    const deployerLabel = document.createElement('span');
    deployerLabel.textContent = '⚙️ Deployer';
    deployerLink.append(deployerLabel);

    actions.append(playBtn, deployerLink);
    body.append(title, desc, pills, actions);
    card.append(coverContainer, body);
    return card;
  }

  function renderFiltered(adventures: readonly AdventureSummary[]): void {
    if (adventures.length === 0) {
      renderEmptyState();
      return;
    }
    grid.replaceChildren(...adventures.map(buildAdventureCard));
  }

  function filterAdventures(): void {
    const query = searchInput.value.toLowerCase().trim();
    const tagQuery = activeTag.toLowerCase();
    const filtered = allAdventures.filter((adv) => {
      const title = (adv.title || '').toLowerCase();
      const desc = (adv.description || '').toLowerCase();
      const genre = (adv.genre || '').toLowerCase();
      const tags = (adv.tags || []).map((tag) => tag.toLowerCase());
      const hasGame = adv.has_game === true;

      const matchesGameQuery =
        hasGame && (query === 'game' || query === 'games' || query === 'has game');
      const matchesQuery =
        !query ||
        title.includes(query) ||
        desc.includes(query) ||
        tags.some((tag) => tag.includes(query)) ||
        genre.includes(query) ||
        matchesGameQuery;
      const matchesTag =
        activeTag === 'all' ||
        (tagQuery === 'game'
          ? hasGame
          : genre.includes(tagQuery) || tags.some((tag) => tag.includes(tagQuery)));

      return matchesQuery && matchesTag;
    });

    renderFiltered(filtered);
  }

  function selectTag(tag: string): void {
    activeTag = tag;
    document.querySelectorAll<HTMLElement>('.tag-btn').forEach((button) => {
      const buttonTag = getButtonTag(button);
      button.classList.toggle('active', buttonTag.toLowerCase() === tag.toLowerCase());
    });
    filterAdventures();
  }

  async function loadAdventures(): Promise<void> {
    const request = ++catalogRequest;
    try {
      const res = await fetch('/api/adventures');
      if (!res.ok) {
        throw new Error('Failed to load adventures');
      }
      const catalog = (await res.json()) as AdventureSummary[];
      if (request !== catalogRequest) return;
      allAdventures = catalog;
      filterAdventures();
    } catch (error: unknown) {
      if (request !== catalogRequest) return;
      const message =
        error instanceof Error && error.message
          ? error.message
          : 'Please check your connection and try again.';
      renderLoadError(message);
    }
  }

  async function deployAndPlay(adventureId: string, title?: string): Promise<void> {
    if (!window.currentUser) {
      pendingDeployAdventureId = adventureId;
      window.openAuthModal?.('login');
      return;
    }

    deployModalTitle.textContent = `Launching "${title || 'Adventure'}"...`;
    deployOverlay.classList.add('show');

    try {
      const formData = new FormData();
      formData.append('name', title || 'Narratron Adventure');
      formData.append('creation_mode', 'adventure');
      formData.append('preset_adventure_id', adventureId);
      formData.append('enable_adventure_mode', 'true');

      const res = await fetch('/api/theaters/create-and-deploy', {
        method: 'POST',
        body: formData,
      });

      const data = (await res.json()) as DeployTheaterResponse;
      if (!res.ok) {
        const detail = typeof data.detail === 'string' && data.detail ? data.detail : null;
        throw new Error(detail ?? 'Failed to deploy adventure theater.');
      }

      const theaterId = data.theater_id || data.theater?.theater_id;
      if (theaterId) {
        window.location.href = `/canvas?theater_id=${encodeURIComponent(theaterId)}`;
      } else {
        window.location.href = '/deploy';
      }
    } catch (error: unknown) {
      deployOverlay.classList.remove('show');
      const message = error instanceof Error ? error.message : String(error);
      window.alert(`Could not launch adventure: ${message}`);
    }
  }

  const onSearchInput = (): void => {
    filterAdventures();
  };
  searchInput.addEventListener('input', onSearchInput);

  const tagButtons = Array.from(document.querySelectorAll<HTMLElement>('.tag-btn'));
  const tagListeners: Array<{ button: HTMLElement; handler: () => void }> = [];
  for (const button of tagButtons) {
    const handler = (): void => {
      selectTag(getButtonTag(button));
    };
    button.addEventListener('click', handler);
    tagListeners.push({ button, handler });
  }

  const previousOnAuthSuccess = window.onAuthSuccess;
  const onAuthSuccessHandler = (action?: string, data?: unknown): void => {
    void loadAdventures();
    if ((action === 'login' || action === 'register') && pendingDeployAdventureId) {
      const targetAdvId = pendingDeployAdventureId;
      pendingDeployAdventureId = null;
      const adv = allAdventures.find((item) => item.id === targetAdvId);
      const title = adv?.title ?? 'Narratron Adventure';
      void deployAndPlay(targetAdvId, title);
    }
    previousOnAuthSuccess?.(action, data);
  };
  window.onAuthSuccess = onAuthSuccessHandler;

  void loadAdventures();

  return {
    loadAdventures,
    selectTag,
    filterAdventures,
    deployAndPlay,
    destroy(): void {
      searchInput.removeEventListener('input', onSearchInput);
      for (const { button, handler } of tagListeners) {
        button.removeEventListener('click', handler);
      }
      if (window.onAuthSuccess === onAuthSuccessHandler) {
        window.onAuthSuccess = previousOnAuthSuccess;
      }
    },
  };
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => {
    initAdventuresPage();
  });
} else {
  initAdventuresPage();
}
