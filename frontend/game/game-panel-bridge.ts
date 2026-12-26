import type { GameRecord } from './game-runtime.js';

export interface GamePanelBridgePayload {
  readonly parameters: GameRecord;
  readonly actions: Readonly<Record<string, boolean>>;
  readonly assets?: Readonly<Record<string, string>>;
}

/**
 * Self-contained bridge serialized into sandboxed game-panel iframes.
 * Keep zero runtime imports or outer-scope references so `toString()` stays standalone.
 */
export function runGamePanelBridge(payloadJson: string): void {
  interface ScopeFrame {
    readonly item: unknown;
    readonly index: number | null;
  }
  interface ResolvedActionBinding {
    readonly id: string;
    readonly args: Record<string, string | number | boolean | null> | null;
  }
  interface WalkBudget {
    remaining: number;
  }

  const MAX_REPEAT_ITEMS = 256;
  const MAX_REPEAT_TOTAL = 1024;
  const MAX_REPEAT_DEPTH = 4;
  const MAX_DYNAMIC_CLASSES = 16;
  const MAX_ACTION_ARGS = 16;
  const MAX_STRING_LEN = 1000;
  const MAX_STYLE_LEN = 128;
  const SVG_NS = 'http://www.w3.org/2000/svg';

  const CLASS_TOKEN_RE = /^[a-zA-Z_-][a-zA-Z0-9_-]{0,63}$/;
  const UNSAFE_STYLE_RE = /url\s*\(|image-set\s*\(|expression\s*\(|@import|javascript\s*:|data\s*:|[;{}<>\\]/i;
  const UNSAFE_SVG_ATTR_RE = /url\s*\(|expression\s*\(|javascript\s*:|data\s*:|[<>{}\\]/i;
  const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype']);
  const ALLOWED_STYLE_PROPS = new Set([
    'width', 'height', 'min-width', 'max-width', 'min-height', 'max-height',
    'flex-grow', 'grid-template-columns', 'gap', 'aspect-ratio',
    'color', 'background', 'background-color', 'border-color', 'outline-color',
    'opacity', 'transform',
  ]);
  const ALLOWED_SVG_ATTRS = new Set([
    'x', 'y', 'x1', 'y1', 'x2', 'y2', 'cx', 'cy', 'r', 'rx', 'ry',
    'width', 'height', 'd', 'points', 'transform',
    'fill', 'fill-opacity', 'stroke', 'stroke-width', 'stroke-opacity',
    'stroke-dasharray', 'stroke-dashoffset', 'stroke-linecap', 'stroke-linejoin',
    'opacity', 'text-anchor', 'visibility', 'aria-label',
  ]);
  const ALLOWED_HTML_ATTRS = new Set([
    'value', 'min', 'max', 'aria-label', 'aria-pressed', 'title', 'alt', 'placeholder',
  ]);

  const initial = JSON.parse(payloadJson) as GamePanelBridgePayload;
  let currentParameters: GameRecord = initial.parameters;
  let currentActions: Readonly<Record<string, boolean>> = initial.actions;
  const assets: Readonly<Record<string, string>> =
    initial.assets && typeof initial.assets === 'object' && !Array.isArray(initial.assets)
      ? initial.assets
      : {};

  document.documentElement.style.maxWidth = '100%';
  if (document.body) {
    document.body.style.width = '100%';
    document.body.style.maxWidth = '100%';
    document.body.style.height = 'auto';
    document.body.style.minHeight = '100vh';
    document.body.style.boxSizing = 'border-box';
  }

  const repeatLive = new WeakMap<HTMLTemplateElement, Map<string, Element>>();
  const ownedByRepeat = new WeakSet<Element>();
  const baseClasses = new WeakMap<Element, string[]>();
  const actionBindings = new WeakMap<Element, ResolvedActionBinding>();

  const isPlainRecord = (val: unknown): val is Record<string, unknown> =>
    val !== null && typeof val === 'object' && !Array.isArray(val);

  const readSegments = (root: unknown, parts: string[]): unknown => {
    let cur: unknown = root;
    for (const part of parts) {
      if (cur === null || typeof cur !== 'object') return null;
      if (Array.isArray(cur)) {
        const idx = Number.parseInt(part, 10);
        if (!Number.isInteger(idx) || String(idx) !== part || idx < 0 || idx >= cur.length) {
          return null;
        }
        cur = cur[idx];
      } else if (Object.hasOwn(cur, part)) {
        cur = (cur as Record<string, unknown>)[part];
      } else {
        return null;
      }
    }
    return cur;
  };

  const resolvePath = (rawPath: string, scopes: readonly ScopeFrame[]): unknown => {
    const path = rawPath.trim();
    if (!path) return null;
    if (path === '.' || path === '$item') return scopes[0]?.item ?? null;
    if (path === '$index') return scopes[0]?.index ?? null;
    if (path === '$root') return currentParameters;
    if (path.startsWith('$root.')) {
      return readSegments(currentParameters, path.slice(6).split('.'));
    }
    const parts = path.split('.');
    const head = parts[0];
    for (const frame of scopes) {
      const container = frame.item;
      if (container === null || typeof container !== 'object') continue;
      if (Array.isArray(container)) {
        const idx = Number.parseInt(head, 10);
        if (Number.isInteger(idx) && String(idx) === head && idx >= 0 && idx < container.length) {
          return readSegments(container, parts);
        }
      } else if (Object.hasOwn(container, head)) {
        return readSegments(container, parts);
      }
    }
    return null;
  };

  const stringifyText = (val: unknown): string => {
    if (val === null || val === undefined) return '';
    if (typeof val === 'object') return JSON.stringify(val);
    return String(val);
  };

  const isScalarArg = (val: unknown): val is string | number | boolean | null => {
    if (val === null || typeof val === 'boolean') return true;
    if (typeof val === 'number') return Number.isFinite(val);
    if (typeof val === 'string') return val.length <= MAX_STRING_LEN;
    return false;
  };

  const setHiddenState = (el: Element, hidden: boolean): void => {
    if (el.namespaceURI === SVG_NS) {
      if (hidden) {
        if (el.getAttribute('hidden') !== '') el.setAttribute('hidden', '');
      } else if (el.hasAttribute('hidden')) {
        el.removeAttribute('hidden');
      }
    } else if (el instanceof HTMLElement) {
      if (el.hidden !== hidden) el.hidden = hidden;
    }
  };

  const collectDynamicClasses = (raw: unknown): string[] => {
    const out: string[] = [];
    const pushToken = (tok: string): void => {
      if (out.length >= MAX_DYNAMIC_CLASSES) return;
      if (CLASS_TOKEN_RE.test(tok) && !out.includes(tok)) {
        out.push(tok);
      }
    };
    if (typeof raw === 'string') {
      for (const part of raw.split(/\s+/)) {
        if (part) pushToken(part);
      }
    } else if (Array.isArray(raw)) {
      for (const entry of raw) {
        if (typeof entry === 'string') {
          pushToken(entry);
        }
      }
    } else if (isPlainRecord(raw)) {
      for (const [key, flag] of Object.entries(raw)) {
        if (flag) pushToken(key);
      }
    }
    return out;
  };

  const applyDirectivesOnElement = (el: Element, scopes: readonly ScopeFrame[]): void => {
    const textPath = el.getAttribute('data-panel-text');
    if (textPath !== null) {
      const nextText = stringifyText(resolvePath(textPath, scopes));
      if (el.textContent !== nextText) el.textContent = nextText;
    }

    let forceHidden = false;
    const srcPath = el.getAttribute('data-panel-src');
    if (srcPath !== null && el instanceof HTMLImageElement) {
      const rawKey = resolvePath(srcPath, scopes);
      let key = typeof rawKey === 'string' ? rawKey.trim() : '';
      if (key.startsWith('game/')) key = key.slice(5);
      if (key && Object.hasOwn(assets, key)) {
        const uri = assets[key];
        if (el.getAttribute('src') !== uri) el.setAttribute('src', uri);
      } else {
        if (el.hasAttribute('src')) el.removeAttribute('src');
        forceHidden = true;
      }
    }

    const hiddenPath = el.getAttribute('data-panel-hidden');
    if (hiddenPath !== null) {
      setHiddenState(el, forceHidden || Boolean(resolvePath(hiddenPath, scopes)));
    } else if (srcPath !== null && el instanceof HTMLImageElement) {
      setHiddenState(el, forceHidden);
    }

    const classPath = el.getAttribute('data-panel-class');
    if (classPath !== null) {
      let statics = baseClasses.get(el);
      if (statics === undefined) {
        const initialAttr = el.getAttribute('class') ?? '';
        statics = initialAttr.split(/\s+/).filter(Boolean);
        baseClasses.set(el, statics);
      }
      const dynamics = collectDynamicClasses(resolvePath(classPath, scopes));
      const merged = [...statics];
      for (const tok of dynamics) {
        if (!merged.includes(tok)) merged.push(tok);
      }
      const nextClass = merged.join(' ');
      if ((el.getAttribute('class') ?? '') !== nextClass) {
        el.setAttribute('class', nextClass);
      }
    }

    const isSvg = el.namespaceURI === SVG_NS;
    let actionArgs: Record<string, string | number | boolean | null> | null = null;
    let argCount = 0;
    const argsPath = el.getAttribute('data-panel-args');
    if (argsPath !== null) {
      const rawArgs = resolvePath(argsPath, scopes);
      if (isPlainRecord(rawArgs)) {
        const built: Record<string, string | number | boolean | null> = {};
        for (const [k, v] of Object.entries(rawArgs)) {
          if (argCount >= MAX_ACTION_ARGS) break;
          if (FORBIDDEN_KEYS.has(k) || !isScalarArg(v)) continue;
          Object.defineProperty(built, k, { value: v, enumerable: true, configurable: true });
          argCount += 1;
        }
        actionArgs = built;
      }
    }

    for (const attr of Array.from(el.attributes)) {
      const name = attr.name;
      if (!name.startsWith('data-panel-')) continue;
      if (name.startsWith('data-panel-style-')) {
        if (isSvg || !(el instanceof HTMLElement)) continue;
        const prop = name.slice(17);
        if (!ALLOWED_STYLE_PROPS.has(prop)) continue;
        const rawVal = resolvePath(attr.value, scopes);
        if (rawVal === null || rawVal === undefined || rawVal === false || rawVal === '') {
          if (el.style.getPropertyValue(prop) !== '') el.style.removeProperty(prop);
          continue;
        }
        const cssVal = String(rawVal).trim();
        if (!cssVal || cssVal.length > MAX_STYLE_LEN || UNSAFE_STYLE_RE.test(cssVal)) {
          if (el.style.getPropertyValue(prop) !== '') el.style.removeProperty(prop);
          continue;
        }
        if (el.style.getPropertyValue(prop) !== cssVal) {
          el.style.setProperty(prop, cssVal);
        }
      } else if (name.startsWith('data-panel-attr-')) {
        const target = name.slice(16);
        const rawVal = resolvePath(attr.value, scopes);
        if (isSvg) {
          if (!ALLOWED_SVG_ATTRS.has(target)) continue;
          if (rawVal === null || rawVal === undefined || rawVal === '') {
            if (el.hasAttribute(target)) el.removeAttribute(target);
            continue;
          }
          const strVal = String(rawVal);
          const limit = target === 'd' || target === 'points' ? 10000 : 200;
          if (strVal.length > limit || UNSAFE_SVG_ATTR_RE.test(strVal)) continue;
          if (el.getAttribute(target) !== strVal) el.setAttribute(target, strVal);
        } else {
          if (!ALLOWED_HTML_ATTRS.has(target)) continue;
          if (target === 'value' && el instanceof HTMLInputElement && document.activeElement === el) {
            continue;
          }
          if (rawVal === null || rawVal === undefined) {
            if (el.hasAttribute(target)) el.removeAttribute(target);
            continue;
          }
          const strVal =
            target === 'aria-pressed' && typeof rawVal === 'boolean'
              ? rawVal ? 'true' : 'false'
              : String(rawVal);
          if (strVal.length > MAX_STRING_LEN) continue;
          if (el.getAttribute(target) !== strVal) el.setAttribute(target, strVal);
        }
      } else if (name.startsWith('data-panel-arg-')) {
        const argName = name.slice(15);
        if (!argName || FORBIDDEN_KEYS.has(argName)) continue;
        const alreadySet = actionArgs !== null && Object.hasOwn(actionArgs, argName);
        if (!alreadySet && argCount >= MAX_ACTION_ARGS) continue;
        const rawVal = resolvePath(attr.value, scopes);
        if (!isScalarArg(rawVal)) continue;
        if (actionArgs === null) actionArgs = {};
        if (!alreadySet) argCount += 1;
        Object.defineProperty(actionArgs, argName, { value: rawVal, enumerable: true, configurable: true });
      }
    }

    const actionBindPath = el.getAttribute('data-panel-action-bind');
    const staticActionId = el.getAttribute('data-panel-action');
    const disabledPath = el.getAttribute('data-panel-disabled');
    if (actionBindPath !== null || staticActionId !== null) {
      let resolvedId = staticActionId ?? '';
      if (actionBindPath !== null) {
        const rawId = resolvePath(actionBindPath, scopes);
        resolvedId = typeof rawId === 'string' ? rawId : '';
      }
      actionBindings.set(el, { id: resolvedId, args: actionArgs });
      const disabled =
        !resolvedId ||
        !Object.hasOwn(currentActions, resolvedId) ||
        !currentActions[resolvedId] ||
        Boolean(disabledPath && resolvePath(disabledPath, scopes));
      if (el instanceof HTMLButtonElement || el instanceof HTMLInputElement) {
        if (el.disabled !== disabled) el.disabled = disabled;
      }
    } else if (el instanceof HTMLInputElement && disabledPath !== null) {
      const disabled = Boolean(resolvePath(disabledPath, scopes));
      if (el.disabled !== disabled) el.disabled = disabled;
    }
  };

  const removeRepeatSubtree = (node: Element): void => {
    const nestedTemplates = Array.from(node.querySelectorAll<HTMLTemplateElement>('template[data-panel-repeat]'));
    for (const nested of nestedTemplates) {
      const nestedLive = repeatLive.get(nested);
      if (nestedLive) {
        for (const child of nestedLive.values()) {
          removeRepeatSubtree(child);
        }
        nestedLive.clear();
      }
    }
    node.remove();
  };

  const reconcileRepeat = (
    tpl: HTMLTemplateElement,
    scopes: readonly ScopeFrame[],
    depth: number,
    budget: WalkBudget,
  ): void => {
    const parent = tpl.parentNode;
    const proto = tpl.content.firstElementChild;
    if (!parent || !proto || depth >= MAX_REPEAT_DEPTH) return;
    if (proto instanceof HTMLTemplateElement && proto.hasAttribute('data-panel-repeat')) return;

    const repeatPath = tpl.getAttribute('data-panel-repeat') ?? '';
    const keyPath = tpl.getAttribute('data-panel-key');
    const rawList = resolvePath(repeatPath, scopes);
    const items = Array.isArray(rawList) ? rawList : [];
    const cap = Math.max(0, Math.min(items.length, MAX_REPEAT_ITEMS, budget.remaining));

    let liveMap = repeatLive.get(tpl);
    if (!liveMap) {
      liveMap = new Map<string, Element>();
      repeatLive.set(tpl, liveMap);
    }

    const nextMap = new Map<string, Element>();
    const nextOrder: Element[] = [];
    const seenKeys = new Set<string>();

    for (let i = 0; i < cap; i += 1) {
      const itemVal = items[i];
      const childScopes: ScopeFrame[] = [{ item: itemVal, index: i }, ...scopes];
      let baseKey = String(i);
      if (keyPath !== null) {
        const rawKey = resolvePath(keyPath, childScopes);
        if (rawKey !== null && rawKey !== undefined && rawKey !== '') {
          baseKey = String(rawKey);
        }
      }
      let uniqueKey = baseKey;
      let suffix = i;
      while (seenKeys.has(uniqueKey)) {
        uniqueKey = `${baseKey}#${suffix}`;
        suffix += 1;
      }
      seenKeys.add(uniqueKey);

      let node = liveMap.get(uniqueKey);
      if (!node) {
        node = proto.cloneNode(true) as Element;
        ownedByRepeat.add(node);
      }
      nextMap.set(uniqueKey, node);
      nextOrder.push(node);
      budget.remaining -= 1;
      applySubtree(node, childScopes, depth + 1, budget);
    }

    for (const [oldKey, oldNode] of liveMap) {
      if (!nextMap.has(oldKey)) {
        removeRepeatSubtree(oldNode);
      }
    }

    let anchor: ChildNode = tpl;
    for (let i = nextOrder.length - 1; i >= 0; i -= 1) {
      const node = nextOrder[i];
      if (node.nextSibling !== anchor) {
        parent.insertBefore(node, anchor);
      }
      anchor = node;
    }
    repeatLive.set(tpl, nextMap);
  };

  const applySubtree = (
    el: Element,
    scopes: readonly ScopeFrame[],
    depth: number,
    budget: WalkBudget,
  ): void => {
    if (el instanceof HTMLTemplateElement && el.hasAttribute('data-panel-repeat')) {
      reconcileRepeat(el, scopes, depth, budget);
      return;
    }
    applyDirectivesOnElement(el, scopes);
    // Snapshot static children; skip elements owned by sibling repeat templates.
    const children = Array.from(el.children);
    for (const child of children) {
      if (ownedByRepeat.has(child)) continue;
      applySubtree(child, scopes, depth, budget);
    }
  };

  const collectFormFields = (
    formEl: HTMLElement,
  ): { ok: boolean; fields: Record<string, string | number | boolean> } => {
    const fields: Record<string, string | number | boolean> = {};
    const inputs = Array.from(formEl.querySelectorAll<HTMLInputElement>('input[name]'));
    const requiredRadioGroups = new Set<string>();
    const checkedRadioGroups = new Set<string>();
    for (const input of inputs) {
      if (input.disabled || input.closest('[hidden]')) continue;
      if (input.type === 'radio') {
        if (input.required) requiredRadioGroups.add(input.name);
        if (!input.checked) continue;
        checkedRadioGroups.add(input.name);
        if (input.dataset.panelInt !== undefined) {
          const parsed = Number.parseInt(input.value, 10);
          if (!Number.isFinite(parsed)) return { ok: false, fields };
          fields[input.name] = parsed;
        } else {
          fields[input.name] = input.value;
        }
      } else if (input.type === 'checkbox') {
        fields[input.name] = input.checked;
      } else if (input.type === 'text') {
        const trimmed = input.value.trim();
        const limit = input.maxLength > 0 ? Math.min(MAX_STRING_LEN, input.maxLength) : MAX_STRING_LEN;
        if (input.required && trimmed.length === 0) {
          input.setCustomValidity('Please fill out this field.');
          input.reportValidity();
          input.addEventListener('input', () => input.setCustomValidity(''), { once: true });
          return { ok: false, fields };
        }
        if (trimmed.length > limit) {
          input.setCustomValidity('Text exceeds the input length limit.');
          input.reportValidity();
          input.addEventListener('input', () => input.setCustomValidity(''), { once: true });
          return { ok: false, fields };
        }
        fields[input.name] = trimmed;
      }
    }
    for (const group of requiredRadioGroups) {
      if (!checkedRadioGroups.has(group)) {
        const firstRadio = inputs.find(
          (inp) => inp.type === 'radio' && inp.name === group && !inp.disabled && !inp.closest('[hidden]'),
        );
        if (firstRadio) {
          firstRadio.setCustomValidity('Please choose an option.');
          firstRadio.reportValidity();
          firstRadio.addEventListener('change', () => firstRadio.setCustomValidity(''), { once: true });
        }
        return { ok: false, fields };
      }
    }
    return { ok: true, fields };
  };

  document.addEventListener('click', (event: MouseEvent) => {
    const rawTarget = event.target;
    if (!(rawTarget instanceof Element)) return;
    const actionEl = rawTarget.closest('[data-panel-action], [data-panel-action-bind]');
    if (!actionEl) return;
    if ((actionEl instanceof HTMLButtonElement || actionEl instanceof HTMLInputElement) && actionEl.disabled) {
      return;
    }
    const binding = actionBindings.get(actionEl);
    if (!binding || !binding.id || !Object.hasOwn(currentActions, binding.id) || !currentActions[binding.id]) {
      return;
    }

    const formEl = actionEl.closest<HTMLElement>('[data-panel-form]');
    const matchingForm = formEl && formEl.dataset.panelForm === binding.id ? formEl : null;

    let mergedFields: Record<string, string | number | boolean | null> | null = null;
    if (binding.args !== null) {
      mergedFields = {};
      for (const [k, v] of Object.entries(binding.args)) {
        Object.defineProperty(mergedFields, k, { value: v, enumerable: true, configurable: true });
      }
    }

    if (matchingForm) {
      const collected = collectFormFields(matchingForm);
      if (!collected.ok) return;
      if (mergedFields === null) mergedFields = {};
      for (const [k, v] of Object.entries(collected.fields)) {
        if (FORBIDDEN_KEYS.has(k)) continue;
        Object.defineProperty(mergedFields, k, { value: v, enumerable: true, configurable: true });
      }
      parent.postMessage({ type: 'game-panel-action', id: binding.id, fields: mergedFields }, '*');
      for (const textInput of matchingForm.querySelectorAll<HTMLInputElement>('input[type="text"]')) {
        textInput.value = '';
      }
      return;
    }

    if (mergedFields !== null) {
      parent.postMessage({ type: 'game-panel-action', id: binding.id, fields: mergedFields }, '*');
      return;
    }
    parent.postMessage({ type: 'game-panel-action', id: binding.id }, '*');
  });

  document.addEventListener('keydown', (event: KeyboardEvent) => {
    if (event.key !== 'Enter' || event.isComposing) return;
    const rawTarget = event.target;
    if (!(rawTarget instanceof HTMLInputElement) || rawTarget.type !== 'text') return;
    const formEl = rawTarget.closest<HTMLElement>('[data-panel-form]');
    if (!formEl) return;
    const formId = formEl.dataset.panelForm ?? '';
    if (!formId) return;
    for (const candidate of formEl.querySelectorAll<HTMLElement>('[data-panel-action], [data-panel-action-bind]')) {
      if (candidate.closest('[hidden]')) continue;
      if ((candidate instanceof HTMLButtonElement || candidate instanceof HTMLInputElement) && candidate.disabled) {
        continue;
      }
      const binding = actionBindings.get(candidate);
      if (binding && binding.id === formId) {
        event.preventDefault();
        candidate.click();
        return;
      }
    }
  });

  const apply = (nextParameters: GameRecord, nextActions: Readonly<Record<string, boolean>>): void => {
    currentParameters = nextParameters;
    currentActions = nextActions;
    const root = document.body ?? document.documentElement;
    applySubtree(root, [{ item: currentParameters, index: null }], 0, { remaining: MAX_REPEAT_TOTAL });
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
