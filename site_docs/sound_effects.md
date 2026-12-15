# Live sound effects

The non-adventure live agent can call `sound_effect_tool(prompt)` to support
the orator's narration. `stop_sound_effects()` stops active effects and cancels
the publication of any generation already in progress. Adventure-mode tool
bundles contain neither function.

## Configuration and generation

`app.yaml` owns these operational settings, which override theater settings:

```yaml
sound_effects:
    enabled: true
    provider: "fal-sonilo-v1-1-sfx"
    duration_seconds: 2
    decision_provider: "openai-decisions"
    catalog_match_threshold: 0.86
    catalog_candidate_count: 5
    catalog_reranker_provider: "gemini-2-5"
    catalog_reranker_model: "gemini-2.5-flash-lite"
```

Set `FAL_API_KEY` or `FAL_KEY` for Sonilo and configure the selected decision
provider's credentials (`OPENAI_API_KEY` for the default). If a provider cannot
be constructed, session creation logs the problem and omits the sound tools.
There is no substitute provider. Generation and decision failures return a
tool error without publishing an audio event.

The decision provider evaluates whether the requested sound is continuous
ambience or a discrete event. The live model supplies a description rather
than a loop flag. Sonilo receives that decision as loop instructions in the
prompt, the configured duration, and `audio_format: mp3`. Sonilo does not expose
a native loop-generation flag, so a perfectly seamless boundary is not
guaranteed. Playback uses Web Audio's continuous buffer looping.

The tool first checks the shared `SoundEffectsCatalog` (database BM25 lookup plus
reranker approval) for an existing reusable clip. On a match, it copies the
catalog clip into the theater's `output/sound_effects/` directory without calling
the generation provider. On a miss, it falls back to generating a new clip with
the configured provider and indexes the saved clip into `SoundEffectsCatalog`
for future reuse.

The tool saves audio under `output/sound_effects/` and publishes a unique event
through `AudioState`. Its `latest` notification follows the existing canvas
state WebSocket/polling path; the authenticated output endpoint serves the file.
The phone Watch audio and OBS views also consume these events.

One-shot events expire after 30 seconds, and the server retains at most 16.
There is one active ambience loop; a new loop replaces it. Effects are transient
and are not restored from theater history or a server restart. Event IDs prevent
replay during repeated state updates/reconnections in the same page. Newly
opened pages skip old one-shots but can join an ongoing loop. A stop clears both
the queue and loop. Music pinning does not block sound effects.
An audio-state epoch changes on reset/restart so connected pages discard old
effects and accept the new revision sequence.

## Local synchronization

Each listener chooses its own timing because shuffle order, pause state,
restored position, and crossfades differ between browsers. The canvas music
player exposes the actual local media position, playback rate, volume, and
audibility. During a crossfade, the louder playing track supplies the reference.
The same scheduler is reused by phone Watch and OBS.

1. Download and decode the effect. Honor browser autoplay restrictions; an
   existing user interaction can resume a suspended audio context. Expired
   one-shots are dropped instead of replayed after a later unlock.
2. If music is playing, decode its audio locally, retaining only the current
   track's buffer. Wait at most 500 ms for analysis input; downloads/decodes are
   asynchronous, with a 32 MiB input limit. No audio is sent to an external
   analysis service.
3. Estimate positive RMS-energy changes at 10 ms intervals over a local window
   of up to 12 seconds around the current playhead. Autocorrelation searches
   60–180 BPM and estimates pulse phase. Require at least four seconds of
   evidence and normalized correlation of 0.35 or higher.
4. Re-read the media playhead after decoding. Schedule the next predicted pulse
   on `AudioContext.currentTime`, accounting for playback rate, with a 25 ms
   scheduling lead and at most 800 ms of extra wait. Without audible music or
   reliable rhythmic evidence, start immediately after decoding.

Mute and volume controls apply to effects too. A 25 ms control poll updates
gain and detects pauses, seeks, rate changes, and track changes during the
look-ahead. Such a change cancels the outdated prediction and starts the effect
immediately. Stops abort downloads and cancel scheduled/playing sources.

This is an estimated pulse alignment, not a downbeat/bar detector, a full PLP
implementation, or a guarantee of perceptual beat accuracy. Irregular or
beatless music, cross-origin tracks without CORS, slow loading, stereo content
with little energy in the first channel, browser media-clock precision, and
output-device latency can reduce synchronization accuracy. Loops are started
on a pulse but retain their generated duration; they are not time-stretched or
phase-locked to the music afterward.

## Research behind the approach

- [Meier, Schwär and Müller, DAFx 2024: A Real-Time Approach for Estimating
  Pulse Tracking Parameters for Beat-Synchronous Audio Effects](https://www.audiolabs-erlangen.de/content/05_fau/professor/00_mueller/03_publications/2024_MeierSM_RealTimePLP_DAFx.pdf)
  describes estimating pulse position and stability, confidence-based control,
  and predicting beats for look-ahead scheduling. It motivates using confidence
  and local pulse estimates instead of assuming a constant default BPM. The
  implementation here uses a simpler energy/autocorrelation heuristic.
- [Chris Wilson: A tale of two clocks](https://web.dev/articles/audio-scheduling)
  explains why musical onsets should be scheduled on the audio clock rather
  than triggered by JavaScript timers, and why look-ahead should remain short
  enough to react to playback changes.

Synthetic-pulse browser tests verify tempo, phase, playback-rate conversion,
silence rejection, and scheduling. State/tool tests cover loop decisions,
duration, cancellation, expiration, mode gating, and delivery. Listening to
representative music and live Sonilo outputs remains necessary to assess
perceptual quality.
