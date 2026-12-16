"""Provider integrations for Live agents and media generation."""

from providers.image_provider import (
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageProvider,
    ImageProviderError,
    ImageReference,
)
from providers.openai_image_provider import OpenAIImageProvider
from providers.openai_flare_image_provider import OpenAIFlareImageProvider
from providers.live_agent_provider import (
    LiveAgentCompactionConfig,
    LiveAgentConfig,
    LiveAgentProvider,
    LiveAgentProviderError,
    LiveAgentRunRequest,
    OpenAIRealtimeConfig,
)
from providers.gemini_live_agent_provider import GeminiLiveAgentProvider
from providers.openai_live_agent_provider import OpenAILiveAgentProvider
from providers.fal_flux_klein_provider import FalFluxKleinProvider
from providers.fal_qwen_layered_provider import FalQwenLayeredProvider, LayeredImageRequest, LayeredImageResult
from providers.hybrid_image_provider import HybridImageProvider, ImageClassifierResponse
from providers.music_provider import (
    MusicAdaptationRequest,
    MusicAudioArtifact,
    MusicAdapter,
    MusicGenerationRequest,
    MusicGenerationResult,
    MusicProvider,
    MusicProviderError,
)
from providers.sound_effects_provider import (
    SoundEffectsGenerationRequest,
    SoundEffectsGenerationResult,
    SoundEffectsProvider,
    SoundEffectsProviderError,
)
from providers.lyria_music_provider import LyriaMusicProvider
from providers.fal_stable_audio_adapter import FalStableAudioAdapter
from providers.adapted_music_provider import AdaptedMusicProvider
from providers.text_response_provider import (
    TextResponseProvider,
    TextResponseProviderError,
    TextResponseAttachment,
    TextResponseRequest,
    TextResponseResult,
    parse_and_validate_structured_response,
)
from providers.gemini_text_response_provider import GeminiTextResponseProvider
from providers.speech_provider import (
    SpeechProvider,
    SpeechProviderError,
    SpeechSynthesisRequest,
    SpeechSynthesisResult,
    extract_character_description,
    extract_voice_tags,
)
from providers.gemini_speech_provider import GEMINI_VOICES, GeminiSpeechProvider
from providers.fal_seed_speech_provider import SEED_CHARACTER_VOICES, FalSeedSpeechProvider
from providers.google_chirp_speech_provider import CHIRP_VOICES, GoogleChirpSpeechProvider
from providers.video_provider import (
    VideoGenerationRequest,
    VideoGenerationResult,
    VideoProvider,
    VideoProviderError,
)
from providers.fal_minimax_video_provider import FalMinimaxVideoProvider
from providers.decision_provider import (
    ChoiceAnswer,
    ChoiceQuestion,
    DecisionAnswer,
    DecisionAttachment,
    DecisionProvider,
    DecisionProviderError,
    DecisionQuestion,
    DecisionRequest,
    DecisionResult,
    DecisionWireAnswer,
    PredicateAnswer,
    PredicateQuestion,
    ScoreAnswer,
    ScoreQuestion,
)
from providers.text_response_decision_provider import TextResponseDecisionProvider
from providers.gemini_decision_provider import (
    DEFAULT_GEMINI_DECISION_MODEL,
    GeminiDecisionProvider,
)
from providers.openai_decision_provider import (
    DEFAULT_OPENAI_DECISION_MODEL,
    OpenAIDecisionProvider,
)
from providers.registry import (
    DEFAULT_DECISION_PROVIDER_ID,
    get_animation_provider,
    list_animation_provider_specs,
    get_configured_decision_provider,
    get_decision_provider,
    list_decision_provider_specs,
    resolve_decision_provider_config,
    get_live_agent_provider,
    get_image_provider,
    get_music_provider,
    get_music_adapter,
    get_sound_effects_provider,
    get_text_response_provider,
    get_video_provider,
    list_image_provider_specs,
    list_music_provider_specs,
    list_music_adapter_specs,
    list_sound_effects_provider_specs,
    list_text_response_provider_specs,
    list_video_provider_specs,
    get_speech_provider,
    list_speech_provider_specs,
)
from providers.animation_provider import AnimationProvider, AnimationTechnique

__all__ = [
    "AnimationProvider",
    "AnimationTechnique",
    "get_animation_provider",
    "list_animation_provider_specs",
    "LiveAgentCompactionConfig",
    "LiveAgentConfig",
    "LiveAgentProvider",
    "LiveAgentProviderError",
    "LiveAgentRunRequest",
    "GeminiLiveAgentProvider",
    "OpenAILiveAgentProvider",
    "OpenAIRealtimeConfig",
    "get_live_agent_provider",
    "ImageGenerationRequest",
    "ImageGenerationResult",
    "ImageProvider",
    "ImageProviderError",
    "ImageReference",
    "OpenAIImageProvider",
    "OpenAIFlareImageProvider",
    "FalFluxKleinProvider",
    "FalQwenLayeredProvider",
    "LayeredImageRequest",
    "LayeredImageResult",
    "HybridImageProvider",
    "ImageClassifierResponse",
    "MusicGenerationRequest",
    "MusicAdaptationRequest",
    "MusicAudioArtifact",
    "MusicGenerationResult",
    "MusicProvider",
    "MusicProviderError",
    "MusicAdapter",
    "SoundEffectsGenerationRequest",
    "SoundEffectsGenerationResult",
    "SoundEffectsProvider",
    "SoundEffectsProviderError",
    "LyriaMusicProvider",
    "FalStableAudioAdapter",
    "AdaptedMusicProvider",
    "TextResponseRequest",
    "TextResponseAttachment",
    "TextResponseResult",
    "TextResponseProvider",
    "TextResponseProviderError",
    "GeminiTextResponseProvider",
    "parse_and_validate_structured_response",
    "SpeechProvider",
    "SpeechProviderError",
    "SpeechSynthesisRequest",
    "SpeechSynthesisResult",
    "extract_character_description",
    "extract_voice_tags",
    "GeminiSpeechProvider",
    "GEMINI_VOICES",
    "FalSeedSpeechProvider",
    "SEED_CHARACTER_VOICES",
    "GoogleChirpSpeechProvider",
    "CHIRP_VOICES",
    "VideoGenerationRequest",
    "VideoGenerationResult",
    "VideoProvider",
    "VideoProviderError",
    "FalMinimaxVideoProvider",
    "ChoiceAnswer",
    "ChoiceQuestion",
    "DecisionAnswer",
    "DecisionAttachment",
    "DecisionProvider",
    "DecisionProviderError",
    "DecisionQuestion",
    "DecisionRequest",
    "DecisionResult",
    "DecisionWireAnswer",
    "PredicateAnswer",
    "PredicateQuestion",
    "ScoreAnswer",
    "ScoreQuestion",
    "DEFAULT_GEMINI_DECISION_MODEL",
    "GeminiDecisionProvider",
    "DEFAULT_OPENAI_DECISION_MODEL",
    "OpenAIDecisionProvider",
    "TextResponseDecisionProvider",
    "DEFAULT_DECISION_PROVIDER_ID",
    "get_configured_decision_provider",
    "get_decision_provider",
    "list_decision_provider_specs",
    "resolve_decision_provider_config",
    "get_image_provider",
    "get_music_provider",
    "get_text_response_provider",
    "get_video_provider",
    "list_image_provider_specs",
    "list_music_provider_specs",
    "get_music_adapter",
    "list_music_adapter_specs",
    "get_sound_effects_provider",
    "list_sound_effects_provider_specs",
    "list_text_response_provider_specs",
    "list_video_provider_specs",
    "get_speech_provider",
    "list_speech_provider_specs",
]


