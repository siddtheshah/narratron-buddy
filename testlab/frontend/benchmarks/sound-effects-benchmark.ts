interface Prompt {
  id: string;
  title: string;
  prompt: string;
  duration_seconds: number;
  loop: boolean;
}
interface Catalog {
  prompts: Prompt[];
  providers: {id: string; name: string; status?: string; description?: string; default_selected?: boolean}[];
}
interface Clip {
  provider_id: string;
  prompt: Prompt;
  repetition: number;
  latency_ms: number;
  model: string | null;
  audio_url: string | null;
  error: string | null;
}

const form = document.querySelector('form')!;
const button = document.querySelector('button')!;
const message = document.querySelector('[role=status]')!;
const results = document.querySelector('section')!;
const api = '/api/sound-effects-benchmark';

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(api + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Check the run settings.');
  return data;
}

function choice(name: string, id: string, text: string, enabled = true): HTMLLabelElement {
  const label = document.createElement('label');
  const input = document.createElement('input');
  input.type = 'checkbox';
  input.name = name;
  input.value = id;
  input.disabled = !enabled;
  label.append(input, ' ' + text);
  document.getElementById(name)!.append(label);
  return label;
}

async function load(): Promise<void> {
  const catalog = await request<Catalog>('/catalog');
  for (const p of catalog.prompts) {
    const label = choice('prompts', p.id, p.title + ' · ' + p.duration_seconds + 's' + (p.loop ? ' loop' : ''));
    const detail = document.createElement('small');
    detail.textContent = p.prompt;
    label.append(detail);
  }
  for (const p of catalog.providers) {
    const enabled = (p.status ?? 'available') === 'available';
    const label = choice('providers', p.id, enabled ? p.name : p.name + ' (' + p.status + ')', enabled);
    label.querySelector('input')!.checked = enabled && p.default_selected === true;
    if (p.description) {
      const detail = document.createElement('small');
      detail.textContent = p.description;
      label.append(detail);
    }
  }
  if (!form.querySelector('[name=providers]:enabled')) {
    document.getElementById('providers')!.append('No provider available. Set FAL_API_KEY or FAL_KEY on the server to run comparisons.');
  } else {
    button.disabled = false;
  }
  message.textContent = '';
}

function render(clip: Clip): void {
  const card = document.createElement('article');
  const heading = document.createElement('strong');
  heading.textContent = [clip.provider_id, clip.model, clip.prompt.title, 'Trial ' + clip.repetition].filter(Boolean).join(' · ');
  const detail = document.createElement('p');
  detail.textContent = clip.prompt.prompt;
  card.append(heading, detail, clip.latency_ms + ' ms · ' + clip.prompt.duration_seconds + 's requested');
  if (clip.audio_url) {
    const audio = document.createElement('audio');
    audio.controls = true;
    audio.loop = clip.prompt.loop;
    audio.src = clip.audio_url;
    card.append(audio);
  } else {
    card.append(' · Failed — ' + clip.error);
  }
  results.append(card);
}

function showError(error: unknown): void {
  message.textContent = String(error);
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  const data = new FormData(form);
  if (!data.has('providers') || (!data.has('prompts') && !String(data.get('custom')).trim())) {
    message.textContent = 'Choose a provider and a preset or custom prompt.';
    return;
  }
  button.disabled = true;
  message.textContent = 'Starting…';
  try {
    const run = await request<{run_id: string}>('/runs', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        provider_ids: data.getAll('providers'), prompt_ids: data.getAll('prompts'),
        custom_prompt: data.get('custom'), duration_seconds: Number(data.get('duration')),
        loop: data.has('loop'), repetitions: Number(data.get('trials')),
      }),
    });
    results.replaceChildren();
    for (;;) {
      const state = await request<{items: Clip[]; total: number; status: string}>('/runs/' + run.run_id);
      for (const clip of state.items.slice(results.childElementCount)) render(clip);
      message.textContent = state.items.length + ' / ' + state.total + ' · ' + state.status;
      if (state.status !== 'running') break;
      await new Promise(resolve => setTimeout(resolve, 750));
    }
  } catch (error) {
    showError(error);
  } finally {
    button.disabled = false;
  }
});

void load().catch(showError);
export {};
