// Passive HTML game panels and rendered SVG canvases with optional local preview.
import {
  createLocalGame,
  type GameClientProgram,
  type GamePermission,
  type GameRecord,
  type LocalGameRuntime,
  type LocalGameSnapshot,
  type RenderedGameAction,
  type RenderedGameNode,
} from './game-runtime.js';
import { createPanelFrame, updatePanelFrame } from './game-panel.js';

export interface GamePlacement {
  readonly left_pct?: number;
  readonly top_pct?: number;
}

export interface GamePayload {
  readonly definition_hash: string;
  readonly revision: number;
  readonly headless?: boolean;
  readonly state?: GameRecord;
  readonly view?: readonly RenderedGameNode[];
  readonly rendered_canvas?: RenderedGameNode | null;
  readonly panel_html?: string;
  readonly panel_assets?: Readonly<Record<string, string>>;
  readonly client?: GameClientProgram | null;
  readonly error?: string;
  readonly placement?: GamePlacement | null;
  readonly canvas_revision?: number;
  readonly shortcuts?: readonly GameShortcut[];
  readonly shortcut_keys?: readonly string[];
}

interface GameShortcut {
  readonly id: string;
  readonly key: string;
  readonly label: string;
  readonly action: RenderedGameAction;
}

export interface GameRendererOptions {
  readonly container: HTMLElement;
  readonly toggleButton: HTMLElement;
  readonly actionUrl: () => string;
  readonly canEdit: () => boolean;
  readonly canContribute?: () => boolean;
  readonly refresh: () => void | Promise<void>;
  readonly canMove?: () => boolean;
  readonly stylesheetUrl?: string;
  readonly initiallyOpen?: boolean;
  readonly embedded?: boolean;
  readonly beforeOpen?: () => void | Promise<void>;
  readonly onPendingChange?: (pending: boolean) => void;
  readonly onMove?: (placement: { left_pct: number; top_pct: number }) => void | Promise<void>;
  readonly keyboardCanvas?: HTMLElement | null;
  readonly canvasSceneContainer?: HTMLElement | null;
  readonly onOpenCanvasPage?: () => Promise<void>;
  readonly onCloseCanvasPage?: () => Promise<boolean | void>;
  readonly canOpenCanvasPage?: () => boolean;
}

export interface GameRenderer {
  close(): void;
  render(next?: GamePayload | null, canvasPage?: string | false | null): void;
}

interface DraftEntry {
  readonly name: string;
  readonly arguments: GameRecord;
}

interface HtmlPanelHost {
  readonly key: string;
  readonly panel: HTMLElement;
  readonly controls: HTMLDivElement;
  readonly frame: HTMLIFrameElement;
  readonly feedback: HTMLDivElement;
}

const SVG_TAGS: Readonly<Record<string, string>> = {
  svg: 'svg',
  g: 'g',
  path: 'path',
  rect: 'rect',
  circle: 'circle',
  ellipse: 'ellipse',
  line: 'line',
  polyline: 'polyline',
  polygon: 'polygon',
  svg_text: 'text',
  tspan: 'tspan',
  defs: 'defs',
  linearGradient: 'linearGradient',
  radialGradient: 'radialGradient',
  stop: 'stop',
  clipPath: 'clipPath',
  mask: 'mask',
  symbol: 'symbol',
};

const ATTRIBUTES = new Set([
  'viewBox',
  'preserveAspectRatio',
  'x',
  'y',
  'x1',
  'y1',
  'x2',
  'y2',
  'dx',
  'dy',
  'width',
  'height',
  'cx',
  'cy',
  'r',
  'rx',
  'ry',
  'fx',
  'fy',
  'fr',
  'd',
  'points',
  'fill',
  'fill-opacity',
  'fill-rule',
  'stroke',
  'stroke-width',
  'stroke-opacity',
  'stroke-linecap',
  'stroke-linejoin',
  'stroke-dasharray',
  'stroke-dashoffset',
  'stroke-miterlimit',
  'opacity',
  'transform',
  'text-anchor',
  'dominant-baseline',
  'font-size',
  'font-weight',
  'font-family',
  'letter-spacing',
  'offset',
  'stop-color',
  'stop-opacity',
  'gradientUnits',
  'gradientTransform',
  'spreadMethod',
  'clipPathUnits',
  'maskUnits',
  'maskContentUnits',
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isGamePayload(value: unknown): value is GamePayload {
  return (
    isRecord(value) &&
    typeof value.definition_hash === 'string' &&
    typeof value.revision === 'number'
  );
}

function errorMessage(failure: unknown, fallback: string): string {
  if (failure instanceof Error && failure.message) {
    return failure.message;
  }
  return fallback;
}

export function createGameRenderer({
  container,
  toggleButton,
  actionUrl,
  canEdit,
  canContribute = () => false,
  refresh,
  canMove = () => canEdit() || canContribute(),
  stylesheetUrl = '/static/css/game-renderer.css?v=13',
  initiallyOpen = false,
  embedded = false,
  beforeOpen = async () => {},
  onPendingChange = () => {},
  onMove = () => {},
  keyboardCanvas = null,
  canvasSceneContainer = null,
  onOpenCanvasPage,
  onCloseCanvasPage,
  canOpenCanvasPage = canEdit,
}: GameRendererOptions): GameRenderer {
  const stylesheet = document.createElement('link');
  stylesheet.rel = 'stylesheet';
  stylesheet.href = stylesheetUrl;
  document.head.append(stylesheet);

  let game: GamePayload | null = null;
  let pending = false;
  let error = '';
  let signature = '';
  let canvasSceneSignature = '';
  let open = initiallyOpen;
  // A viewBox selects the shared game page. False means another page is selected.
  let canvasPage: string | false | null = null;
  let opening = false;
  let closing = false;
  let openRequest = 0;
  let unseenUpdate = false;
  let highlightUntil = 0;
  let highlightTimer: number | null = null;
  let latestLeft = 50;
  let latestTop = 50;
  let localPlacement: { left_pct: number; top_pct: number } | null = null;
  let activePointerId: number | null = null;
  let startX = 0;
  let startY = 0;
  let startLeft = 0;
  let startTop = 0;
  let local: LocalGameRuntime | null = null;
  let draft: DraftEntry[] = [];
  let draftViews: LocalGameSnapshot[] = [];
  let draftPermission = '';
  let panelFrame: HTMLIFrameElement | null = null;
  let htmlPanelHost: HtmlPanelHost | null = null;
  let panelFrameReady = false;
  let panelPendingUpdate: { parameters: GameRecord; actions: Readonly<Record<string, boolean>> } | null = null;
  let panelActions = new Map<string, RenderedGameAction>();
  let keyboardReleased = false;
  let canvasPointerActive = false;
  const canvasCommands = canvasSceneContainer ? document.createElement('div') : null;
  if (canvasCommands) canvasCommands.className = 'game-canvas-commands';
  const keyLabels: Record<string, string> = {
    ArrowUp: '↑', ArrowDown: '↓', ArrowLeft: '←', ArrowRight: '→', ' ': 'Space',
  };
  const isHeadlessGame = (): boolean => Boolean(game?.headless);
  const isCanvasGame = (): boolean => !isHeadlessGame() && game?.rendered_canvas !== undefined;
  const keyboardEnabled = (): boolean =>
    Boolean(game?.shortcuts) && !isHeadlessGame() && (!isCanvasGame() || open);
  const interactive = 'a, button, input, select, textarea, iframe, [contenteditable], [tabindex], [role="button"], [role="slider"]';
  if (keyboardCanvas) {
    keyboardCanvas.addEventListener('pointerdown', (event) => {
      canvasPointerActive = true;
      if (!keyboardEnabled() || event.button !== 0 || !(event.target instanceof Element)) return;
      const control = event.target.closest(interactive);
      if (!container.contains(event.target) && (!control || control === keyboardCanvas)) {
        keyboardCanvas.focus({ preventScroll: true });
      }
    }, true);
    container.addEventListener('pointerdown', (event) => {
      if (game?.shortcuts && event.button === 0 && event.target instanceof Element &&
          event.target.closest(interactive) === container) {
        container.focus({ preventScroll: true });
      }
    }, true);
    for (const eventName of ['pointerup', 'pointercancel', 'blur']) {
      window.addEventListener(eventName, () => { canvasPointerActive = false; }, true);
    }
    window.addEventListener('keydown', (event) => {
      if (!game?.shortcuts || !keyboardEnabled() || !(event.target instanceof Element)) return;
      const target = event.target;
      const panelFocused = open && (target === container ||
        (container.contains(target) && target.closest(interactive) === container));
      if (target !== keyboardCanvas && !panelFocused) return;
      if (event.key === 'Escape') {
        keyboardReleased = true;
        return;
      }
      if (keyboardReleased || event.defaultPrevented || event.isComposing ||
          event.shiftKey || event.altKey || event.ctrlKey || event.metaKey ||
          document.hidden || activePointerId !== null || canvasPointerActive) return;
      const key = event.key.length === 1 ? event.key.toLowerCase() : event.key;
      const shortcut = game.shortcuts.find((item) => item.key === key);
      if (!shortcut || !canAct(shortcut.action)) {
        // A blocked game direction must not fall through to canvas history.
        if (game.shortcut_keys?.includes(key)) event.stopImmediatePropagation();
        return;
      }
      event.preventDefault();
      event.stopImmediatePropagation();
      if (!event.repeat) void send(shortcut.action, false, shortcut.id);
    }, true);
  }

  window.addEventListener('message', (event: MessageEvent<unknown>) => {
    if (!panelFrame || event.source !== panelFrame.contentWindow) return;
    const data = event.data;
    if (!isRecord(data)) return;
    if (data.type === 'game-panel-action' && typeof data.id === 'string') {
      const action = panelActions.get(data.id);
      if (action) {
        if (isRecord(data.fields)) {
          const mergedArgs: GameRecord = { ...action.arguments };
          let count = 0;
          for (const [key, raw] of Object.entries(data.fields)) {
            if (count >= 16) break;
            if (key === '__proto__' || key === 'constructor' || key === 'prototype') continue;
            if (typeof raw === 'string') {
              if (raw.length > 1000) return;
              Object.defineProperty(mergedArgs, key, {
                value: raw,
                enumerable: true,
                configurable: true,
              });
              count += 1;
            } else if (typeof raw === 'number' && Number.isFinite(raw)) {
              Object.defineProperty(mergedArgs, key, {
                value: raw,
                enumerable: true,
                configurable: true,
              });
              count += 1;
            } else if (typeof raw === 'boolean') {
              Object.defineProperty(mergedArgs, key, {
                value: raw,
                enumerable: true,
                configurable: true,
              });
              count += 1;
            } else if (raw === null) {
              Object.defineProperty(mergedArgs, key, {
                value: null,
                enumerable: true,
                configurable: true,
              });
              count += 1;
            }
          }
          void send({ ...action, arguments: mergedArgs });
        } else {
          void send(action);
        }
      }
    } else if (data.type === 'game-panel-ready') {
      panelFrameReady = true;
      if (panelPendingUpdate !== null) {
        updatePanelFrame(panelFrame, panelPendingUpdate.parameters, panelPendingUpdate.actions);
        panelPendingUpdate = null;
      }
    } else if (data.type === 'game-panel-key') {
      if (data.eventType !== 'keydown' && data.eventType !== 'keyup') return;
      panelFrame.dispatchEvent(
        new KeyboardEvent(data.eventType, {
          key: typeof data.key === 'string' ? data.key : '',
          code: typeof data.code === 'string' ? data.code : '',
          location: Number(data.location) || 0,
          altKey: Boolean(data.altKey),
          ctrlKey: Boolean(data.ctrlKey),
          shiftKey: Boolean(data.shiftKey),
          metaKey: Boolean(data.metaKey),
          repeat: Boolean(data.repeat),
          bubbles: true,
          cancelable: true,
          composed: true,
        }),
      );
    } else if (data.type === 'game-panel-blur') {
      requestAnimationFrame(() => {
        if (!document.hasFocus()) window.dispatchEvent(new Event('blur'));
      });
    }
  });

  function clearDraft(): void {
    draft = [];
    draftViews = [];
    draftPermission = '';
  }

  function currentView(): readonly RenderedGameNode[] {
    if (draftViews.length) {
      return draftViews[draftViews.length - 1].view;
    }
    return game?.view ?? [];
  }

  function explore(action: RenderedGameAction): void {
    if (!game || !local) return;
    if (draft.length >= 64) {
      throw new Error('Commit or discard these changes before continuing.');
    }
    const state = draftViews.length ? draftViews[draftViews.length - 1].state : (game.state ?? {});
    const result = local.apply(state, action);
    draft.push({ name: action.name, arguments: action.arguments });
    draftViews.push(result);
    draftPermission = JSON.stringify([canEdit(), Boolean(canContribute())]);
  }

  function canAct(action: RenderedGameAction | null | undefined): boolean {
    if (!action) return false;
    if (canEdit()) return true;
    return action.permission === 'contributor' && Boolean(canContribute());
  }

  function highlightUpdate(): void {
    highlightUntil = Date.now() + 2400;
    if (highlightTimer !== null) {
      window.clearTimeout(highlightTimer);
    }
    highlightTimer = window.setTimeout(() => {
      highlightUntil = 0;
      highlightTimer = null;
      container.querySelector('.game-panel')?.classList.remove('game-panel-updated');
    }, 2400);
  }

  function close(): void {
    openRequest++;
    opening = false;
    open = false;
    draw();
    if (game?.shortcuts && !isCanvasGame()) keyboardCanvas?.focus({ preventScroll: true });
  }

  toggleButton.addEventListener('click', async (event: MouseEvent) => {
    event.stopPropagation();
    if (!game || closing || isHeadlessGame()) return;
    if (open || opening) {
      if (isCanvasGame() && typeof canvasPage === 'string' && onCloseCanvasPage && canOpenCanvasPage()) {
        const request = ++openRequest;
        opening = false;
        closing = true;
        try {
          const closed = await onCloseCanvasPage();
          if (request !== openRequest || !game) return;
          if (closed === false) close();
        } catch (failure: unknown) {
          if (request === openRequest) {
            error = errorMessage(failure, 'Could not close game.');
          }
        } finally {
          if (request === openRequest) {
            closing = false;
            draw();
          }
        }
        return;
      }
      close();
      return;
    }
    const request = ++openRequest;
    opening = true;
    try {
      if (isCanvasGame() && canvasPage === false && onOpenCanvasPage && canOpenCanvasPage()) {
        await onOpenCanvasPage();
        return;
      }
      await beforeOpen();
      if (request !== openRequest || !game) return;
      open = true;
      keyboardReleased = false;
      if (unseenUpdate) {
        unseenUpdate = false;
        highlightUpdate();
      }
    } catch (failure: unknown) {
      if (request === openRequest) {
        error = errorMessage(failure, 'Could not open game.');
      }
    } finally {
      if (request === openRequest) {
        opening = false;
        draw();
        if (open && game?.shortcuts) {
          (isCanvasGame() ? keyboardCanvas : container)?.focus({ preventScroll: true });
        }
      }
    }
  });

  toggleButton.addEventListener('pointerdown', (event: PointerEvent) => event.stopPropagation());

  async function send(action: RenderedGameAction, committing = false, bindingId?: string): Promise<void> {
    if (!game || pending || !canAct(action) || (!game.view && !(open && game.rendered_canvas))) return;
    if (action.confirmation && !window.confirm(action.confirmation)) return;
    const transition = game.client?.transitions[action.name];
    if (!committing && local && transition && (!transition.triggering || transition.preview)) {
      try {
        explore(action);
        error = '';
      } catch (failure: unknown) {
        error = errorMessage(failure, '');
      }
      draw();
      return;
    }
    pending = true;
    onPendingChange(true);
    error = '';
    const revision = game.revision;
    const definitionHash = game.definition_hash;
    draw();
    try {
      const response = await fetch(actionUrl(), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: action.name,
          arguments: action.arguments,
          revision,
          draft: committing ? draft.slice(0, -1) : draft,
          ...(bindingId ? { binding_id: bindingId, definition_hash: definitionHash } : {}),
          ...(game.canvas_revision !== undefined
            ? { canvas_revision: game.canvas_revision }
            : {}),
        }),
      });
      const result: unknown = await response.json();
      if (!response.ok) {
        const detail =
          isRecord(result) && typeof result.detail === 'string' ? result.detail : 'Action rejected.';
        throw new Error(detail);
      }
      if (
        game?.definition_hash === definitionHash &&
        isGamePayload(result) &&
        result.revision >= game.revision
      ) {
        game = result;
        clearDraft();
      }
    } catch (failure: unknown) {
      error = errorMessage(failure, 'Could not submit action.');
      if (game?.definition_hash === definitionHash) clearDraft();
    } finally {
      pending = false;
      onPendingChange(false);
      draw();
      void refresh();
    }
  }

  function renderSvgSceneNode(node: RenderedGameNode, depth = 0): Node {
    if (!Object.hasOwn(SVG_TAGS, node.kind) || depth > 12) return document.createTextNode('');
    const element = document.createElementNS('http://www.w3.org/2000/svg', SVG_TAGS[node.kind]);
    element.setAttribute('class', `game-node game-${node.kind}`);
    const props = node.props;
    if (props.id) element.dataset.gameId = String(props.id);
    if (props.src && node.kind === 'svg') element.dataset.gameSvg = String(props.src);
    if (props.label) element.setAttribute('aria-label', String(props.label));
    if (props.text !== undefined) element.textContent = String(props.text);
    for (const [name, value] of Object.entries(props)) {
      const maxAttrLength = name === 'd' || name === 'points' ? 10000 : 200;
      if (
        ATTRIBUTES.has(name) &&
        String(value).length <= maxAttrLength &&
        !/url\s*\(|[<>{}\\]/i.test(String(value))
      ) {
        element.setAttribute(name, String(value));
      }
    }
    (node.children || []).forEach((child) => element.append(renderSvgSceneNode(child, depth + 1)));
    return element;
  }

  function message(text: string, className: string): HTMLParagraphElement {
    const element = document.createElement('p');
    element.className = className;
    element.textContent = text;
    return element;
  }

  function resetHtmlPanelHost(): void {
    htmlPanelHost = null;
    panelFrame = null;
    panelFrameReady = false;
    panelPendingUpdate = null;
  }

  function createPanelShell(): { panel: HTMLElement; controls: HTMLDivElement } {
    const panel = document.createElement('section');
    panel.className = 'game-panel';
    for (const eventName of ['pointerdown', 'pointermove', 'pointerup', 'click', 'dblclick', 'wheel']) {
      panel.addEventListener(eventName, (e: Event) => e.stopPropagation());
    }

    const controls = document.createElement('div');
    controls.className = 'game-panel-controls a2ui-surface-controls';

    const moveBtn = document.createElement('button');
    moveBtn.type = 'button';
    moveBtn.className = 'game-panel-control game-move a2ui-surface-control a2ui-move';
    moveBtn.title = 'Drag to reposition';
    moveBtn.setAttribute('aria-label', 'Drag to reposition this game');
    moveBtn.textContent = '⠿';
    moveBtn.style.touchAction = 'none';
    controls.append(moveBtn);

    panel.addEventListener('pointerdown', (event: PointerEvent) => {
      // Only the outer padding and move control are drag handles.
      if (
        event.target !== panel &&
        (!(event.target instanceof Node) || !moveBtn.contains(event.target))
      ) {
        return;
      }
      if (event.button !== 0 || activePointerId !== null || !canMove()) return;
      activePointerId = event.pointerId;
      startX = event.clientX;
      startY = event.clientY;
      startLeft = latestLeft;
      startTop = latestTop;
      moveBtn.classList.add('dragging');
      panel.classList.add('dragging');
      panel.setPointerCapture(event.pointerId);
      event.preventDefault();
      event.stopPropagation();
    });

    panel.addEventListener('pointermove', (event: PointerEvent) => {
      if (event.pointerId !== activePointerId) return;
      const rect = container.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      latestLeft = Math.max(2, Math.min(98, startLeft + ((event.clientX - startX) / rect.width) * 100));
      latestTop = Math.max(2, Math.min(98, startTop + ((event.clientY - startY) / rect.height) * 100));
      panel.style.left = `${latestLeft}%`;
      panel.style.top = `${latestTop}%`;
      event.stopPropagation();
    });

    const finishDrag = async (event: PointerEvent): Promise<void> => {
      if (event.pointerId !== activePointerId) return;
      activePointerId = null;
      moveBtn.classList.remove('dragging');
      panel.classList.remove('dragging');
      if (panel.hasPointerCapture(event.pointerId)) {
        panel.releasePointerCapture(event.pointerId);
      }
      event.stopPropagation();
      if (event.type !== 'pointerup') {
        latestLeft = startLeft;
        latestTop = startTop;
        panel.style.left = `${latestLeft}%`;
        panel.style.top = `${latestTop}%`;
        return;
      }
      if (latestLeft === startLeft && latestTop === startTop) return;
      if (!canEdit()) {
        localPlacement = { left_pct: latestLeft, top_pct: latestTop };
        return;
      }
      try {
        await onMove({ left_pct: latestLeft, top_pct: latestTop });
      } catch (failure: unknown) {
        console.error('Could not persist game panel position:', failure);
      }
    };

    panel.addEventListener('pointerup', finishDrag);
    panel.addEventListener('pointercancel', finishDrag);
    panel.addEventListener('lostpointercapture', finishDrag);
    return { panel, controls };
  }

  function syncPanelShell(panel: HTMLElement, controls: HTMLDivElement): void {
    panel.classList.toggle('game-panel-updated', open && Date.now() < highlightUntil);
    panel.setAttribute('aria-busy', String(pending));
    if (!panel.classList.contains('dragging')) {
      panel.style.left = `${latestLeft}%`;
      panel.style.top = `${latestTop}%`;
    }
    const movable = canMove();
    panel.classList.toggle('game-panel-editable', movable);
    panel.classList.toggle('a2ui-surface-editable', movable);
    if (movable) {
      if (controls.parentElement !== panel) panel.prepend(controls);
    } else {
      controls.remove();
    }
  }

  function populateFeedback(
    feedbackTarget: Element,
    shortcuts: readonly GameShortcut[] | undefined,
  ): void {
    if (!game) return;
    if (keyboardCanvas && shortcuts?.length) {
      feedbackTarget.append(
        message(
          shortcuts.map(({ key, label }) => `${keyLabels[key] || key} ${label}`).join(' · '),
          'game-message',
        ),
      );
    }
    if (draft.length) {
      const controls = document.createElement('div');
      controls.className = 'game-node game-column game-draft-controls';
      const last = draft[draft.length - 1];
      const ready = Boolean(game.client?.transitions[last.name]?.triggering);
      const status = message(
        ready
          ? 'Move previewed · submit to confirm.'
          : 'Exploring · changes are private until submitted.',
        'game-message',
      );
      status.setAttribute('role', 'status');
      controls.append(status);
      const actions = document.createElement('div');
      actions.className = 'game-node game-row game-draft-actions';
      const createDraftButton = (
        btnLabel: string,
        callback: () => void,
      ): HTMLButtonElement => {
        const element = document.createElement('button');
        element.className = 'game-node game-button';
        element.textContent = btnLabel;
        element.disabled = pending;
        element.addEventListener('click', callback);
        actions.append(element);
        return element;
      };
      const permission: GamePermission =
        draftPermission === '[false,true]' ? 'contributor' : 'orator';
      const submit = createDraftButton('Submit', () => {
        void send({ ...last, permission }, true);
      });
      submit.disabled = pending || !ready;
      submit.classList.toggle('game-submit-ready', ready);
      createDraftButton('Undo', () => {
        draft.pop();
        draftViews.pop();
        error = '';
        draw();
      });
      createDraftButton('Discard changes', () => {
        clearDraft();
        error = '';
        draw();
      });
      controls.append(actions);
      feedbackTarget.append(controls);
    }
    if (!canEdit()) {
      const note = canContribute()
        ? 'Contributor mode · collaboration-enabled actions are unlocked.'
        : 'Read-only · the active orator controls the game.';
      feedbackTarget.append(message(note, 'game-message'));
    }
    if (error || game.error) {
      const alert = message(error || game.error || '', 'game-error');
      alert.setAttribute('role', 'alert');
      feedbackTarget.append(alert);
    }
  }

  function draw(): void {
    panelActions = new Map<string, RenderedGameAction>();
    const headlessGame = isHeadlessGame();
    const canvasGame = isCanvasGame();
    if (embedded) open = Boolean(game) && !headlessGame;
    if (!game || headlessGame) open = false;
    toggleButton.hidden = !game || headlessGame;
    toggleButton.setAttribute('aria-expanded', String(open));
    const controlledSurface = canvasGame ? canvasSceneContainer : container;
    if (controlledSurface?.id) toggleButton.setAttribute('aria-controls', controlledSurface.id);
    const hasError = Boolean(error || game?.error);
    toggleButton.dataset.gameError = String(hasError);
    toggleButton.dataset.gameUpdated = String(unseenUpdate && !open);
    const label = `Toggle game${canvasGame ? ' canvas' : ''}${hasError ? ' — game error' : ''}`;
    toggleButton.setAttribute('aria-label', unseenUpdate ? `${label} — new update` : label);
    toggleButton.title = hasError
      ? 'Game error — click to view details'
      : unseenUpdate
        ? 'Game updated — click to view'
        : open
          ? `Close game${canvasGame ? ' canvas' : ''}`
          : `Open game${canvasGame ? ' canvas' : ''}`;
    container.hidden = !game || !open || canvasGame || headlessGame;
    const shortcuts = game?.shortcuts?.filter((shortcut) => canAct(shortcut.action));
    if (keyboardCanvas) {
      if (keyboardEnabled()) {
        keyboardCanvas.tabIndex = 0;
        if (!canvasGame) container.tabIndex = -1;
      } else {
        keyboardCanvas.removeAttribute('tabindex');
      }
      if (!keyboardEnabled() || canvasGame) {
        container.removeAttribute('tabindex');
      }
    }
    if (canvasSceneContainer && canvasCommands) {
      const scene = open ? game?.rendered_canvas : null;
      const sceneSignature = scene ? JSON.stringify([scene, canvasPage]) : '';
      if (sceneSignature !== canvasSceneSignature) {
        canvasSceneSignature = sceneSignature;
        const root = scene ? renderSvgSceneNode(scene) : null;
        if (root instanceof SVGElement && typeof canvasPage === 'string') {
          root.setAttribute('viewBox', canvasPage);
          root.setAttribute('preserveAspectRatio', 'xMidYMid meet');
        }
        canvasSceneContainer.replaceChildren(...(root ? [root] : []));
      }
      canvasSceneContainer.hidden = !open || !canvasGame;
      if (open && canvasGame) {
        const controls = (shortcuts ?? []).map((shortcut) => {
          const button = document.createElement('button');
          button.type = 'button';
          button.textContent = shortcut.label;
          button.title = keyLabels[shortcut.key] || shortcut.key;
          button.disabled = pending;
          button.addEventListener('click', () => {
            keyboardCanvas?.focus({ preventScroll: true });
            void send(shortcut.action, false, shortcut.id);
          });
          return button;
        });
        canvasCommands.replaceChildren(...controls);
        if (hasError) {
          const alert = message(error || game?.error || '', 'game-error');
          alert.setAttribute('role', 'alert');
          canvasCommands.append(alert);
        }
        canvasSceneContainer.append(canvasCommands);
      } else {
        canvasCommands.remove();
      }
    }
    if (!game || canvasGame || headlessGame) {
      resetHtmlPanelHost();
      container.replaceChildren();
      return;
    }

    if (typeof game.panel_html === 'string') {
      const root = currentView()[0];
      for (const node of root?.children || []) {
        if (node.action && typeof node.props?.id === 'string') {
          panelActions.set(node.props.id, node.action);
        }
      }
      const parameters = root?.props || {};
      const actionStates = Object.fromEntries(
        [...panelActions].map(([id, action]) => [id, !pending && canAct(action)]),
      );
      const key = `${game.definition_hash}\0${game.panel_html}`;
      if (htmlPanelHost && htmlPanelHost.key === key && htmlPanelHost.panel.parentElement === container) {
        panelFrame = htmlPanelHost.frame;
        syncPanelShell(htmlPanelHost.panel, htmlPanelHost.controls);
        htmlPanelHost.feedback.replaceChildren();
        populateFeedback(htmlPanelHost.feedback, shortcuts);
        htmlPanelHost.feedback.hidden = htmlPanelHost.feedback.childElementCount === 0;
        if (panelFrameReady) {
          updatePanelFrame(htmlPanelHost.frame, parameters, actionStates);
        } else {
          panelPendingUpdate = { parameters, actions: actionStates };
        }
        return;
      }

      resetHtmlPanelHost();
      container.replaceChildren();
      const { panel, controls } = createPanelShell();
      const frame = createPanelFrame(game.panel_html, parameters, actionStates, game.panel_assets ?? {});
      if (frame.dataset.panelWidth) {
        panel.style.setProperty('--game-panel-width', frame.dataset.panelWidth);
      }
      if (frame.dataset.panelHeight) {
        panel.style.setProperty('--game-panel-height', frame.dataset.panelHeight);
      }
      const feedback = document.createElement('div');
      feedback.className = 'game-panel-feedback';
      panelFrame = frame;
      htmlPanelHost = { key, panel, controls, frame, feedback };
      panel.append(frame, feedback);
      syncPanelShell(panel, controls);
      populateFeedback(feedback, shortcuts);
      feedback.hidden = feedback.childElementCount === 0;
      container.append(panel);
      return;
    }

    resetHtmlPanelHost();
    container.replaceChildren();
    if (hasError) {
      const { panel, controls } = createPanelShell();
      syncPanelShell(panel, controls);
      populateFeedback(panel, shortcuts);
      container.append(panel);
    }
  }

  return {
    close,
    render(next?: GamePayload | null, page: string | false | null = canvasPage): void {
      let target = next === undefined ? game : next;
      if (
        next !== undefined &&
        next !== null &&
        game !== null &&
        next.definition_hash === game.definition_hash &&
        next.revision < game.revision
      ) {
        target = game;
      }
      const nextSignature = JSON.stringify([
        target,
        page,
        canOpenCanvasPage(),
        canEdit(),
        Boolean(canContribute()),
        Boolean(canMove()),
      ]);
      if (nextSignature === signature) return;
      signature = nextSignature;
      const pageChanged = page !== canvasPage;
      const definitionChanged = target?.definition_hash !== game?.definition_hash;
      if (pageChanged) keyboardReleased = false;
      canvasPage = page;
      if ((pageChanged || definitionChanged) && target?.rendered_canvas !== undefined && page !== null) {
        open = page !== false;
      }
      const changed =
        target?.definition_hash !== game?.definition_hash || target?.revision !== game?.revision;
      // Polling, permission changes and placement updates are not new game actions.
      // The first payload establishes the baseline; subsequent revisions signal updates.
      if (!target || target.headless) {
        if (target?.headless) open = false;
        unseenUpdate = false;
        highlightUntil = 0;
        if (highlightTimer !== null) {
          window.clearTimeout(highlightTimer);
          highlightTimer = null;
        }
      } else if (game && changed) {
        if (open) highlightUpdate();
        else unseenUpdate = true;
      }
      const permissionChanged =
        draft.length > 0 &&
        draftPermission !== JSON.stringify([canEdit(), Boolean(canContribute())]);
      if (changed || permissionChanged) {
        if (draft.length && !pending) {
          error = 'The game or your permissions changed. Local exploration was discarded.';
        }
        clearDraft();
      }
      if (target?.client !== game?.client) {
        local = target?.client ? createLocalGame(target.client) : null;
      }
      if (target?.definition_hash !== game?.definition_hash) {
        keyboardReleased = false;
        localPlacement = null;
      }
      game = target ?? null;
      if (activePointerId === null) {
        const placement = localPlacement || target?.placement;
        if (placement?.left_pct !== undefined) latestLeft = Number(placement.left_pct) || 50;
        if (placement?.top_pct !== undefined) latestTop = Number(placement.top_pct) || 50;
      }
      draw();
    },
  };
}
