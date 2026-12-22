from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, Optional
import yaml
from components.theater_manager import TheaterManager

_APP_CONFIG_CACHE: Dict[str, Any] | None = None
_THEATER_DEFAULT_CACHE: Dict[str, Any] | None = None
THEATER_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "theater_default.yaml"

def deep_merge(target: Dict[str, Any], source: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge dictionary source into target."""
    for key, value in source.items():
        if isinstance(value, dict) and key in target and isinstance(target[key], dict):
            deep_merge(target[key], value)
        else:
            target[key] = value
    return target

def get_app_config(config_filename: str = "app.yaml") -> Dict[str, Any]:
    """Loads and returns global application configuration from app.yaml."""
    global _APP_CONFIG_CACHE
    if _APP_CONFIG_CACHE is not None and config_filename == "app.yaml":
        return _APP_CONFIG_CACHE

    root_dir = Path(__file__).parent.parent.resolve()
    config_path = root_dir / config_filename

    config_data = {}
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config_data = yaml.safe_load(f) or {}
        except Exception as e:
            print(f"[config_loader] Warning: Failed to load {config_path}: {e}")

    if config_filename == "app.yaml":
        _APP_CONFIG_CACHE = config_data
    return config_data

def get_theater_default_config() -> Dict[str, Any]:
    """Load the canonical theater defaults and apply the example theater's overrides."""
    global _THEATER_DEFAULT_CACHE
    if _THEATER_DEFAULT_CACHE is not None:
        return deepcopy(_THEATER_DEFAULT_CACHE)

    config_data = {}
    example_path = THEATER_DEFAULT_PATH.parent / "example_theater" / "theater.yaml"
    for config_path in (THEATER_DEFAULT_PATH, example_path):
        if config_path.is_file():
            try:
                with config_path.open(encoding="utf-8") as stream:
                    loaded = yaml.safe_load(stream) or {}
                if type(loaded) is not dict:
                    raise ValueError("Expected a YAML mapping.")
                deep_merge(config_data, loaded)
            except (OSError, UnicodeError, ValueError, yaml.YAMLError) as error:
                print(f"[config_loader] Warning: Failed to load {config_path}: {error}")

    _THEATER_DEFAULT_CACHE = config_data
    return deepcopy(config_data)


def apply_app_config(
    config: Dict[str, Any],
    app_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Applies operational application-level configurations from app.yaml to theater config."""
    if app_config is None:
        app_config = get_app_config()

    # Strictly enforce operational live_agent settings from app.yaml so theater config cannot override them
    if "live_agent" in app_config:
        deep_merge(config.setdefault("live_agent", {}), app_config["live_agent"])

    # Visual model selection is an application-level operational setting.
    # Merge it last so all theaters use the model selected in app.yaml while
    # retaining theater-specific style and cycle settings.
    if "visuals" in app_config:
        deep_merge(config.setdefault("visuals", {}), app_config["visuals"])

    if "story_planning" in app_config:
        deep_merge(config.setdefault("story_planning", {}), app_config["story_planning"])

    if "interactive_canvas" in app_config:
        deep_merge(config.setdefault("interactive_canvas", {}), app_config["interactive_canvas"])

    if "animation" in app_config:
        deep_merge(config.setdefault("animation", {}), app_config["animation"])

    if "decisions" in app_config:
        deep_merge(config.setdefault("decisions", {}), app_config["decisions"])

    if "music" in app_config:
        deep_merge(config.setdefault("music", {}), app_config["music"])

    if "sound_effects" in app_config:
        deep_merge(config.setdefault("sound_effects", {}), app_config["sound_effects"])

    if "accent_augmentation" in app_config:
        config.setdefault("speech", {})["accent_augmentation"] = app_config["accent_augmentation"]

    if "gender_augmentation" in app_config:
        config.setdefault("speech", {})["gender_augmentation"] = app_config["gender_augmentation"]

    if "speech" in app_config:
        deep_merge(config.setdefault("speech", {}), app_config["speech"])

    return config


def get_theater_config(
    theater_id: str,
    theater_manager: Optional[TheaterManager] = None,
) -> Dict[str, Any]:
    """Retrieve and merge theater configuration for a specific theater.
    
    1. Loads baseline theater_default.yaml
    2. Checks if theaters/<theater_id>/theater.yaml exists on disk
    3. Dumps final config to theaters/<theater_id>/theater.yaml
    """
    theater_manager = theater_manager or TheaterManager()
    theater_dir = theater_manager.theater(theater_id).directory()
    theater_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = theater_dir / "theater.yaml"

    config = get_theater_default_config()
    config.pop("avatar", None)
    app_config = get_app_config()

    if yaml_path.exists():
        try:
            with open(yaml_path, "r", encoding="utf-8") as f:
                disk_config = yaml.safe_load(f) or {}
                if disk_config:
                    deep_merge(config, disk_config)
        except Exception as e:
            print(f"[config_loader] Warning: Failed to load {yaml_path}: {e}")
    else:
        # Save theater.yaml file into theater directory
        save_theater_config(theater_id, config, theater_manager=theater_manager)

    return apply_app_config(config, app_config)


def save_theater_config(
    theater_id: str,
    config_data: Dict[str, Any],
    theater_manager: Optional[TheaterManager] = None,
) -> Path:
    """Save theater configuration as YAML to theaters/<theater_id>/theater.yaml."""
    theater_manager = theater_manager or TheaterManager()
    theater_dir = theater_manager.theater(theater_id).directory()
    theater_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = theater_dir / "theater.yaml"

    with open(yaml_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(config_data, f, default_flow_style=False)
    theater_manager.notify_storage_changed(theater_id)

    return yaml_path
