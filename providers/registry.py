"""Image provider catalog shared by production integration and Test Lab."""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import partial
from typing import Any, Callable

from pydantic import JsonValue
from providers.animation_provider import AnimationProvider
from providers.fal_qwen_layered_provider import FalQwenLayeredProvider

from providers.gemini_image_provider import GeminiImageProvider
from providers.fal_flux_klein_provider import FalFluxKleinProvider
from providers.fal_muse_image_provider import FalMuseImageProvider
from providers.fal_muse_stamp_provider import FalMuseStampProvider
from providers.hybrid_image_provider import HybridImageProvider
from providers.image_provider import ImageProvider, ImageProviderError
from providers.openai_image_provider import OpenAIImageProvider
from providers.openai_flare_image_provider import OpenAIFlareImageProvider
from providers.stamp_provider import StampProvider, TransparentImageStampProvider
from providers.lyria_music_provider import LyriaMusicProvider
from providers.fal_stable_audio_adapter import FalStableAudioAdapter
from providers.adapted_music_provider import AdaptedMusicProvider
from providers.music_provider import MusicAdapter, MusicProvider, MusicProviderError
from providers.sound_effects_provider import (
    SoundEffectsProvider,
    SoundEffectsProviderError,
)
from providers.fal_sound_effects_provider import (
    FalElevenLabsSoundEffectsProvider,
    FalMMAudioSoundEffectsProvider,
    FalSoniloSoundEffectsProvider,
    FalSoundEffectsProvider,
    FalSoundTransport,
    FalStableAudioSoundEffectsProvider,
)
from providers.gemini_text_response_provider import GeminiTextResponseProvider
from providers.text_response_provider import TextResponseProvider, TextResponseProviderError
from providers.speech_provider import SpeechProvider, SpeechProviderError
from providers.gemini_speech_provider import GeminiSpeechProvider
from providers.fal_seed_speech_provider import FalSeedSpeechProvider
from providers.google_chirp_speech_provider import GoogleChirpSpeechProvider
from providers.video_provider import VideoProvider, VideoProviderError
from providers.fal_minimax_video_provider import FalMinimaxVideoProvider
from providers.gemini_live_agent_provider import GeminiLiveAgentProvider
from providers.openai_live_agent_provider import OpenAILiveAgentProvider
from providers.live_agent_provider import LiveAgentProvider, LiveAgentProviderError
from providers.decision_provider import DecisionProvider, DecisionProviderError
from providers.gemini_decision_provider import (
    DEFAULT_GEMINI_DECISION_MODEL,
    GeminiDecisionProvider,
)
from providers.openai_decision_provider import (
    DEFAULT_OPENAI_DECISION_MODEL,
    OpenAIDecisionProvider,
)
from providers.text_response_decision_provider import TextResponseDecisionProvider


def list_animation_provider_specs() -> list[dict[str, JsonValue]]:
    return [{"id": AnimationProvider.id, "name": AnimationProvider.display_name}]


def get_animation_provider(
    provider_id: str = "default",
    options: dict[str, JsonValue] | None = None,
    *,
    image_provider: ImageProvider | None = None,
    text_response_provider: TextResponseProvider | None = None,
    layered_provider: FalQwenLayeredProvider | None = None,
    video_provider: VideoProvider | None = None,
    decision_provider: DecisionProvider | None = None,
) -> AnimationProvider:
    """Resolve animation generation with no server state or output location."""
    if provider_id != AnimationProvider.id:
        raise ValueError(f"Unknown animation provider: {provider_id}")
    return AnimationProvider(
        options or {},
        image_provider=image_provider,
        text_response_provider=text_response_provider,
        layered_provider=layered_provider,
        video_provider=video_provider,
        decision_provider=decision_provider,
    )


_IMAGE_SPECS = (
    {
        "id": "openai-gpt-image-flare",
        "name": "GPT Image 2.6 (Flare / Sunburst)",
        "model": "gpt-image-2.6-flare",
        "model_options": ["gpt-image-2.6-flare", "gpt-image-2.6-sunburst"],
        "quality_options": ["low", "medium", "high", "xhigh", "max", "auto"],
        "estimated_cost_usd_1mp": None,
        "reference_limit": None,
        "status": "unconfigured",
        "notes": "High-quality theater assets with transparent PNG support. Flare optimizes for latency; Sunburst optimizes for precision and visual reasoning.",
    },
    {
        "id": "openai-gpt-image",
        "name": "GPT Image 2",
        "model": "gpt-image-2",
        "model_options": ["gpt-image-2", "gpt-image-1-mini"],
        "quality_options": ["low", "medium", "high"],
        "estimated_cost_usd_1mp": 0.015,
        "reference_limit": None,
        "status": "available" if (os.getenv("OPENAI_API_KEY") or os.getenv("OPEN_API_KEY")) else "unconfigured",
        "notes": "GPT Image generation 2 baseline with 1-mini budget option. Medium 1536×1024 estimate; references use image-edit endpoint.",
    },
    {
        "id": "gemini",
        "name": "Gemini 3.1 Flash-Lite Image",
        "model": "gemini-3.1-flash-lite-image",
        "estimated_cost_usd_1mp": 0.0336,
        "reference_limit": None,
        "status": "unconfigured",
        "notes": "Gemini Developer API baseline. Cost estimate excludes input tokens.",
    },
    {
        "id": "flux-klein",
        "name": "FLUX.3 Klein (FAL)",
        "model": "blackforestlabs/flux-3/klein/text-to-image",
        "estimated_cost_usd_1mp": 0.009,
        "reference_limit": 10,
        "status": "unconfigured",
        "notes": "FAL FLUX.3 Klein. Estimated $0.009 per 1K image; its edit endpoint accepts up to ten reference images."
    },
    {
        "id": FalMuseImageProvider.id,
        "name": FalMuseImageProvider.display_name,
        "model": FalMuseImageProvider.model,
        "estimated_cost_usd_1mp": None,
        "reference_limit": FalMuseImageProvider.reference_limit,
        "status": "unconfigured",
        "notes": "Meta Muse Image via FAL. Supports text-to-image and editing with up to ten reference images.",
    },
    {
        "id": "hybrid-flux-gemini",
        "name": "FLUX.3 Klein + Gemini router",
        "model": "FLUX.3 Klein / Gemini 3.1 Flash-Lite Image",
        "classifier_model_options": ["gemini-2.5-flash-lite", "gemini-2.5-flash"],
        "estimated_cost_usd_1mp": None,
        "reference_limit": 10,
        "status": "unconfigured",
        "notes": "FLUX.3 Klein handles single-type references as well as pure environments and simple single-character scenes. Gemini handles character-and-scene reference combinations, multi-subject, and other complex scenes.",
    },
    {
        "id": "qwen-image-2",
        "name": "Qwen Image 2.0",
        "model": "qwen-image-2.0",
        "estimated_cost_usd_1mp": None,
        "reference_limit": 3,
        "status": "planned",
        "notes": "Adapter pending DashScope credentials and confirmed regional pricing.",
    },
)


_MUSIC_SPECS = (
    {
        "id": "lyria-3.5",
        "name": "Google Lyria 3.5",
        "model": "lyria-3.5",
        "model_options": ["lyria-3.5", "lyria-3-clip-preview"],
        "estimated_cost_usd_per_generation": 0.080,
        "estimated_cost_usd_30s": 0.080,
        "status": "unconfigured",
        "notes": "Google DeepMind Lyria 3.5. High-fidelity audio, full song structures, and rich instrumentation at $0.08 per generation.",
    },
    {
        "id": "lyria",
        "name": "Google Lyria 3 Pro Preview",
        "model": "lyria-3-pro-preview",
        "model_options": ["lyria-3.5", "lyria-3-pro-preview", "lyria-3-pro", "lyria-3", "lyria-3-clip-preview"],
        "estimated_cost_usd_per_generation": 0.080,
        "estimated_cost_usd_30s": 0.080,
        "status": "unconfigured",
        "notes": "Google DeepMind Lyria 3 Pro Preview. Generates multiple minutes of audio at $0.08 per generation.",
    },
    {
        "id": "seedance",
        "name": "Seedance Music 1.0",
        "model": "seedance-1.0",
        "estimated_cost_usd_30s": 0.050,
        "status": "planned",
        "notes": "High-fidelity dynamic music generation provider.",
    },
    {
        "id": "test-base-plus-adapter",
        "name": "TEST ONLY: Generate base + audio adapter",
        "model": "Select a base provider and audio adapter",
        "estimated_cost_usd_30s": None,
        "status": "unconfigured",
        "notes": "Test Lab A/B fixture: generates a source track, then adapts it. Production variants should adapt an existing stored track.",
    },
)


_MUSIC_ADAPTER_SPECS = (
    {
        "id": "fal-stable-audio-3-base-a2a",
        "name": "Stable Audio 3 Small Music Base A2A (FAL)",
        "model": "fal-ai/stable-audio-3/small/music/base/audio-to-audio",
        "estimated_cost_usd_per_generation": 0.032,
        "status": "unconfigured",
        "notes": "Base checkpoint; use a lower noise level to preserve the source track. FAL lists $0.032/audio.",
    },
)


_TEXT_RESPONSE_SPECS = (
    {
        "id": "gemini-2-5",
        "name": "Gemini 2.5 Flash-Lite Text",
        "model": "gemini-2.5-flash-lite",
        "model_options": ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-2.5-pro"],
        "status": "unconfigured",
        "notes": "Fast, cost-effective baseline text response provider.",
    },
    {
        "id": "gemini-3",
        "name": "Gemini 3 Flash Text",
        "model": "gemini-3.8-flash",
        "model_options": ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.0-flash", "gemini-3.1-flash-lite"],
        "status": "unconfigured",
        "notes": "Next-generation high-capability text generation model for comparison.",
    },
    {
        "id": "gemini-4-helium",
        "name": "Gemini 4 Helium Text",
        "model": "gemini-4-helium",
        "model_options": ["gemini-4-helium"],
        "status": "unconfigured",
        "notes": "Gemini 4 Helium reasoning and planning text generation model.",
    },
)

_SPEECH_SPECS = (
    {
        "id": "gemini-flash-tts",
        "name": "Gemini 3.8 Flash TTS",
        "model": "gemini-3.8-flash-tts",
        "model_options": ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"],
        "voice": "Kore",
        # About 67 seconds of speech at 15 characters/second. Gemini bills
        # generated audio at 25 tokens/second and $20 per million tokens.
        "estimated_cost_usd_1k_chars": 0.0336,
        "status": "unconfigured",
        "notes": "Studio-quality Gemini TTS with structured delivery directions and complete WAV output.",
    },
    {
        "id": "fal-seed-speech",
        "name": "ByteDance Seed Speech v2 (FAL)",
        "model": "fal-ai/bytedance/seed-speech/tts/v2",
        "voice": "stokie_en",
        "estimated_cost_usd_1k_chars": 0.03,
        "status": "unconfigured",
        "notes": "ByteDance's TTS model on FAL. Seedance is a video model family; Seed Speech is the corresponding TTS endpoint.",
    },
    {
        "id": "google-chirp-3-hd",
        "name": "Google Cloud Chirp 3: HD",
        "model": "en-US-Chirp3-HD-Charon",
        "voice": "en-US-Chirp3-HD-Charon",
        "estimated_cost_usd_1k_chars": 0.03,
        "status": "unconfigured",
        "notes": "Google Cloud Text-to-Speech Chirp 3: HD. Uses Application Default Credentials and the Cloud Text-to-Speech API.",
    },
)



def list_image_provider_specs() -> list[dict[str, Any]]:
    specs = [dict(spec) for spec in _IMAGE_SPECS]
    for spec in specs:
        if spec["id"] in ("openai-gpt-image", "openai-gpt-image-flare"):
            spec["status"] = "available" if (os.getenv("OPENAI_API_KEY") or os.getenv("OPEN_API_KEY")) else "unconfigured"
        if spec["id"] == "gemini":
            spec["status"] = "available" if os.getenv("GEMINI_API_KEY") else "unconfigured"
        if spec["id"] == "flux-klein":
            spec["status"] = "available" if (os.getenv("FAL_API_KEY") or os.getenv("FAL_API_KEY")) else "unconfigured"
        if spec["id"] == FalMuseImageProvider.id:
            spec["status"] = "available" if (os.getenv("FAL_API_KEY") or os.getenv("FAL_KEY")) else "unconfigured"
        if spec["id"] == "hybrid-flux-gemini":
            spec["status"] = "available" if (os.getenv("FAL_API_KEY") or os.getenv("FAL_API_KEY")) and os.getenv("GEMINI_API_KEY") else "unconfigured"
    return specs


def get_live_agent_provider(provider_id: str = "gemini") -> LiveAgentProvider:
    """Resolve a Live backend explicitly; never silently switch vendors."""
    if provider_id == "gemini":
        return GeminiLiveAgentProvider()
    if provider_id == "openai":
        return OpenAILiveAgentProvider()
    raise LiveAgentProviderError(f"Unsupported live agent provider: {provider_id!r}")

def get_image_provider(provider_id: str, options: dict[str, Any] | None = None) -> ImageProvider:
    options = options or {}
    if provider_id == "openai-gpt-image-flare":
        quality = options.get("quality") or "high"
        if quality not in ("low", "medium", "high", "xhigh", "max", "auto"):
            raise ImageProviderError(f"Unsupported Flare quality: {quality}")
        model = str(options.get("model") or "gpt-image-2.6-flare")
        return OpenAIFlareImageProvider(model=model, quality=quality)
    if provider_id == "gemini":
        return GeminiImageProvider(model=str(options.get("model") or "gemini-3.1-flash-lite-image"))
    if provider_id == "openai-gpt-image":
        return OpenAIImageProvider(
            model=str(options.get("model") or "gpt-image-2"),
            quality=str(options.get("quality") or "medium"),
        )
    if provider_id == "flux-klein":
        return FalFluxKleinProvider()
    if provider_id == FalMuseImageProvider.id:
        return _get_muse_image_provider()
    if provider_id == "hybrid-flux-gemini":
        return HybridImageProvider(
            primary=FalFluxKleinProvider(),
            fallback=GeminiImageProvider(),
        )

    spec = next((item for item in _IMAGE_SPECS if item["id"] == provider_id), None)
    if spec:
        raise ImageProviderError(f"{spec['name']} is listed for comparison but its adapter is not configured yet.")
    raise ImageProviderError(f"Unknown image provider: {provider_id}")


def get_stamp_provider(provider_id: str, options: dict[str, JsonValue]) -> StampProvider:
    if provider_id == FalMuseImageProvider.id:
        return FalMuseStampProvider(_get_muse_image_provider())
    return TransparentImageStampProvider(get_image_provider(provider_id, options))


def _get_muse_image_provider() -> FalMuseImageProvider:
    api_key = os.getenv("FAL_API_KEY") or os.getenv("FAL_KEY")
    if not api_key:
        raise ImageProviderError("Set FAL_API_KEY or FAL_KEY to use Muse Image.")
    return FalMuseImageProvider(api_key)


def list_music_provider_specs() -> list[dict[str, Any]]:
    specs = [dict(spec) for spec in _MUSIC_SPECS]
    has_gemini = bool(os.getenv("LYRIA_API_KEY") or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
    for spec in specs:
        if spec["id"] in ("lyria", "lyria-3.5"):
            spec["status"] = "available" if has_gemini else "unconfigured"
    has_base_provider = any(spec["id"] != "test-base-plus-adapter" and spec["status"] == "available" for spec in specs)
    for spec in specs:
        if spec["id"] == "test-base-plus-adapter":
            spec["status"] = "available" if has_base_provider and bool(os.getenv("FAL_API_KEY") or os.getenv("FAL_API_KEY")) else "unconfigured"
    return specs


def list_music_adapter_specs() -> list[dict[str, Any]]:
    specs = [dict(spec) for spec in _MUSIC_ADAPTER_SPECS]
    for spec in specs:
        if spec["id"] == "fal-stable-audio-3-base-a2a":
            spec["status"] = "available" if (os.getenv("FAL_API_KEY") or os.getenv("FAL_API_KEY")) else "unconfigured"
    return specs


def get_music_adapter(adapter_id: str, options: dict[str, Any] | None = None) -> MusicAdapter:
    options = options or {}
    if adapter_id == "fal-stable-audio-3-base-a2a":
        return FalStableAudioAdapter(
            init_noise_level=float(options.get("init_noise_level", 0.35)),
            num_inference_steps=int(options.get("num_inference_steps", 50)),
            guidance_scale=float(options.get("guidance_scale", 7.0)),
            output_format=str(options.get("output_format", "mp3")),
            bitrate=str(options.get("bitrate", "192k")),
        )
    spec = next((item for item in _MUSIC_ADAPTER_SPECS if item["id"] == adapter_id), None)
    if spec:
        raise MusicProviderError(f"{spec['name']} is listed for comparison but its adapter is not configured yet.")
    raise MusicProviderError(f"Unknown music adapter: {adapter_id}")


def get_music_provider(provider_id: str, options: dict[str, Any] | None = None) -> MusicProvider:
    options = options or {}
    if provider_id in ("lyria-3.5", "lyria-3-5", "Google Lyria 3.5"):
        model = str(options.get("model") or "lyria-3.5")
        return LyriaMusicProvider(model=model, provider_id="lyria-3.5", display_name="Google Lyria 3.5")
    if provider_id == "lyria":
        model = str(options.get("model") or "lyria-3-pro-preview")
        display_name = "Google Lyria 3.5" if "3.5" in model else "Google Lyria 3 Pro Preview"
        return LyriaMusicProvider(model=model, provider_id="lyria", display_name=display_name)
    if provider_id == "test-base-plus-adapter":
        base_provider_id = str(options.get("base_provider") or "lyria")
        adapter_id = str(options.get("adapter") or "fal-stable-audio-3-base-a2a")
        if base_provider_id == provider_id:
            raise MusicProviderError("The Test Lab base-plus-adapter fixture cannot use itself as its base provider.")
        return AdaptedMusicProvider(
            base=get_music_provider(base_provider_id, dict(options.get("base_options") or {})),
            adapter=get_music_adapter(adapter_id, dict(options.get("adapter_options") or {})),
        )
    spec = next((item for item in _MUSIC_SPECS if item["id"] == provider_id), None)
    if spec:
        raise MusicProviderError(f"{spec['name']} is listed for comparison but its adapter is not configured yet.")
    raise MusicProviderError(f"Unknown music provider: {provider_id}")

def list_text_response_provider_specs() -> list[dict[str, Any]]:
    specs = [dict(spec) for spec in _TEXT_RESPONSE_SPECS]
    has_vertex = bool(
        os.getenv("GOOGLE_CLOUD_PROJECT")
        or os.getenv("GCP_PROJECT")
        or os.getenv("GOOGLE_PROJECT_ID")
        or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
    )
    for spec in specs:
        if spec["id"] in ("gemini-2-5", "gemini-3", "gemini-4-helium"):
            spec["status"] = "available" if has_vertex else "unconfigured"
    return specs



def get_text_response_provider(provider_id: str, options: dict[str, Any] | None = None) -> TextResponseProvider:
    options = options or {}
    if provider_id in ("gemini-2-5", "gemini-2.5", "gemini-text", "Gemini 2.5", "gemini-3.5-flash-lite"):
        provider = GeminiTextResponseProvider(model=str(options.get("model") or "gemini-3.5-flash-lite"))
        provider.id = "gemini-2-5"
        return provider
    if provider_id in ("gemini-3", "gemini-3-flash", "Gemini 3"):
        provider = GeminiTextResponseProvider(model=str(options.get("model") or "gemini-3.8-flash"))
        provider.id = "gemini-3"
        provider.display_name = "Gemini 3 Flash Text"
        return provider
    if provider_id in ("gemini-4-helium", "gemini-4", "Gemini 4 Helium"):
        provider = GeminiTextResponseProvider(model=str(options.get("model") or "gemini-4-helium"))
        provider.id = "gemini-4-helium"
        provider.display_name = "Gemini 4 Helium Text"
        return provider

    spec = next((item for item in _TEXT_RESPONSE_SPECS if item["id"] == provider_id), None)
    if spec:
        raise TextResponseProviderError(f"{spec['name']} is listed for comparison but its adapter is not configured yet.")
    raise TextResponseProviderError(f"Unknown text response provider: {provider_id}")


def list_speech_provider_specs() -> list[dict[str, Any]]:
    specs = [dict(spec) for spec in _SPEECH_SPECS]
    for spec in specs:
        if spec["id"] == "gemini-flash-tts":
            spec["status"] = "available" if (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")) else "unconfigured"
        if spec["id"] == "fal-seed-speech":
            spec["status"] = "available" if (os.getenv("FAL_API_KEY") or os.getenv("FAL_API_KEY")) else "unconfigured"
        if spec["id"] == "google-chirp-3-hd":
            spec["status"] = "available" if (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GCP_PROJECT")) else "unconfigured"
    return specs


def get_speech_provider(provider_id: str, options: dict[str, Any] | None = None) -> SpeechProvider:
    options = options or {}
    if provider_id == "gemini-flash-tts":
        return GeminiSpeechProvider(
            model=str(options.get("model") or "gemini-3.8-flash-tts"),
            max_attempts=int(options.get("max_attempts") or 3),
            retry_delay_seconds=float(options.get("retry_delay_seconds", 0.25)),
            voice_language_code=str(options.get("voice_language_code") or "en-US"),
        )
    if provider_id == "fal-seed-speech":
        return FalSeedSpeechProvider(
            output_format=str(options.get("output_format") or "mp3"),
            sample_rate_hz=int(options.get("sample_rate_hz") or 24_000),
        )
    if provider_id in ("google-chirp-3-hd", "chirp3", "chirp", "google-chirp"):
        return GoogleChirpSpeechProvider(model=str(options.get("model") or "en-US-Chirp3-HD-Charon"))
    spec = next((item for item in _SPEECH_SPECS if item["id"] == provider_id), None)
    if spec:
        raise SpeechProviderError(f"{spec['name']} is listed for comparison but its adapter is not configured yet.")
    raise SpeechProviderError(f"Unknown speech provider: {provider_id}")


_VIDEO_SPECS = (
    {
        "id": "fal-minimax-h3-turbo",
        "name": "MiniMax H3 Max Turbo Video (FAL)",
        "model": "minimax/h3-max-turbo/text-to-video",
        "status": "unconfigured",
        "notes": "Fast text-to-video generation via FAL MiniMax H3 Max Turbo at 768p.",
    },
    {
        "id": "fal-minimax-h3-image-to-video",
        "name": "MiniMax H3 Max Turbo Image-to-Video (FAL)",
        "model": "minimax/h3-max-turbo/image-to-video",
        "status": "unconfigured",
        "notes": "Fast image-to-video generation via FAL MiniMax H3 Max Turbo at 768p with start frame grounding.",
    },
)


def list_video_provider_specs() -> list[dict[str, JsonValue]]:
    specs = [dict(spec) for spec in _VIDEO_SPECS]
    for spec in specs:
        if spec["id"] in ("fal-minimax-h3-turbo", "fal-minimax-h3-image-to-video"):
            spec["status"] = (
                "available"
                if (os.getenv("FAL_API_KEY") or os.getenv("FAL_KEY"))
                else "unconfigured"
            )
    return specs


def get_video_provider(provider_id: str, options: dict[str, JsonValue] | None = None) -> VideoProvider:
    options = options or {}
    api_key_opt = options.get("api_key")
    api_key = str(api_key_opt) if api_key_opt is not None else None
    if provider_id in (
        "fal-minimax-h3-image-to-video",
        "fal-minimax-h3-turbo-image-to-video",
        "minimax/h3-max-turbo/image-to-video",
        "h3-max-turbo/image-to-video",
        "minimax-h3-image-to-video",
        "image-to-video",
    ):
        model_opt = options.get("model")
        return FalMinimaxVideoProvider(
            api_key=api_key,
            id="fal-minimax-h3-image-to-video",
            display_name="MiniMax H3 Max Turbo Image-to-Video (FAL)",
            model=str(model_opt) if model_opt is not None else "minimax/h3-max-turbo/image-to-video",
            prompt_expansion_mode=str(options.get("prompt_expansion_mode", "balanced")),
            resolution=str(options.get("resolution", "768P")),
        )
    if provider_id in (
        "fal-minimax-h3-turbo",
        "minimax-h3-turbo",
        "minimax",
        "fal-minimax-h3-max-turbo",
        "h3-max-turbo",
        "minimax-h3-max-turbo",
    ):
        model_opt = options.get("model")
        return FalMinimaxVideoProvider(
            api_key=api_key,
            prompt_expansion_mode=str(options.get("prompt_expansion_mode", "balanced")),
            resolution=str(options.get("resolution", "768P")),
            model=str(model_opt) if model_opt is not None else None,
        )
    spec = next((item for item in _VIDEO_SPECS if item["id"] == provider_id), None)
    if spec:
        raise VideoProviderError(f"{spec['name']} is listed for comparison but its adapter is not configured yet.")
    raise VideoProviderError(f"Unknown video provider: {provider_id}")


_DECISION_SPECS: tuple[dict[str, JsonValue], ...] = (
    {
        "id": "openai-decisions",
        "name": OpenAIDecisionProvider.display_name,
        "model": DEFAULT_OPENAI_DECISION_MODEL,
        "model_options": [DEFAULT_OPENAI_DECISION_MODEL],
        "status": "unconfigured",
        "notes": "Low-latency structured decisions via OpenAI /v1/decisions (predicate, choice, score).",
    },
    {
        "id": GeminiDecisionProvider.id,
        "name": GeminiDecisionProvider.display_name,
        "model": DEFAULT_GEMINI_DECISION_MODEL,
        "model_options": [DEFAULT_GEMINI_DECISION_MODEL, "gemini-decision-1"],
        "status": "unconfigured",
        "notes": "Low-latency structured decisions via Gemini /v1beta/decisions (noul, choice, score) with zero output tokens.",
    },
    {
        "id": "gemini-2-5-decisions",
        "name": "Gemini Flash-Lite JSON (Baseline)",
        "model": "gemini-2.5-flash-lite",
        "model_options": ["gemini-2.5-flash-lite", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        "status": "unconfigured",
        "notes": "Current Narratron baseline: evaluates decisions via Gemini Flash-Lite constrained JSON schema.",
    },
    {
        "id": "gemini-3-decisions",
        "name": "Gemini 3 Flash JSON (Baseline)",
        "model": "gemini-3.8-flash",
        "model_options": ["gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.0-flash"],
        "status": "unconfigured",
        "notes": "Evaluates decisions via Gemini 3 Flash constrained JSON schema for latency/accuracy comparison.",
    },
)


def list_decision_provider_specs() -> list[dict[str, JsonValue]]:
    specs = [dict(spec) for spec in _DECISION_SPECS]
    has_openai = bool(os.getenv("OPENAI_API_KEY") or os.getenv("OPEN_API_KEY"))
    has_gemini_api_key = bool(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
    has_vertex = bool(
        os.getenv("GOOGLE_CLOUD_PROJECT")
        or os.getenv("GCP_PROJECT")
        or os.getenv("GOOGLE_PROJECT_ID")
        or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        or has_gemini_api_key
    )
    for spec in specs:
        if spec["id"] == "openai-decisions":
            spec["status"] = "available" if has_openai else "unconfigured"
        elif spec["id"] == GeminiDecisionProvider.id:
            spec["status"] = "available" if has_gemini_api_key else "unconfigured"
        elif spec["id"] in ("gemini-2-5-decisions", "gemini-3-decisions"):
            spec["status"] = "available" if has_vertex else "unconfigured"
    return specs


DEFAULT_DECISION_PROVIDER_ID = "openai-decisions"


def resolve_decision_provider_config(
    app_config: Mapping[str, JsonValue] | None = None,
) -> tuple[str, dict[str, JsonValue]]:
    """Return the centrally configured (provider_id, options) from app.yaml."""
    resolved_config: Mapping[str, JsonValue]
    if app_config is None:
        from utils.config_loader import get_app_config

        resolved_config = get_app_config()
    else:
        resolved_config = app_config

    decisions_raw = resolved_config.get("decisions")
    if decisions_raw is None:
        decisions_section: dict[str, JsonValue] = {}
    elif type(decisions_raw) is dict:
        decisions_section = decisions_raw
    else:
        raise DecisionProviderError("decisions config must be a mapping.")

    provider_raw = decisions_section.get("provider")
    provider_id = (
        str(provider_raw).strip()
        if provider_raw is not None and str(provider_raw).strip()
        else DEFAULT_DECISION_PROVIDER_ID
    )

    options_raw = decisions_section.get("options")
    if options_raw is None:
        options: dict[str, JsonValue] = {}
    elif type(options_raw) is dict:
        options = dict(options_raw)
    else:
        raise DecisionProviderError("decisions.options config must be a mapping.")

    model_raw = decisions_section.get("model")
    if model_raw is not None:
        model_str = str(model_raw).strip()
        if model_str:
            options["model"] = model_str

    return provider_id, options


def get_configured_decision_provider(
    app_config: Mapping[str, JsonValue] | None = None,
) -> DecisionProvider:
    """Instantiate the single application-wide DecisionProvider from app.yaml."""
    provider_id, options = resolve_decision_provider_config(app_config)
    return get_decision_provider(provider_id, options=options or None)


def get_decision_provider(
    provider_id: str = DEFAULT_DECISION_PROVIDER_ID,
    options: dict[str, JsonValue] | None = None,
) -> DecisionProvider:
    options = options or {}
    model_opt = options.get("model")
    if provider_id in ("openai-decisions", "openai", "gpt-5-luna", DEFAULT_OPENAI_DECISION_MODEL):
        model = str(model_opt) if model_opt is not None else DEFAULT_OPENAI_DECISION_MODEL
        return OpenAIDecisionProvider(model=model)
    if provider_id in (
        GeminiDecisionProvider.id,
        "gemini-decision-2",
        "gemini-decision-1",
        "gemini-decision",
    ):
        default_model = (
            provider_id
            if provider_id in ("gemini-decision-2", "gemini-decision-1")
            else DEFAULT_GEMINI_DECISION_MODEL
        )
        model = str(model_opt) if model_opt is not None else default_model
        return GeminiDecisionProvider(model=model)
    if provider_id in ("gemini-2-5-decisions", "gemini-2-5"):
        model = str(model_opt) if model_opt is not None else "gemini-2.5-flash-lite"
        try:
            text_provider = get_text_response_provider("gemini-2-5", options={"model": model})
        except TextResponseProviderError as exc:
            raise DecisionProviderError(str(exc)) from exc
        return TextResponseDecisionProvider(
            text_provider,
            provider_id="gemini-2-5-decisions",
            display_name="Gemini Flash-Lite JSON (Baseline)",
            model=model,
        )
    if provider_id in ("gemini-3-decisions", "gemini-3"):
        model = str(model_opt) if model_opt is not None else "gemini-3.8-flash"
        try:
            text_provider = get_text_response_provider("gemini-3", options={"model": model})
        except TextResponseProviderError as exc:
            raise DecisionProviderError(str(exc)) from exc
        return TextResponseDecisionProvider(
            text_provider,
            provider_id="gemini-3-decisions",
            display_name="Gemini 3 Flash JSON (Baseline)",
            model=model,
        )
    spec = next((item for item in _DECISION_SPECS if item["id"] == provider_id), None)
    if spec:
        raise DecisionProviderError(
            f"{spec['name']} is listed for comparison but its adapter is not configured yet."
        )
    raise DecisionProviderError(f"Unknown decision provider: {provider_id}")


_FAL_SOUND_EFFECTS_CLASSES: tuple[type[FalSoundEffectsProvider], ...] = (
    FalSoniloSoundEffectsProvider,
    FalElevenLabsSoundEffectsProvider,
    FalStableAudioSoundEffectsProvider,
    FalMMAudioSoundEffectsProvider,
)
_SOUND_EFFECTS_SPECS: tuple[dict[str, JsonValue], ...] = tuple(
    {
        "id": provider.id,
        "name": provider.display_name,
        "model": provider.model,
        "status": "unconfigured",
        "default_selected": provider.id == FalSoniloSoundEffectsProvider.id,
        "description": "Native seamless looping; 0.5–30 seconds."
        if provider.native_loop else "Looping guided by prompt; seamlessness is not guaranteed.",
    }
    for provider in _FAL_SOUND_EFFECTS_CLASSES
)


def _create_fal_sound_effects_provider(
    provider: type[FalSoundEffectsProvider], options: dict[str, JsonValue],
) -> SoundEffectsProvider:
    if options:
        raise SoundEffectsProviderError("FAL sound effects providers do not accept provider options.")
    api_key = os.getenv("FAL_API_KEY") or os.getenv("FAL_KEY") or ""
    if not api_key:
        raise SoundEffectsProviderError("Set FAL_API_KEY or FAL_KEY to generate sound effects.")
    transport = FalSoundTransport(api_key)
    return provider(post=transport.post, download=transport.download)


_SOUND_EFFECTS_PROVIDER_FACTORIES: dict[
    str, Callable[[dict[str, JsonValue]], SoundEffectsProvider]
] = {
    provider.id: partial(_create_fal_sound_effects_provider, provider)
    for provider in _FAL_SOUND_EFFECTS_CLASSES
}


def list_sound_effects_provider_specs() -> list[dict[str, JsonValue]]:
    specs = [dict(spec) for spec in _SOUND_EFFECTS_SPECS]
    has_fal = bool(os.getenv("FAL_API_KEY") or os.getenv("FAL_KEY"))
    for spec in specs:
        if spec["id"] in _SOUND_EFFECTS_PROVIDER_FACTORIES:
            spec["status"] = "available" if has_fal else "unconfigured"
    return specs


def get_sound_effects_provider(
    provider_id: str,
    options: dict[str, JsonValue] | None = None,
) -> SoundEffectsProvider:
    normalized_id = provider_id.strip()
    if not normalized_id:
        raise SoundEffectsProviderError("Sound effects provider ID cannot be empty.")
    resolved_options: dict[str, JsonValue] = dict(options) if options is not None else {}
    factory = _SOUND_EFFECTS_PROVIDER_FACTORIES.get(normalized_id)
    if factory is not None:
        return factory(resolved_options)
    spec = next((item for item in _SOUND_EFFECTS_SPECS if item["id"] == normalized_id), None)
    if spec is not None:
        raise SoundEffectsProviderError(
            f"{spec['name']} is listed for comparison but its adapter is not configured yet."
        )
    raise SoundEffectsProviderError(f"Unknown sound effects provider: {normalized_id}")







