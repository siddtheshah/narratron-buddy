import type { GameRecord } from './game-runtime.js';

export interface GamePanelBridgePayload {
  readonly parameters: GameRecord;
  readonly actions: Readonly<Record<string, boolean>>;
}

type DisableablePanelElement = HTMLElement & { disabled: boolean };

/**
 * Self-contained bridge serialized into sandboxed game-panel iframes.
 * Keep zero runtime imports or outer-scope references so `toString()` stays standalone.
 */
export function runGamePanelBridge(payloadJson: string): void {
  const initial = JSON.parse(payloadJson) as GamePanelBridgePayload;
  let currentParameters: GameRecord = initial.parameters;
  let currentActions: Readonly<Record<string, boolean>> = initial.actions;

  document.documentElement.style.maxWidth = '100%';
  if (document.body) {
    document.body.style.width = '100%';
    document.body.style.maxWidth = '100%';
    document.body.style.height = 'auto';
    document.body.style.minHeight = '100vh';
    document.body.style.boxSizing = 'border-box';
  }
  const value = (path: string): unknown => {
    let result: unknown = currentParameters;
    for (const key of path.split('.')) {
      if (result === null || typeof result !== 'object' || !Object.hasOwn(result, key)) {
        return null;
      }
      result = (result as Record<string, unknown>)[key];
    }
    return result;
  };

  const textEls = Array.from(document.querySelectorAll<HTMLElement>('[data-panel-text]'));
  const hiddenEls = Array.from(document.querySelectorAll<HTMLElement>('[data-panel-hidden]'));
  const actionEls = Array.from(document.querySelectorAll<DisableablePanelElement>('[data-panel-action]'));
  for (const el of actionEls) {
    const id = el.dataset.panelAction ?? '';
    el.addEventListener('click', () => {
      if (!el.disabled) {
        parent.postMessage({ type: 'game-panel-action', id }, '*');
      }
    });
  }

  const apply = (nextParameters: GameRecord, nextActions: Readonly<Record<string, boolean>>): void => {
    currentParameters = nextParameters;
    currentActions = nextActions;
    for (const el of textEls) {
      const path = el.dataset.panelText ?? '';
      const result = value(path);
      el.textContent =
        result === null
          ? ''
          : typeof result === 'object'
            ? JSON.stringify(result)
            : String(result);
    }
    for (const el of hiddenEls) {
      const path = el.dataset.panelHidden ?? '';
      el.hidden = Boolean(value(path));
    }
    for (const el of actionEls) {
      const id = el.dataset.panelAction ?? '';
      el.disabled =
        !Object.hasOwn(currentActions, id) ||
        !currentActions[id] ||
        Boolean(el.dataset.panelDisabled && value(el.dataset.panelDisabled));
    }
  };

  apply(currentParameters, currentActions);

  window.addEventListener('message', (event: MessageEvent<unknown>) => {
    if (event.source !== parent) return;
    const data = event.data;
    if (
      data === null ||
      typeof data !== 'object' ||
      Array.isArray(data) ||
      (data as Record<string, unknown>).type !== 'game-panel-update'
    ) {
      return;
    }
    const rawParams = (data as Record<string, unknown>).parameters;
    const rawActions = (data as Record<string, unknown>).actions;
    if (
      rawParams === null ||
      typeof rawParams !== 'object' ||
      Array.isArray(rawParams) ||
      rawActions === null ||
      typeof rawActions !== 'object' ||
      Array.isArray(rawActions)
    ) {
      return;
    }
    apply(rawParams as GameRecord, rawActions as Readonly<Record<string, boolean>>);
  });

  const forwardKey = (event: KeyboardEvent): void => {
    if (event.isComposing) return;
    const active = document.activeElement;
    if (
      active instanceof HTMLElement &&
      (active instanceof HTMLTextAreaElement ||
        active instanceof HTMLSelectElement ||
        active.isContentEditable ||
        (active instanceof HTMLInputElement && active.type !== 'radio' && active.type !== 'checkbox'))
    ) {
      return;
    }
    parent.postMessage(
      {
        type: 'game-panel-key',
        eventType: event.type,
        key: String(event.key || ''),
        code: String(event.code || ''),
        location: Number(event.location) || 0,
        altKey: Boolean(event.altKey),
        ctrlKey: Boolean(event.ctrlKey),
        shiftKey: Boolean(event.shiftKey),
        metaKey: Boolean(event.metaKey),
        repeat: Boolean(event.repeat),
      },
      '*',
    );
  };
  window.addEventListener('keydown', forwardKey, true);
  window.addEventListener('keyup', forwardKey, true);
  window.addEventListener('blur', () => {
    parent.postMessage({ type: 'game-panel-blur' }, '*');
  });
  parent.postMessage({ type: 'game-panel-ready' }, '*');
}
