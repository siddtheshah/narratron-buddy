import { createTheaterSettingsController } from './theater-settings.js';

export interface ViewerCollabGuideAdapter {
  updateStatus(enabled: boolean): void;
  openGuide(): void;
  closeGuide(): void;
  isGuideOpen(): boolean;
}

export interface CreateTheaterModalsControllerOptions {
  readonly theaterId?: string | null;
  readonly getTheaterId?: () => string | null;
  // Pullout menu elements
  readonly pulloutOverlay?: HTMLElement | null;
  readonly menuLeftToggleBtn?: HTMLElement | null;
  readonly pulloutCloseBtn?: HTMLElement | null;
  readonly menuItemHowto?: HTMLElement | null;
  readonly menuItemShare?: HTMLElement | null;
  readonly menuItemClip?: HTMLElement | null;
  readonly menuItemObs?: HTMLElement | null;
  readonly menuItemTheaterBuilder?: HTMLAnchorElement | null;
  // Corner controls role visibility (optional)
  readonly suggestionsToggleBtn?: HTMLElement | null;
  readonly stickyNotesToggleBtn?: HTMLElement | null;
  // Pullout menu action targets/callbacks
  readonly shareTheaterBtn?: HTMLElement | null;
  readonly clipShareBtn?: HTMLElement | null;
  readonly obsTheaterBtn?: HTMLElement | null;
  readonly onOpenOratorHowto?: () => void;
  readonly onShareTheater?: () => void;
  readonly onOpenClipShare?: () => void;
  readonly onCopyObsLink?: () => void;
  // Viewer collaboration guide adapter (e.g., CollabBarController)
  readonly collabGuide?: ViewerCollabGuideAdapter | null;
  // Adventure mode guide modal elements
  readonly adventureGuideModal?: HTMLElement | null;
  readonly menuItemAdventureGuide?: HTMLElement | null;
  readonly adventureGuideCloseBtn?: HTMLElement | null;
  readonly adventureGuideAckBtn?: HTMLElement | null;
  readonly adventureGuideAutoOpenDelayMs?: number;
  // Theater Settings modal elements
  readonly theaterConfigModal?: HTMLElement | null;
  readonly menuItemTheaterConfig?: HTMLElement | null;
  readonly configModalCloseBtn?: HTMLButtonElement | null;
  readonly configModalDoneBtn?: HTMLButtonElement | null;
  readonly configModalReloadBtn?: HTMLButtonElement | null;
  readonly theaterConfigSearchInput?: HTMLInputElement | null;
  readonly theaterConfigSearchClearBtn?: HTMLButtonElement | null;
  readonly theaterConfigChips?: HTMLElement | null;
  readonly theaterConfigList?: HTMLElement | null;
  // External modal Escape-priority hooks
  readonly isOratorCommandOpen?: () => boolean;
  readonly closeOratorCommand?: () => void;
  readonly isMicConfigOpen?: () => boolean;
  readonly closeMicConfigModal?: () => void;
  readonly isOratorHowtoOpen?: () => boolean;
  readonly closeOratorHowtoModal?: () => void;
  readonly isClipShareOpen?: () => boolean;
  readonly closeClipShareModal?: () => void;
}

export interface TheaterModalsController {
  openPulloutMenu(): void;
  closePulloutMenu(): void;
  isPulloutMenuOpen(): boolean;
  applyOwnerMenuVisibility(isOwner: boolean, theaterIdOverride?: string | null): void;
  applyCornerControlsRoleVisibility(isOrator: boolean): void;
  updateViewerCollabStatus(enabled: boolean): void;
  openViewerCollabGuide(): void;
  closeViewerCollabGuide(): void;
  isViewerCollabGuideOpen(): boolean;
  maybeAutoOpenViewerCollabGuide(
    currentTheaterId?: string | null,
    delayMs?: number,
  ): boolean;
  openAdventureGuideModal(): void;
  closeAdventureGuideModal(): void;
  isAdventureGuideOpen(): boolean;
  initAdventureGuide(isAdventureMode: boolean, currentTheaterId?: string | null): void;
  openTheaterConfigModal(): Promise<void>;
  closeTheaterConfigModal(): void;
  isTheaterConfigOpen(): boolean;
  destroy(): void;
}

export const ADVENTURE_GUIDE_SEEN_STORAGE_KEY = 'narratron_adventure_guide_seen';

const DEFAULT_ADVENTURE_GUIDE_DELAY_MS = 450;
const DEFAULT_VIEWER_COLLAB_GUIDE_DELAY_MS = 400;

export function getAdventureGuideTheaterSeenKey(theaterId: string): string {
  return `narratron_adventure_guide_seen:${theaterId}`;
}

export function getViewerCollabGuideSeenKey(theaterId: string): string {
  return `narratron_viewer_collab_guide_seen:${theaterId}`;
}

/**
 * Coordinate the canvas pullout drawer menu, viewer collaboration guide wrappers,
 * Adventure Mode guide modal, Theater Settings modal, and Escape key handling.
 */
export function createTheaterModalsController(
  options: CreateTheaterModalsControllerOptions = {},
): TheaterModalsController {
  const {
    theaterId = null,
    getTheaterId,
    pulloutOverlay = null,
    menuLeftToggleBtn = null,
    pulloutCloseBtn = null,
    menuItemHowto = null,
    menuItemShare = null,
    menuItemClip = null,
    menuItemObs = null,
    menuItemTheaterBuilder = null,
    suggestionsToggleBtn = null,
    stickyNotesToggleBtn = null,
    shareTheaterBtn = null,
    clipShareBtn = null,
    obsTheaterBtn = null,
    onOpenOratorHowto,
    onShareTheater,
    onOpenClipShare,
    onCopyObsLink,
    collabGuide = null,
    adventureGuideModal = null,
    menuItemAdventureGuide = null,
    adventureGuideCloseBtn = null,
    adventureGuideAckBtn = null,
    adventureGuideAutoOpenDelayMs = DEFAULT_ADVENTURE_GUIDE_DELAY_MS,
    theaterConfigModal = null,
    menuItemTheaterConfig = null,
    configModalCloseBtn = null,
    configModalDoneBtn = null,
    configModalReloadBtn = null,
    theaterConfigSearchInput = null,
    theaterConfigSearchClearBtn = null,
    theaterConfigChips = null,
    theaterConfigList = null,
    isOratorCommandOpen,
    closeOratorCommand,
    isMicConfigOpen,
    closeMicConfigModal,
    isOratorHowtoOpen,
    closeOratorHowtoModal,
    isClipShareOpen,
    closeClipShareModal,
  } = options;

  let activeAdventureTheaterId: string | null = null;
  let adventureGuideAutoOpenTimer: number | null = null;
  let viewerCollabAutoOpenTimer: number | null = null;

  function resolveTheaterId(): string | null {
    if (getTheaterId) {
      return getTheaterId();
    }
    return theaterId;
  }

  // ========================================
  // Pullout Drawer Menu
  // ========================================
  function openPulloutMenu(): void {
    if (!pulloutOverlay) return;
    pulloutOverlay.classList.add('active');
    pulloutOverlay.setAttribute('aria-hidden', 'false');
  }

  function closePulloutMenu(): void {
    if (!pulloutOverlay) return;
    pulloutOverlay.classList.remove('active');
    pulloutOverlay.setAttribute('aria-hidden', 'true');
  }

  function isPulloutMenuOpen(): boolean {
    return Boolean(pulloutOverlay?.classList.contains('active'));
  }

  function applyOwnerMenuVisibility(isOwner: boolean, theaterIdOverride?: string | null): void {
    if (!menuItemTheaterBuilder) return;
    const tid = theaterIdOverride ?? resolveTheaterId();
    if (isOwner && tid) {
      menuItemTheaterBuilder.href = `/theater-editor?theater_id=${encodeURIComponent(tid)}`;
      menuItemTheaterBuilder.style.display = 'flex';
    } else {
      menuItemTheaterBuilder.style.display = 'none';
    }
  }

  function applyCornerControlsRoleVisibility(isOrator: boolean): void {
    const displayValue = isOrator ? 'flex' : 'none';
    if (suggestionsToggleBtn) {
      suggestionsToggleBtn.style.display = displayValue;
    }
    if (stickyNotesToggleBtn) {
      stickyNotesToggleBtn.style.display = displayValue;
    }
  }

  const onPulloutBackdropClick = (event: MouseEvent): void => {
    if (event.target === pulloutOverlay) {
      closePulloutMenu();
    }
  };

  const onMenuItemHowtoClick = (): void => {
    closePulloutMenu();
    onOpenOratorHowto?.();
  };

  const onMenuItemShareClick = (): void => {
    closePulloutMenu();
    if (onShareTheater) {
      onShareTheater();
    } else {
      shareTheaterBtn?.click();
    }
  };

  const onMenuItemClipClick = (): void => {
    closePulloutMenu();
    if (onOpenClipShare) {
      onOpenClipShare();
    } else {
      clipShareBtn?.click();
    }
  };

  const onMenuItemObsClick = (): void => {
    closePulloutMenu();
    if (onCopyObsLink) {
      onCopyObsLink();
    } else {
      obsTheaterBtn?.click();
    }
  };

  menuLeftToggleBtn?.addEventListener('click', openPulloutMenu);
  pulloutCloseBtn?.addEventListener('click', closePulloutMenu);
  pulloutOverlay?.addEventListener('click', onPulloutBackdropClick);
  menuItemHowto?.addEventListener('click', onMenuItemHowtoClick);
  menuItemShare?.addEventListener('click', onMenuItemShareClick);
  menuItemClip?.addEventListener('click', onMenuItemClipClick);
  menuItemObs?.addEventListener('click', onMenuItemObsClick);

  // ========================================
  // Viewer Collaboration Guide Modal
  // ========================================
  function updateViewerCollabStatus(enabled: boolean): void {
    collabGuide?.updateStatus(enabled);
  }

  function openViewerCollabGuide(): void {
    collabGuide?.openGuide();
  }

  function closeViewerCollabGuide(): void {
    collabGuide?.closeGuide();
  }

  function isViewerCollabGuideOpen(): boolean {
    return Boolean(collabGuide?.isGuideOpen());
  }

  function maybeAutoOpenViewerCollabGuide(
    currentTheaterId?: string | null,
    delayMs = DEFAULT_VIEWER_COLLAB_GUIDE_DELAY_MS,
  ): boolean {
    const tid = currentTheaterId ?? resolveTheaterId();
    if (!tid) return false;
    const storageKey = getViewerCollabGuideSeenKey(tid);
    if (localStorage.getItem(storageKey)) {
      return false;
    }
    if (viewerCollabAutoOpenTimer !== null) {
      window.clearTimeout(viewerCollabAutoOpenTimer);
    }
    viewerCollabAutoOpenTimer = window.setTimeout(() => {
      viewerCollabAutoOpenTimer = null;
      openViewerCollabGuide();
    }, delayMs);
    return true;
  }

  // ========================================
  // Adventure Mode Guide Modal
  // ========================================
  function openAdventureGuideModal(): void {
    if (!adventureGuideModal) return;
    closePulloutMenu();
    adventureGuideModal.classList.add('active');
    adventureGuideModal.setAttribute('aria-hidden', 'false');
  }

  function closeAdventureGuideModal(): void {
    if (!adventureGuideModal) return;
    adventureGuideModal.classList.remove('active');
    adventureGuideModal.setAttribute('aria-hidden', 'true');
    const tid = resolveTheaterId() || activeAdventureTheaterId || 'default';
    localStorage.setItem(ADVENTURE_GUIDE_SEEN_STORAGE_KEY, 'true');
    localStorage.setItem(getAdventureGuideTheaterSeenKey(tid), 'true');
  }

  function isAdventureGuideOpen(): boolean {
    return Boolean(adventureGuideModal?.classList.contains('active'));
  }

  function initAdventureGuide(isAdventureMode: boolean, currentTheaterId?: string | null): void {
    if (menuItemAdventureGuide) {
      menuItemAdventureGuide.style.display = isAdventureMode ? 'flex' : 'none';
    }

    if (!isAdventureMode) return;

    const tid = currentTheaterId || resolveTheaterId() || 'default';
    activeAdventureTheaterId = tid;
    const hasSeen =
      localStorage.getItem(ADVENTURE_GUIDE_SEEN_STORAGE_KEY) === 'true' ||
      localStorage.getItem(getAdventureGuideTheaterSeenKey(tid)) === 'true';

    if (!hasSeen) {
      if (adventureGuideAutoOpenTimer !== null) {
        window.clearTimeout(adventureGuideAutoOpenTimer);
      }
      adventureGuideAutoOpenTimer = window.setTimeout(() => {
        adventureGuideAutoOpenTimer = null;
        openAdventureGuideModal();
      }, adventureGuideAutoOpenDelayMs);
    }
  }

  const onAdventureGuideBackdropClick = (event: MouseEvent): void => {
    if (event.target === adventureGuideModal) {
      closeAdventureGuideModal();
    }
  };

  menuItemAdventureGuide?.addEventListener('click', openAdventureGuideModal);
  adventureGuideCloseBtn?.addEventListener('click', closeAdventureGuideModal);
  adventureGuideAckBtn?.addEventListener('click', closeAdventureGuideModal);
  adventureGuideModal?.addEventListener('click', onAdventureGuideBackdropClick);

  // ========================================
  // Theater Settings Modal
  // ========================================
  const theaterSettings = createTheaterSettingsController({
    getTheaterId: resolveTheaterId,
    searchInput: theaterConfigSearchInput,
    searchClearBtn: theaterConfigSearchClearBtn,
    chipsContainer: theaterConfigChips,
    listContainer: theaterConfigList,
    reloadBtn: configModalReloadBtn,
    closeBtn: configModalCloseBtn,
    doneBtn: configModalDoneBtn,
  });

  async function openTheaterConfigModal(): Promise<void> {
    if (!theaterConfigModal) return;
    closePulloutMenu();
    theaterConfigModal.classList.add('active');
    theaterConfigModal.setAttribute('aria-hidden', 'false');
    await theaterSettings.load();
  }

  function closeTheaterConfigModal(): void {
    if (!theaterConfigModal || theaterSettings.hasPendingSaves()) return;
    theaterConfigModal.classList.remove('active');
    theaterConfigModal.setAttribute('aria-hidden', 'true');
  }

  function isTheaterConfigOpen(): boolean {
    return Boolean(theaterConfigModal?.classList.contains('active'));
  }

  const onMenuItemTheaterConfigClick = (): void => {
    void openTheaterConfigModal();
  };

  const onTheaterConfigBackdropClick = (event: MouseEvent): void => {
    if (event.target === theaterConfigModal) {
      closeTheaterConfigModal();
    }
  };

  menuItemTheaterConfig?.addEventListener('click', onMenuItemTheaterConfigClick);
  configModalCloseBtn?.addEventListener('click', closeTheaterConfigModal);
  configModalDoneBtn?.addEventListener('click', closeTheaterConfigModal);
  theaterConfigModal?.addEventListener('click', onTheaterConfigBackdropClick);

  // ========================================
  // Global Escape Key Handling
  // ========================================
  const onDocumentKeyDown = (event: KeyboardEvent): void => {
    if (event.key !== 'Escape') return;

    if (isOratorCommandOpen?.()) {
      closeOratorCommand?.();
    } else if (isPulloutMenuOpen()) {
      closePulloutMenu();
    } else if (isMicConfigOpen?.()) {
      closeMicConfigModal?.();
    } else if (isOratorHowtoOpen?.()) {
      closeOratorHowtoModal?.();
    } else if (isViewerCollabGuideOpen()) {
      closeViewerCollabGuide();
    } else if (isAdventureGuideOpen()) {
      closeAdventureGuideModal();
    } else if (isTheaterConfigOpen()) {
      closeTheaterConfigModal();
    } else if (isClipShareOpen?.()) {
      closeClipShareModal?.();
    }
  };

  document.addEventListener('keydown', onDocumentKeyDown);

  return {
    openPulloutMenu,
    closePulloutMenu,
    isPulloutMenuOpen,
    applyOwnerMenuVisibility,
    applyCornerControlsRoleVisibility,
    updateViewerCollabStatus,
    openViewerCollabGuide,
    closeViewerCollabGuide,
    isViewerCollabGuideOpen,
    maybeAutoOpenViewerCollabGuide,
    openAdventureGuideModal,
    closeAdventureGuideModal,
    isAdventureGuideOpen,
    initAdventureGuide,
    openTheaterConfigModal,
    closeTheaterConfigModal,
    isTheaterConfigOpen,
    destroy: () => {
      if (adventureGuideAutoOpenTimer !== null) {
        window.clearTimeout(adventureGuideAutoOpenTimer);
        adventureGuideAutoOpenTimer = null;
      }
      if (viewerCollabAutoOpenTimer !== null) {
        window.clearTimeout(viewerCollabAutoOpenTimer);
        viewerCollabAutoOpenTimer = null;
      }
      theaterSettings.destroy();
      menuLeftToggleBtn?.removeEventListener('click', openPulloutMenu);
      pulloutCloseBtn?.removeEventListener('click', closePulloutMenu);
      pulloutOverlay?.removeEventListener('click', onPulloutBackdropClick);
      menuItemHowto?.removeEventListener('click', onMenuItemHowtoClick);
      menuItemShare?.removeEventListener('click', onMenuItemShareClick);
      menuItemClip?.removeEventListener('click', onMenuItemClipClick);
      menuItemObs?.removeEventListener('click', onMenuItemObsClick);
      menuItemAdventureGuide?.removeEventListener('click', openAdventureGuideModal);
      adventureGuideCloseBtn?.removeEventListener('click', closeAdventureGuideModal);
      adventureGuideAckBtn?.removeEventListener('click', closeAdventureGuideModal);
      adventureGuideModal?.removeEventListener('click', onAdventureGuideBackdropClick);
      menuItemTheaterConfig?.removeEventListener('click', onMenuItemTheaterConfigClick);
      configModalCloseBtn?.removeEventListener('click', closeTheaterConfigModal);
      configModalDoneBtn?.removeEventListener('click', closeTheaterConfigModal);
      theaterConfigModal?.removeEventListener('click', onTheaterConfigBackdropClick);
      document.removeEventListener('keydown', onDocumentKeyDown);
    },
  };
}
