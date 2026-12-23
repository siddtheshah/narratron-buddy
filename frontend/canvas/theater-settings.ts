export type TheaterSettingKind = 'toggle' | 'text' | 'multiline' | 'number' | 'choice';

export type TheaterSettingValue = string | boolean | number | null;

export interface TheaterSetting {
  readonly path: string;
  readonly title: string;
  readonly group: string;
  readonly kind: TheaterSettingKind;
  readonly description: string;
  readonly choices: readonly string[];
  readonly value: TheaterSettingValue;
}

export interface CreateTheaterSettingsControllerOptions {
  readonly getTheaterId: () => string | null;
  readonly searchInput?: HTMLInputElement | null;
  readonly searchClearBtn?: HTMLButtonElement | null;
  readonly chipsContainer?: HTMLElement | null;
  readonly listContainer?: HTMLElement | null;
  readonly reloadBtn?: HTMLButtonElement | null;
  readonly closeBtn?: HTMLButtonElement | null;
  readonly doneBtn?: HTMLButtonElement | null;
}

export interface TheaterSettingsController {
  load(): Promise<void>;
  hasPendingSaves(): boolean;
  resetSearchAndFilter(): void;
  destroy(): void;
}

interface ApiErrorPayload {
  readonly detail?: unknown;
}

function formatEditorValue(value: TheaterSettingValue): string {
  if (value === null) {
    return '';
  }
  return String(value);
}

function formatChoiceLabel(choice: string): string {
  if (!choice) return choice;
  const spaced = choice.replace(/_/g, ' ');
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

export function matchesTheaterSettingQuery(setting: TheaterSetting, query: string): boolean {
  const terms = query
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .filter((term) => term.length > 0);
  if (terms.length === 0) {
    return true;
  }
  const pathWords = setting.path.replace(/[_.]/g, ' ');
  const searchable =
    `${setting.title} ${setting.group} ${setting.description} ${setting.path} ${pathWords}`.toLowerCase();
  return terms.every((term) => searchable.includes(term));
}

async function readApiErrorDetail(res: Response, fallback: string): Promise<string> {
  try {
    const payload = (await res.json()) as ApiErrorPayload;
    if (typeof payload.detail === 'string' && payload.detail.trim().length > 0) {
      return payload.detail.trim();
    }
  } catch {
    // Response was not JSON; fall through to fallback message.
  }
  return fallback;
}

function readThrownMessage(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
}

/**
 * Manage the Theater Settings modal body: loading settings from
 * `/api/theaters/{id}/config/settings`, chip-filtering by section, multi-term search,
 * and single-setting PATCH updates with per-row status feedback.
 */
export function createTheaterSettingsController(
  options: CreateTheaterSettingsControllerOptions,
): TheaterSettingsController {
  const {
    getTheaterId,
    searchInput = null,
    searchClearBtn = null,
    chipsContainer = null,
    listContainer = null,
    reloadBtn = null,
    closeBtn = null,
    doneBtn = null,
  } = options;

  let settings: TheaterSetting[] = [];
  let query = '';
  let selectedGroup: string | null = null;
  let isLoading = false;
  let loadError: string | null = null;
  let loadSequence = 0;

  const drafts = new Map<string, string>();
  const pendingValues = new Map<string, TheaterSettingValue>();
  const saveErrors = new Map<string, string>();
  const savedPaths = new Set<string>();

  function hasPendingSaves(): boolean {
    return pendingValues.size > 0;
  }

  function syncToolbarDisabledState(): void {
    const busySaving = hasPendingSaves();
    if (reloadBtn) {
      reloadBtn.disabled = isLoading || busySaving;
    }
    if (closeBtn) {
      closeBtn.disabled = busySaving;
    }
    if (doneBtn) {
      doneBtn.disabled = busySaving;
    }
  }

  function syncSearchClearVisibility(): void {
    if (!searchClearBtn) return;
    searchClearBtn.hidden = query.length === 0;
  }

  function getAllGroups(): string[] {
    const seen = new Set<string>();
    const groups: string[] = [];
    for (const setting of settings) {
      if (!seen.has(setting.group)) {
        seen.add(setting.group);
        groups.push(setting.group);
      }
    }
    return groups;
  }

  function getMatchingSettings(): TheaterSetting[] {
    return settings.filter(
      (setting) =>
        (selectedGroup === null || setting.group === selectedGroup) &&
        matchesTheaterSettingQuery(setting, query),
    );
  }

  function renderChips(): void {
    if (!chipsContainer) return;
    const groups = getAllGroups();
    if (isLoading || loadError !== null || groups.length === 0) {
      chipsContainer.hidden = true;
      chipsContainer.replaceChildren();
      return;
    }

    chipsContainer.hidden = false;
    const fragment = document.createDocumentFragment();

    const createChip = (label: string, isSelected: boolean, onClick: () => void): HTMLButtonElement => {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = isSelected ? 'theater-settings-chip active' : 'theater-settings-chip';
      chip.textContent = label;
      chip.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
      chip.addEventListener('click', onClick);
      return chip;
    };

    fragment.appendChild(
      createChip('All', selectedGroup === null, () => {
        selectedGroup = null;
        renderChips();
        renderList();
      }),
    );

    for (const group of groups) {
      fragment.appendChild(
        createChip(group, selectedGroup === group, () => {
          selectedGroup = selectedGroup === group ? null : group;
          renderChips();
          renderList();
        }),
      );
    }

    chipsContainer.replaceChildren(fragment);
  }

  function buildRowStatus(path: string): HTMLElement | null {
    if (pendingValues.has(path)) {
      const statusEl = document.createElement('div');
      statusEl.className = 'theater-setting-feedback is-saving';
      statusEl.setAttribute('role', 'status');
      statusEl.textContent = 'Saving…';
      return statusEl;
    }
    const errMsg = saveErrors.get(path);
    if (errMsg) {
      const statusEl = document.createElement('div');
      statusEl.className = 'theater-setting-feedback is-error';
      statusEl.setAttribute('role', 'alert');
      statusEl.textContent = errMsg;
      return statusEl;
    }
    if (savedPaths.has(path)) {
      const statusEl = document.createElement('div');
      statusEl.className = 'theater-setting-feedback is-saved';
      statusEl.setAttribute('role', 'status');
      statusEl.textContent = '✓ Saved';
      return statusEl;
    }
    return null;
  }

  function buildRowLabel(setting: TheaterSetting): HTMLElement {
    const labelWrap = document.createElement('div');
    labelWrap.className = 'theater-setting-label';

    const titleEl = document.createElement('div');
    titleEl.className = 'theater-setting-title';
    titleEl.textContent = setting.title;
    labelWrap.appendChild(titleEl);

    if (setting.description) {
      const descEl = document.createElement('div');
      descEl.className = 'theater-setting-description';
      descEl.textContent = setting.description;
      labelWrap.appendChild(descEl);
    }

    return labelWrap;
  }

  function buildSettingCard(setting: TheaterSetting): HTMLElement {
    const card = document.createElement('div');
    card.className = 'theater-setting-card';
    card.dataset.settingPath = setting.path;

    const isPending = pendingValues.has(setting.path);
    const effectiveValue = pendingValues.has(setting.path)
      ? (pendingValues.get(setting.path) ?? null)
      : setting.value;

    if (setting.kind === 'toggle') {
      const row = document.createElement('label');
      row.className = 'theater-setting-toggle-row';

      row.appendChild(buildRowLabel(setting));

      const switchWrap = document.createElement('span');
      switchWrap.className = 'theater-setting-switch';

      const input = document.createElement('input');
      input.type = 'checkbox';
      input.setAttribute('role', 'switch');
      input.setAttribute('aria-label', setting.title);
      input.checked = effectiveValue === true;
      input.disabled = isPending;
      input.addEventListener('change', () => {
        void saveSetting(setting, input.checked);
      });

      const slider = document.createElement('span');
      slider.className = 'theater-setting-switch-slider';
      slider.setAttribute('aria-hidden', 'true');

      switchWrap.appendChild(input);
      switchWrap.appendChild(slider);
      row.appendChild(switchWrap);
      card.appendChild(row);
    } else if (setting.kind === 'choice') {
      const row = document.createElement('div');
      row.className = 'theater-setting-choice-row';
      row.appendChild(buildRowLabel(setting));

      const select = document.createElement('select');
      select.className = 'theater-setting-select';
      select.setAttribute('aria-label', `${setting.title} selection`);
      select.disabled = isPending;

      const autoOption = document.createElement('option');
      autoOption.value = '';
      autoOption.textContent = 'Automatic';
      select.appendChild(autoOption);

      for (const choice of setting.choices) {
        const option = document.createElement('option');
        option.value = choice;
        option.textContent = formatChoiceLabel(choice);
        select.appendChild(option);
      }

      select.value = typeof effectiveValue === 'string' ? effectiveValue : '';
      select.addEventListener('change', () => {
        const nextValue: TheaterSettingValue = select.value === '' ? null : select.value;
        void saveSetting(setting, nextValue);
      });

      row.appendChild(select);
      card.appendChild(row);
    } else {
      card.appendChild(buildRowLabel(setting));

      const editorRow = document.createElement('div');
      editorRow.className =
        setting.kind === 'multiline'
          ? 'theater-setting-editor is-multiline'
          : 'theater-setting-editor';

      const original = formatEditorValue(setting.value);
      const currentDraft = drafts.get(setting.path) ?? original;

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'theater-setting-save-btn';
      saveBtn.textContent = 'Save';
      saveBtn.setAttribute('aria-label', `Save ${setting.title}`);
      saveBtn.disabled = isPending || currentDraft === original;

      const triggerSave = (): void => {
        const latestDraft = drafts.get(setting.path) ?? original;
        if (latestDraft === original || pendingValues.has(setting.path)) {
          return;
        }
        if (setting.kind === 'number') {
          const trimmed = latestDraft.trim();
          const parsed = trimmed.length > 0 ? Number(trimmed) : Number.NaN;
          if (!Number.isFinite(parsed)) {
            saveErrors.set(setting.path, 'Enter a number.');
            savedPaths.delete(setting.path);
            updateSettingCard(setting.path);
            return;
          }
          void saveSetting(setting, parsed);
          return;
        }
        void saveSetting(setting, latestDraft);
      };

      if (setting.kind === 'multiline') {
        const textarea = document.createElement('textarea');
        textarea.className = 'theater-setting-textarea';
        textarea.rows = 4;
        textarea.value = currentDraft;
        textarea.placeholder = setting.title;
        textarea.setAttribute('aria-label', setting.title);
        textarea.disabled = isPending;
        textarea.addEventListener('input', () => {
          drafts.set(setting.path, textarea.value);
          saveBtn.disabled = pendingValues.has(setting.path) || textarea.value === original;
        });
        editorRow.appendChild(textarea);
      } else {
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'theater-setting-input';
        if (setting.kind === 'number') {
          input.inputMode = 'decimal';
          input.placeholder = 'Value';
        } else {
          input.placeholder = setting.title;
        }
        input.value = currentDraft;
        input.setAttribute('aria-label', setting.title);
        input.disabled = isPending;
        input.addEventListener('input', () => {
          drafts.set(setting.path, input.value);
          saveBtn.disabled = pendingValues.has(setting.path) || input.value === original;
        });
        input.addEventListener('keydown', (event: KeyboardEvent) => {
          if (event.key === 'Enter') {
            event.preventDefault();
            triggerSave();
          }
        });
        editorRow.appendChild(input);
      }

      saveBtn.addEventListener('click', triggerSave);
      editorRow.appendChild(saveBtn);
      card.appendChild(editorRow);
    }

    const statusEl = buildRowStatus(setting.path);
    if (statusEl) {
      card.appendChild(statusEl);
    }

    return card;
  }

  function updateSettingCard(settingPath: string): void {
    if (!listContainer) return;
    const setting = settings.find((item) => item.path === settingPath);
    if (!setting) return;
    const existing = listContainer.querySelector<HTMLElement>(
      `.theater-setting-card[data-setting-path="${CSS.escape(settingPath)}"]`,
    );
    if (!existing) return;
    existing.replaceWith(buildSettingCard(setting));
  }

  function renderList(): void {
    if (!listContainer) return;

    if (isLoading) {
      const stateEl = document.createElement('div');
      stateEl.className = 'theater-settings-state';
      stateEl.setAttribute('role', 'status');
      stateEl.textContent = 'Loading settings…';
      listContainer.replaceChildren(stateEl);
      return;
    }

    if (loadError !== null) {
      const stateEl = document.createElement('div');
      stateEl.className = 'theater-settings-state is-error';
      stateEl.setAttribute('role', 'alert');

      const heading = document.createElement('div');
      heading.className = 'theater-settings-state-title';
      heading.textContent = "Couldn't load settings";
      stateEl.appendChild(heading);

      const message = document.createElement('p');
      message.className = 'theater-settings-state-message';
      message.textContent = loadError;
      stateEl.appendChild(message);

      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'theater-settings-action-btn';
      retryBtn.textContent = 'Retry';
      retryBtn.addEventListener('click', () => {
        void load();
      });
      stateEl.appendChild(retryBtn);

      listContainer.replaceChildren(stateEl);
      return;
    }

    const matching = getMatchingSettings();
    if (matching.length === 0) {
      const stateEl = document.createElement('div');
      stateEl.className = 'theater-settings-state';

      const trimmedQuery = query.trim();
      const heading = document.createElement('div');
      heading.className = 'theater-settings-state-title';
      const message = document.createElement('p');
      message.className = 'theater-settings-state-message';

      if (selectedGroup !== null && trimmedQuery.length > 0) {
        heading.textContent = `No results in ${selectedGroup}`;
        message.textContent = `No settings in ${selectedGroup} match “${trimmedQuery}”.`;
        stateEl.appendChild(heading);
        stateEl.appendChild(message);

        const allSectionsBtn = document.createElement('button');
        allSectionsBtn.type = 'button';
        allSectionsBtn.className = 'theater-settings-action-btn';
        allSectionsBtn.textContent = 'Search All Sections';
        allSectionsBtn.addEventListener('click', () => {
          selectedGroup = null;
          renderChips();
          renderList();
        });
        stateEl.appendChild(allSectionsBtn);
      } else if (trimmedQuery.length > 0) {
        heading.textContent = 'No matching settings';
        message.textContent = `No settings match “${trimmedQuery}”.`;
        stateEl.appendChild(heading);
        stateEl.appendChild(message);
      } else {
        heading.textContent = 'No settings available';
        message.textContent = 'There are no editable settings for this theater.';
        stateEl.appendChild(heading);
        stateEl.appendChild(message);
      }

      listContainer.replaceChildren(stateEl);
      return;
    }

    const fragment = document.createDocumentFragment();
    const groupsInOrder: string[] = [];
    const byGroup = new Map<string, TheaterSetting[]>();
    for (const setting of matching) {
      let bucket = byGroup.get(setting.group);
      if (!bucket) {
        bucket = [];
        byGroup.set(setting.group, bucket);
        groupsInOrder.push(setting.group);
      }
      bucket.push(setting);
    }

    for (const group of groupsInOrder) {
      const section = document.createElement('section');
      section.className = 'theater-settings-section';
      section.setAttribute('aria-label', group);

      const groupHeading = document.createElement('h4');
      groupHeading.className = 'theater-settings-group-heading';
      groupHeading.textContent = group;
      section.appendChild(groupHeading);

      const groupItems = byGroup.get(group) ?? [];
      for (const setting of groupItems) {
        section.appendChild(buildSettingCard(setting));
      }

      fragment.appendChild(section);
    }

    const footnote = document.createElement('p');
    footnote.className = 'theater-settings-footnote';
    footnote.textContent = 'Agent settings take effect the next time the agent starts.';
    fragment.appendChild(footnote);

    listContainer.replaceChildren(fragment);
  }

  async function load(): Promise<void> {
    if (hasPendingSaves()) return;
    const seq = ++loadSequence;
    isLoading = true;
    loadError = null;
    syncToolbarDisabledState();
    renderChips();
    renderList();

    const activeTheaterId = getTheaterId() ?? '';
    try {
      const res = await fetch(
        `/api/theaters/${encodeURIComponent(activeTheaterId)}/config/settings`,
        { cache: 'no-store' },
      );
      if (!res.ok) {
        const detail = await readApiErrorDetail(res, `HTTP ${res.status}: Failed to load settings.`);
        throw new Error(detail);
      }
      const loaded = (await res.json()) as TheaterSetting[];
      if (seq !== loadSequence) return;
      settings = Array.isArray(loaded) ? loaded : [];
      if (selectedGroup !== null && !getAllGroups().includes(selectedGroup)) {
        selectedGroup = null;
      }
      drafts.clear();
      saveErrors.clear();
      savedPaths.clear();
    } catch (error: unknown) {
      if (seq !== loadSequence) return;
      loadError = readThrownMessage(error, 'Failed to load theater settings.');
    } finally {
      if (seq === loadSequence) {
        isLoading = false;
        syncToolbarDisabledState();
        renderChips();
        renderList();
      }
    }
  }

  async function saveSetting(setting: TheaterSetting, nextValue: TheaterSettingValue): Promise<void> {
    if (pendingValues.has(setting.path)) return;
    pendingValues.set(setting.path, nextValue);
    saveErrors.delete(setting.path);
    savedPaths.delete(setting.path);
    syncToolbarDisabledState();
    updateSettingCard(setting.path);

    const activeTheaterId = getTheaterId() ?? '';
    try {
      const res = await fetch(
        `/api/theaters/${encodeURIComponent(activeTheaterId)}/config/settings`,
        {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            path: setting.path,
            value: nextValue,
            previous_value: setting.value,
          }),
        },
      );
      if (!res.ok) {
        const detail = await readApiErrorDetail(res, `HTTP ${res.status}: Could not save setting.`);
        throw new Error(detail);
      }
      const updated = (await res.json()) as TheaterSetting;
      const idx = settings.findIndex((item) => item.path === updated.path);
      if (idx >= 0) {
        settings[idx] = updated;
      }
      drafts.delete(setting.path);
      savedPaths.add(setting.path);
    } catch (error: unknown) {
      saveErrors.set(setting.path, readThrownMessage(error, 'Could not save setting.'));
    } finally {
      pendingValues.delete(setting.path);
      syncToolbarDisabledState();
      updateSettingCard(setting.path);
    }
  }

  function resetSearchAndFilter(): void {
    query = '';
    selectedGroup = null;
    if (searchInput) {
      searchInput.value = '';
    }
    syncSearchClearVisibility();
  }

  const onSearchInput = (): void => {
    query = searchInput?.value ?? '';
    syncSearchClearVisibility();
    renderList();
  };

  const onSearchClearClick = (): void => {
    query = '';
    if (searchInput) {
      searchInput.value = '';
      searchInput.focus();
    }
    syncSearchClearVisibility();
    renderList();
  };

  const onReloadClick = (): void => {
    void load();
  };

  searchInput?.addEventListener('input', onSearchInput);
  searchClearBtn?.addEventListener('click', onSearchClearClick);
  reloadBtn?.addEventListener('click', onReloadClick);
  syncSearchClearVisibility();

  return {
    load,
    hasPendingSaves,
    resetSearchAndFilter,
    destroy: () => {
      searchInput?.removeEventListener('input', onSearchInput);
      searchClearBtn?.removeEventListener('click', onSearchClearClick);
      reloadBtn?.removeEventListener('click', onReloadClick);
    },
  };
}
