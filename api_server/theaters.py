"""Theater deployer, asset routes, baton passing, and theater management API endpoints."""

import asyncio
from copy import deepcopy
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, Literal, Optional, Union
import uuid
import yaml

from game_engine.game_source import GAME_FILES
from storage.database import AdventureScore
from fastapi import Request, Response, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from utils.image_utils import compress_image_to_webp

import object_registry
from api_server.shared import (
    app,
    get_current_user,
    get_current_user_async,
    _require_canvas_access_async,
    _safe_path_param,
    _grant_canvas_access,
    can_control_agent_websocket,
    PROJECT_ROOT,
)
from google.genai import types
from google.cloud import storage
from api_server.canvas import broadcast_baton_update, _broadcast_doodle
from services.theater_image_generation import generate_stamp, generate_theater_image
from services.theater_media_generation import generate_theater_media
from services.theater_checkout import checkout_locks, save_theater_checkout
from services.theater_builder import TheaterBuilderStore
from providers.image_provider import ImageReference
from services.theater_assets import (
    Playlist,
    AnimationAsset,
    ReferenceIntentDecision,
    TheaterReferenceEntry,
    playlists,
    animations,
    classify_reference_intent,
    extract_and_resolve_references,
    next_reference_iteration,
)
from components.theater_package import SHADER_EXTENSIONS, is_avatar_asset, safe_asset_path
from services.generation_billing import (
    billing_locks as _billing_locks,
    MAX_CONCURRENT_GENERATION_JOBS,
    GENERATION_SLOT_TTL_SECONDS,
)
from utils.auth_cache import auth_session_cache
from utils.atomic_file import atomic_write_text
from api_server.theater_access_cache import theater_access_cache
from components.theater_manager import (
    LORE_TEXT_EXTENSIONS,
    MAX_LORE_DOCUMENT_BYTES,
    TheaterMetadata,
    TheaterScene,
    TheaterCharacter,
    extract_asset_package,
    enabled_avatar_package,
    example_theater_avatar_paths,
    validate_asset_path,
    validate_theater_id,
)
from storage.storage_limits import (
    MAX_FILE_UPLOAD_BYTES,
    check_user_theaters_storage_allowance,
)
from utils.config_loader import get_app_config, get_theater_config, get_theater_default_config
from services.theater_config_updater import (
    MAX_PROMPT_LENGTH,
    TheaterConfigUpdateError,
    build_default_theater_config_updater,
    parse_theater_config_yaml,
)
from services.theater_settings import (
    SettingConflictError,
    SettingUpdate,
    TheaterSetting,
    patch_saved_setting_yaml,
    searchable_settings,
    update_setting,
)

logger = logging.getLogger(__name__)


class GenerateTheaterStampRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    prompt: str = Field(min_length=1, max_length=4000)
    references: list[str] = Field(default_factory=list, max_length=4)


SCENE_PRESETS: dict[str, str] = {
    "cinematic": "Cinematic environment establishing shot, rich atmosphere and dramatic lighting, cinematic composition, environmental storytelling, no extreme close-up characters, no text, no split-screen.",
    "tactical_map": "Tactical battle map for tabletop play. Strict top-down orthographic view, no perspective or isometric angle. Clearly readable terrain, traversable paths, cover and obstacles at a consistent scale. Flat overhead lighting. Overlay a clearly visible square grid with evenly spaced horizontal and vertical grid lines, consistent cell size across the entire map, and terrain aligned to the grid. No labels, no text, no tokens or characters, no border.",
    "regional_map": "Regional cartographic map viewed directly from above. Coherent geography with connected rivers, mountain ranges, forests, coastlines, roads and settlements. Clear terrain boundaries and readable travel routes. Map illustration, no perspective landscape, no labels, no text, no border.",
}


class GenerateTheaterSceneRequest(GenerateTheaterStampRequest):
    scene_type: Literal["none", "cinematic", "tactical_map", "regional_map"] = "none"


class GenerateTheaterAnimationRequest(GenerateTheaterStampRequest):
    animation_type: Literal["video", "layered", "triframe"] = "video"


def _save_generated_scene(theater_id: str, filename: str, content: bytes) -> None:
    for root in (
        object_registry.theater_manager.theater(theater_id).directory(),
        object_registry.theater_repository.theater_path(theater_id),
    ):
        target = root / "references" / "scenes" / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    object_registry.theater_manager.notify_storage_changed(theater_id)


def _remove_generated_scene(theater_id: str, filename: str) -> None:
    for root in (
        object_registry.theater_manager.theater(theater_id).directory(),
        object_registry.theater_repository.theater_path(theater_id),
    ):
        (root / "references" / "scenes" / filename).unlink(missing_ok=True)
    object_registry.theater_manager.notify_storage_changed(theater_id)


def _save_generated_stamp(theater_id: str, filename: str, content: bytes) -> None:
    for root in (
        object_registry.theater_manager.theater(theater_id).directory(),
        object_registry.theater_repository.theater_path(theater_id),
    ):
        target = root / "stamps" / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    object_registry.theater_manager.notify_storage_changed(theater_id)


def _remove_generated_stamp(theater_id: str, filename: str) -> None:
    for root in (
        object_registry.theater_manager.theater(theater_id).directory(),
        object_registry.theater_repository.theater_path(theater_id),
    ):
        (root / "stamps" / filename).unlink(missing_ok=True)
    object_registry.theater_manager.notify_storage_changed(theater_id)


def _save_generated_file(theater_id: str, filename: str, content: bytes) -> None:
    for root in (object_registry.theater_manager.theater(theater_id).directory(), object_registry.theater_repository.theater_path(theater_id)):
        target = root / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    object_registry.theater_manager.notify_storage_changed(theater_id)


def _remove_generated_file(theater_id: str, filename: str) -> None:
    for root in (object_registry.theater_manager.theater(theater_id).directory(), object_registry.theater_repository.theater_path(theater_id)):
        target = root / filename
        target.unlink(missing_ok=True)
        if target.parent.is_dir() and not list(target.parent.iterdir()):
            target.parent.rmdir()
    object_registry.theater_manager.notify_storage_changed(theater_id)


@app.post("/api/theaters/{theater_id}/characters/generate")
async def generate_theater_character(
    request: Request, theater_id: str, body: GenerateTheaterStampRequest,
) -> dict[str, JsonValue]:
    return await _generate_canvas_asset(request, theater_id, body, "character")


@app.post("/api/theaters/{theater_id}/music/generate")
async def generate_theater_music(
    request: Request, theater_id: str, body: GenerateTheaterStampRequest,
) -> dict[str, JsonValue]:
    return await _generate_canvas_asset(request, theater_id, body, "music")


@app.post("/api/theaters/{theater_id}/animations/generate")
async def generate_theater_animation(
    request: Request, theater_id: str, body: GenerateTheaterAnimationRequest,
) -> dict[str, JsonValue]:
    return await _generate_canvas_asset(request, theater_id, body, "animation", animation_type=body.animation_type)


@app.post("/api/theaters/{theater_id}/stamps/generate")
async def generate_theater_stamp(
    request: Request, theater_id: str, body: GenerateTheaterStampRequest,
) -> dict[str, JsonValue]:
    return await _generate_canvas_asset(request, theater_id, body, "stamp")


@app.post("/api/theaters/{theater_id}/scenes/generate")
async def generate_theater_scene(
    request: Request, theater_id: str, body: GenerateTheaterSceneRequest,
) -> dict[str, JsonValue]:
    return await _generate_canvas_asset(
        request, theater_id, body, "scene", preset_instructions=SCENE_PRESETS.get(body.scene_type),
    )


def _extract_existing_reference_description(
    root: Path,
    target_entry: TheaterReferenceEntry,
    kind: str,
    identifier: str,
) -> str:
    """Retrieve existing reference description from character.yaml or scene.yaml."""
    if kind == "character" and target_entry.kind == "character":
        char_folder = target_entry.folder or target_entry.name
        existing_yaml = root / "references" / "characters" / char_folder / "character.yaml"
        if existing_yaml.is_file():
            loaded_yaml = yaml.safe_load(existing_yaml.read_text(encoding="utf-8"))
            if type(loaded_yaml) is dict:
                return str(loaded_yaml.get("description") or "").strip()
    elif kind == "scene":
        raw_scene_folder = target_entry.folder or target_entry.name
        scene_folder = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", raw_scene_folder).strip(". ") or identifier
        existing_yaml = root / "references" / "scenes" / scene_folder / "scene.yaml"
        if not existing_yaml.is_file():
            existing_yaml = root / "output" / "artifacts" / "updated_references" / "scenes" / scene_folder / "scene.yaml"
        if not existing_yaml.is_file() and target_entry.path:
            cand = (root / target_entry.path).parent / "scene.yaml"
            if cand.is_file():
                existing_yaml = cand
        if existing_yaml.is_file():
            loaded_yaml = yaml.safe_load(existing_yaml.read_text(encoding="utf-8"))
            if type(loaded_yaml) is dict:
                return str(loaded_yaml.get("description") or "").strip()
    return ""


def _select_target_reference_entry(
    decision: ReferenceIntentDecision,
    entries: list[TheaterReferenceEntry],
    kind: Literal["stamp", "scene", "character", "animation"],
) -> TheaterReferenceEntry | None:
    if not entries:
        return None
    target_norm = re.sub(r"[\s_-]+", " ", decision.target_reference.strip().lstrip("@").lower()).strip()
    if target_norm:
        for entry in entries:
            entry_norm = re.sub(r"[\s_-]+", " ", entry.name.lower()).strip()
            folder_norm = re.sub(r"[\s_-]+", " ", entry.folder.lower()).strip() if entry.folder else ""
            if entry_norm == target_norm or (folder_norm and folder_norm == target_norm):
                return entry
    for entry in entries:
        if entry.kind == kind:
            return entry
    if kind == "scene":
        for entry in entries:
            if entry.kind == "reference":
                return entry
    return entries[0]


async def _generate_canvas_asset(
    request: Request, theater_id: str, body: GenerateTheaterStampRequest,
    kind: Literal["stamp", "scene", "character", "music", "animation"],
    *, animation_type: Literal["video", "layered", "triframe"] = "video",
    preset_instructions: str | None = None,
) -> dict[str, JsonValue]:
    _safe_path_param(theater_id, "theater_id")
    user = await get_current_user_async(request)
    label = "music" if kind == "music" else f"{kind}s"
    if user is None:
        raise HTTPException(status_code=401, detail=f"Sign in to generate theater {label}.")
    deployment = await asyncio.to_thread(object_registry.db.get_deployment, theater_id)
    if not deployment or deployment["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail=f"Only the theater owner can generate {label}.")
    name, prompt = body.name.strip(), body.prompt.strip()
    if not name or not prompt:
        raise HTTPException(status_code=422, detail=f"Enter a {kind} name and prompt.")
    owner_id = int(user["id"])
    slot_id = await asyncio.to_thread(
        object_registry.db.acquire_generation_slot,
        owner_id,
        kind,
        theater_id,
        MAX_CONCURRENT_GENERATION_JOBS,
        GENERATION_SLOT_TTL_SECONDS,
    )
    if slot_id is None:
        raise HTTPException(
            status_code=429,
            detail=f"Too many concurrent generation jobs. Maximum {MAX_CONCURRENT_GENERATION_JOBS} allowed.",
        )
    try:
        async with _billing_locks.setdefault(owner_id, asyncio.Lock()):
            rate = {"music": "music_credit_rate", "animation": "layered_animation_credit_rate"}.get(kind, "image_credit_rate")
            cost = object_registry.pricing_controller.get_rates()[rate]
            account = await asyncio.to_thread(object_registry.db.get_user_by_id, owner_id)
            if not account or account["credits"] < cost:
                raise HTTPException(status_code=402, detail=f"Generation requires {cost:g} credits. Top up on /deploy.")
            root = object_registry.theater_manager.theater(theater_id).directory()
            if not (root / "theater.yaml").is_file():
                if not await asyncio.to_thread(object_registry.theater_repository.reconstruct_theater, theater_id, root):
                    raise HTTPException(status_code=404, detail="Theater files not found.")
        identifier = f"{re.sub(r'[^a-zA-Z0-9_-]', '_', name).strip('_') or kind}_{uuid.uuid4().hex[:12]}"
        save = {"stamp": _save_generated_stamp, "scene": _save_generated_scene}.get(kind, _save_generated_file)
        remove = {"stamp": _remove_generated_stamp, "scene": _remove_generated_scene}.get(kind, _remove_generated_file)
        try:
            resolved_entries: list[TheaterReferenceEntry] = []
            image_references: list[ImageReference] = []
            decision: ReferenceIntentDecision | None = None
            target_entry: TheaterReferenceEntry | None = None
            is_modify: bool = False
            if kind != "music":
                resolved_entries, image_references = await asyncio.to_thread(
                    extract_and_resolve_references, root, body.prompt, body.references
                )
                if resolved_entries and kind in ("stamp", "scene", "character"):
                    decision = await asyncio.to_thread(
                        classify_reference_intent,
                        root,
                        kind=kind,
                        prompt=body.prompt,
                        tagged_references=resolved_entries,
                    )
                    if decision.action == "create_new" and decision.target_reference.strip():
                        suggested = re.sub(r"[^a-zA-Z0-9_-]", "_", decision.target_reference.strip()).strip("_")
                        if suggested:
                            identifier = f"{suggested}_{uuid.uuid4().hex[:12]}"
            target_entry = (
                _select_target_reference_entry(decision, resolved_entries, kind)
                if decision is not None
                else None
            )
            is_modify = (
                decision is not None
                and decision.action == "modify"
                and target_entry is not None
            )
            if is_modify and target_entry is not None:
                existing_desc = _extract_existing_reference_description(
                    root, target_entry, kind, identifier
                )
                if existing_desc and existing_desc.lower() not in prompt.lower():
                    prompt = f"{existing_desc}\n{prompt}"
            if kind == "animation":
                media_kwargs: dict[str, list[ImageReference]] = {"references": image_references} if image_references else {}
                files = await asyncio.to_thread(
                    generate_theater_media, root, kind=kind, prompt=prompt,
                    identifier=identifier, animation_type=animation_type,
                    **media_kwargs,
                )
            elif kind == "music":
                files = await asyncio.to_thread(generate_theater_media, root, kind=kind, prompt=prompt, identifier=identifier)
            else:
                if kind == "stamp":
                    image = await asyncio.to_thread(generate_stamp, root, prompt=prompt, references=image_references)
                else:
                    image = await asyncio.to_thread(
                        generate_theater_image, root, kind="reference" if kind == "scene" else kind,
                        prompt=prompt, references=image_references, preset_instructions=preset_instructions,
                    )
                if not image.image_bytes or image.mime_type != "image/webp":
                    raise ValueError(f"{kind.title()} generation must return a WebP image.")


                if kind == "character":
                    if is_modify and target_entry is not None and target_entry.kind == "character":
                        char_folder = target_entry.folder or target_entry.name
                        next_iter = next_reference_iteration(root, "characters", char_folder)
                        folder = f"references/characters/{char_folder}"
                        char_meta: dict[str, JsonValue] = {"description": prompt}
                        existing_yaml = root / folder / "character.yaml"
                        if existing_yaml.is_file():
                            loaded_yaml = yaml.safe_load(existing_yaml.read_text(encoding="utf-8"))
                            if type(loaded_yaml) is dict:
                                for k, v in loaded_yaml.items():
                                    char_meta[str(k)] = v
                                char_meta["description"] = prompt
                        files = {
                            f"{folder}/{next_iter}.webp": image.image_bytes,
                            f"{folder}/character.yaml": yaml.safe_dump(char_meta, sort_keys=False).encode("utf-8"),
                        }
                    else:
                        folder = f"references/characters/{identifier}"
                        files = {
                            f"{folder}/1.webp": image.image_bytes,
                            f"{folder}/character.yaml": yaml.safe_dump({"description": prompt}).encode("utf-8"),
                        }
                elif kind == "scene":
                    if is_modify and target_entry is not None:
                        raw_scene_folder = target_entry.folder or target_entry.name
                        scene_folder = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", raw_scene_folder).strip(". ") or identifier
                        next_iter = next_reference_iteration(root, "scenes", scene_folder)
                        files = {}
                        loose_source = root / target_entry.path
                        if (
                            target_entry.path.startswith("references/scenes/")
                            and loose_source.is_file()
                            and next_iter == 1
                        ):
                            suffix = loose_source.suffix.lower()
                            files[f"{scene_folder}/1{suffix}"] = loose_source.read_bytes()
                            next_iter = 2
                        description = f"{prompt}\n{preset_instructions}" if preset_instructions else prompt
                        scene_meta: dict[str, JsonValue] = {"description": description}
                        existing_yaml = root / "references" / "scenes" / scene_folder / "scene.yaml"
                        if not existing_yaml.is_file():
                            existing_yaml = root / "output" / "artifacts" / "updated_references" / "scenes" / scene_folder / "scene.yaml"
                        if existing_yaml.is_file():
                            loaded_yaml = yaml.safe_load(existing_yaml.read_text(encoding="utf-8"))
                            if type(loaded_yaml) is dict:
                                for k, v in loaded_yaml.items():
                                    scene_meta[str(k)] = v
                                scene_meta["description"] = description
                        files[f"{scene_folder}/{next_iter}.webp"] = image.image_bytes
                        files[f"{scene_folder}/scene.yaml"] = yaml.safe_dump(
                            scene_meta, sort_keys=False, allow_unicode=True
                        ).encode("utf-8")
                    else:
                        filename = f"{identifier}.webp"
                        files = {filename: image.image_bytes}
                else:
                    if is_modify and target_entry is not None and target_entry.kind == "stamp":
                        rel_stamp = target_entry.path.removeprefix("stamps/")
                        filename = f"{Path(rel_stamp).stem}.webp"
                    else:
                        filename = f"{identifier}.webp"
                    files = {filename: image.image_bytes}
        except Exception as error:
            logger.exception("Theater %s generation failed", kind)
            raise HTTPException(status_code=502, detail=f"{kind.title()} generation failed; no credits were charged.") from error

        async with _billing_locks.setdefault(owner_id, asyncio.Lock()):
            try:
                for filename, content in files.items():
                    await asyncio.to_thread(save, theater_id, filename, content)
            except Exception as error:
                for filename in files:
                    await asyncio.to_thread(remove, theater_id, filename)
                logger.exception("Theater %s generation failed", kind)
                raise HTTPException(status_code=502, detail=f"{kind.title()} generation failed; no credits were charged.") from error
            try:
                updated = await asyncio.to_thread(
                    object_registry.db.record_user_usage, owner_id,
                    images_created=int(kind in ("stamp", "scene", "character")),
                    music_created=int(kind == "music"), layered_animations_created=int(kind == "animation"),
                    credit_cost=cost, idempotency_key=f"{kind}:{theater_id}:{identifier}",
                )
            except Exception as error:
                for filename in files:
                    await asyncio.to_thread(remove, theater_id, filename)
                logger.exception("Theater %s billing failed", kind)
                raise HTTPException(status_code=503, detail="Could not settle generation credits. Please try again.") from error
            auth_session_cache.invalidate_user(owner_id)
        if kind == "stamp":
            stamps = object_registry.theater_manager.theater(theater_id).stamps()
            assets: dict[str, JsonValue] = {"stamps": stamps}
        elif kind == "scene":
            assets = {"scenes": [dict(scene) for scene in object_registry.theater_manager.theater(theater_id).scenes()]}
        elif kind == "character":
            assets = {"characters": [dict(character) for character in object_registry.theater_manager.theater(theater_id).characters()]}
        elif kind == "music":
            assets = {"playlists": [playlist.model_dump(mode="json") for playlist in playlists(object_registry.theater_manager.theater(theater_id))]}
        else:
            assets = {"animations": [animation.model_dump(mode="json") for animation in animations(object_registry.theater_manager.theater(theater_id))]}
        collection = "playlists" if kind == "music" else f"{kind}s"
        await _broadcast_doodle(object_registry.canvas_states.get(theater_id), {"type": f"theater_{collection}_updated", **assets})
        result_payload: dict[str, JsonValue] = {**assets, "credits_charged": cost, "credits": float(updated["credits"])}
        if decision is not None:
            result_payload["reference_action"] = decision.action
        return result_payload
    finally:
        await asyncio.to_thread(object_registry.db.release_generation_slot, slot_id)


async def _export_canvas_theater_async(
    theater_id: str, catalog_assets: dict[str, storage.Blob] | None = None,
    *, lock_held: bool = False,
) -> bool:
    """Export theater canvas data to repository asynchronously."""
    def _export() -> bool:
        theater_dir = object_registry.theater_manager.theater(theater_id).directory()
        object_registry.canvas_states.get(theater_id).save_local_theater_data(theater_dir=theater_dir)
        if catalog_assets:
            saved = object_registry.theater_repository.export_catalog_theater(theater_id, theater_dir, catalog_assets)
        else:
            saved = save_theater_checkout(theater_id, object_registry.theater_manager, object_registry.theater_repository, object_registry.db)
        if saved:
            metadata = object_registry.theater_manager.get_theater(theater_id)
            if metadata is not None:
                object_registry.db.update_theater_name(theater_id, metadata.name)
        return saved
    try:
        if lock_held:
            return await asyncio.to_thread(_export)
        async with checkout_locks.setdefault(theater_id, asyncio.Lock()):
            return await asyncio.to_thread(_export)
    except Exception:
        logger.exception("Failed to export theater '%s' to repository", theater_id)
        return False


async def _sync_agent_controller(theater_id: str, baton_state: dict) -> None:
    """Update the controller without disconnecting the live agent session."""
    active_orator = baton_state.get("active_orator") or {}
    active_orator_id = active_orator.get("id")
    if active_orator_id is not None:
        object_registry.live_agent_manager.set_active_controller(theater_id, active_orator_id)


class ResolveJoinKeyRequest(BaseModel):
    join_key: str

class SaveTheaterConfigRequest(BaseModel):
    config_yaml: str

class NaturalLanguageConfigRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_LENGTH)


class RetitleTheaterRequest(BaseModel):
    name: str

class AddContributorRequest(BaseModel):
    target_user_id: int

class RequestBatonRequest(BaseModel):
    target_user_id: int
    timeout_seconds: Optional[int] = 30


# ========================================
# Theater Asset Dynamic Routes
# ========================================

@app.get("/api/theaters/{theater_id}/stamps")
async def list_theater_stamps(
    request: Request, theater_id: str, join_key: Optional[str] = None,
) -> list[dict[str, str]]:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    return object_registry.theater_manager.theater(theater_id).stamps()


class PushSceneRequest(BaseModel):
    name: str = ""
    scene_id: Optional[str] = None


class PushCharacterRequest(BaseModel):
    name: str = ""
    character_id: Optional[str] = None


class PushAssetRequest(BaseModel):
    id: str = Field(min_length=1, max_length=2000)


async def _require_asset_orator(request: Request, theater_id: str, join_key: str | None) -> None:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    user = await get_current_user_async(request)
    if not can_control_agent_websocket(object_registry.db.get_deployment(theater_id), current_user=user):
        raise HTTPException(status_code=403, detail="Only the active orator can manage theater assets.")


@app.get("/api/theaters/{theater_id}/playlists")
async def list_theater_playlists(request: Request, theater_id: str, join_key: str | None = None) -> list[Playlist]:
    await _require_asset_orator(request, theater_id, join_key)
    return await asyncio.to_thread(playlists, object_registry.theater_manager.theater(theater_id))


@app.get("/api/theaters/{theater_id}/animations")
async def list_theater_animations(request: Request, theater_id: str, join_key: str | None = None) -> list[AnimationAsset]:
    await _require_asset_orator(request, theater_id, join_key)
    assets = await asyncio.to_thread(animations, object_registry.theater_manager.theater(theater_id))
    return [asset.model_copy(update={"manifest": {}, "frames": []}) for asset in assets]


@app.post("/api/theaters/{theater_id}/playlists/push")
async def push_theater_track(payload: PushAssetRequest, request: Request, theater_id: str, join_key: str | None = None) -> dict[str, str]:
    await _require_asset_orator(request, theater_id, join_key)
    if payload.id == "no_music":
        state = object_registry.canvas_states.get(theater_id)
        state.audio.update_music("", [], allow_pinned=True)
        state.persist()
        session = object_registry.live_agent_manager.get_session(theater_id)
        if session is not None and session.is_alive:
            session.send_content(
                types.Content(
                    role="system",
                    parts=[types.Part(text="[Orator Action] The active orator stopped the music.")],
                ),
                partial=True,
            )
        return {"status": "ok", "message": "Music stopped."}
    groups = await asyncio.to_thread(playlists, object_registry.theater_manager.theater(theater_id))
    for group in groups:
        if group.id == payload.id:
            state = object_registry.canvas_states.get(theater_id)
            state.audio.update_music(group.name, [track.url for track in group.tracks], allow_pinned=True)
            state.persist()
            session = object_registry.live_agent_manager.get_session(theater_id)
            if session is not None and session.is_alive:
                session.send_content(
                    types.Content(
                        role="system",
                        parts=[types.Part(text=f"[Orator Action] The active orator changed the music to '{group.name}'.")],
                    ),
                    partial=True,
                )
            return {"status": "ok", "message": f"Playing {group.name} ({len(group.tracks)} tracks)."}
        for track in group.tracks:
            if track.id == payload.id:
                state = object_registry.canvas_states.get(theater_id)
                state.audio.update_music(f"{group.name} / {track.name}", [track.url], allow_pinned=True)
                state.persist()
                session = object_registry.live_agent_manager.get_session(theater_id)
                if session is not None and session.is_alive:
                    session.send_content(
                        types.Content(
                            role="system",
                            parts=[types.Part(text=f"[Orator Action] The active orator changed the music to '{track.name}'.")],
                        ),
                        partial=True,
                    )
                return {"status": "ok", "message": f"Playing {track.name}."}
    raise HTTPException(status_code=404, detail="Track or playlist not found.")


@app.post("/api/theaters/{theater_id}/animations/push")
async def push_theater_animation(payload: PushAssetRequest, request: Request, theater_id: str, join_key: str | None = None) -> dict[str, str]:
    await _require_asset_orator(request, theater_id, join_key)
    theater = object_registry.theater_manager.theater(theater_id)
    assets = await asyncio.to_thread(animations, theater)
    for asset in assets:
        if asset.id == payload.id:
            state = object_registry.canvas_states.get(theater_id)
            result = state.visual.update_animation(asset.type, asset.frames if asset.type == "triframe" else asset.manifest,
                id=asset.id, prompt=asset.description, force_immediate=True, source="play_animation", url_for_path=theater.get_url_for_path)
            if result["status"] == "blocked":
                raise HTTPException(status_code=409, detail=result["message"])
            state.persist()
            return {"status": "ok", "message": f"Playing {asset.description or asset.name}."}
    raise HTTPException(status_code=404, detail="Animation not found.")


@app.get("/api/theaters/{theater_id}/scenes")
async def list_theater_scenes(
    request: Request, theater_id: str, join_key: Optional[str] = None,
) -> list[TheaterScene]:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = await get_current_user_async(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can access theater scenes.")
    return object_registry.theater_manager.theater(theater_id).scenes()


@app.get("/api/theaters/{theater_id}/characters")
async def list_theater_characters(
    request: Request, theater_id: str, join_key: Optional[str] = None,
) -> list[TheaterCharacter]:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = await get_current_user_async(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can access theater characters.")
    return object_registry.theater_manager.theater(theater_id).characters()


@app.post("/api/theaters/{theater_id}/scenes/push")
async def push_theater_scene(
    payload: PushSceneRequest,
    request: Request,
    theater_id: str,
    join_key: Optional[str] = None,
) -> dict[str, str]:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = await get_current_user_async(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can push scenes to the canvas.")

    scenes = object_registry.theater_manager.theater(theater_id).scenes()
    target_scene: Optional[TheaterScene] = None
    req_name = payload.name.strip().lower()
    req_id = (payload.scene_id or "").strip()
    for s in scenes:
        if req_id and s["id"] == req_id:
            target_scene = s
            break
        if req_name and (s["name"].strip().lower() == req_name or s["name"].replace("_", " ").strip().lower() == req_name):
            target_scene = s
            break

    if target_scene is None:
        raise HTTPException(status_code=404, detail=f"Scene '{payload.name}' not found.")
    if not target_scene["path"]:
        raise HTTPException(status_code=400, detail=f"Scene '{target_scene['name']}' has no image to display.")

    state = object_registry.canvas_states.get(theater_id)
    update_res = state.visual.update_image(
        path=target_scene["path"],
        display_path=None,
        allow_pinned=True,
        transition="crossfade",
        effect="gleam3",
        prompt=target_scene["description"] or target_scene["name"],
        source="show_image",
        url_for_path=object_registry.theater_manager.theater(theater_id).get_url_for_path,
    )
    state.persist()

    session = object_registry.live_agent_manager.get_session(theater_id)
    if session is not None and session.is_alive:
        session.send_content(
            types.Content(
                role="system",
                parts=[
                    types.Part(
                        text=f"[Orator Action] The active orator changed the scene to '{target_scene['name']}'."
                    )
                ],
            ),
            partial=True,
        )

    return {
        "status": "ok",
        "scene_name": target_scene["name"],
        "scene_id": target_scene["id"],
        "url": target_scene["url"],
        "message": update_res["message"],
    }


@app.post("/api/theaters/{theater_id}/characters/push")
async def push_theater_character(
    payload: PushCharacterRequest,
    request: Request,
    theater_id: str,
    join_key: Optional[str] = None,
) -> dict[str, str]:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = await get_current_user_async(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can push characters to the canvas.")

    characters = object_registry.theater_manager.theater(theater_id).characters()
    target_character: Optional[TheaterCharacter] = None
    req_name = payload.name.strip().lower()
    req_id = (payload.character_id or "").strip()
    for c in characters:
        if req_id and c["id"] == req_id:
            target_character = c
            break
        if req_name and (c["name"].strip().lower() == req_name or c["name"].replace("_", " ").strip().lower() == req_name):
            target_character = c
            break

    if target_character is None:
        raise HTTPException(status_code=404, detail=f"Character '{payload.name}' not found.")
    if not target_character["path"]:
        raise HTTPException(status_code=400, detail=f"Character '{target_character['name']}' has no image to display.")

    state = object_registry.canvas_states.get(theater_id)
    update_res = state.visual.update_image(
        path=target_character["path"],
        display_path=None,
        allow_pinned=True,
        transition="crossfade",
        effect="gleam3",
        prompt=target_character["description"] or target_character["personality"] or target_character["quirk"] or target_character["name"],
        source="show_image",
        url_for_path=object_registry.theater_manager.theater(theater_id).get_url_for_path,
    )
    state.persist()

    session = object_registry.live_agent_manager.get_session(theater_id)
    if session is not None and session.is_alive:
        session.send_content(
            types.Content(
                role="system",
                parts=[
                    types.Part(
                        text=f"[Orator Action] The active orator showed character '{target_character['name']}'."
                    )
                ],
            ),
            partial=True,
        )

    return {
        "status": "ok",
        "character_name": target_character["name"],
        "character_id": target_character["id"],
        "url": target_character["url"],
        "message": update_res["message"],
    }


LOW_QUALITY_WEBP_LEVEL: int = 50


def _resolve_requested_quality(quality: Optional[str]) -> Optional[int]:
    if quality is None:
        return None
    normalized = quality.strip().lower()
    if normalized in {"low", "lower", "performance", "min", "minimal"}:
        return LOW_QUALITY_WEBP_LEVEL
    if normalized.isdigit():
        val = int(normalized)
        if 1 <= val < 95:
            return val
    return None


def _get_or_create_low_quality_webp(
    theater_id: str,
    file_path: Path,
    quality: int,
) -> Path:
    if file_path.suffix.lower() != ".webp":
        return file_path

    th = object_registry.theater_manager.theater(theater_id)
    cache_dir = th.artifacts_dir() / "cache" / "images"
    cache_dir.mkdir(parents=True, exist_ok=True)

    stem = file_path.stem
    path_hash = hashlib.sha256(str(file_path.resolve()).encode("utf-8")).hexdigest()[:12]
    cached_path = cache_dir / f"{stem}_{path_hash}_q{quality}.webp"

    if cached_path.exists() and file_path.exists():
        if cached_path.stat().st_mtime >= file_path.stat().st_mtime:
            return cached_path

    compressed = compress_image_to_webp(file_path, output_path=cached_path, quality=quality)
    if compressed is not None and cached_path.exists():
        return cached_path
    return file_path


@app.get("/theaters/{theater_id}/stamps/{filename:path}")
async def serve_theater_stamp(
    request: Request,
    theater_id: str,
    filename: str,
    join_key: Optional[str] = None,
    quality: Optional[str] = None,
) -> Response:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    root = object_registry.theater_manager.theater(theater_id).stamps_dir().resolve()
    image = (root / filename).resolve()
    if root not in image.parents:
        raise HTTPException(status_code=400, detail="Invalid stamp path")
    if not image.is_file() or image.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        raise HTTPException(status_code=404, detail="Theater stamp not found")
    target_file = image
    target_quality = _resolve_requested_quality(quality)
    if target_quality is not None and image.suffix.lower() == ".webp":
        target_file = await asyncio.to_thread(_get_or_create_low_quality_webp, theater_id, image, target_quality)
    response = FileResponse(
        target_file,
        stat_result=target_file.stat(),
        headers={
            "Cache-Control": "private, max-age=3600",
            "Vary": "Cookie",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )
    if StaticFiles().is_not_modified(response.headers, request.headers):
        return NotModifiedResponse(response.headers)
    return response

@app.get("/theaters/{theater_id}/references/{filename:path}")
async def serve_theater_reference(
    request: Request,
    theater_id: str,
    filename: str,
    join_key: Optional[str] = None,
    quality: Optional[str] = None,
) -> Response:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    ref_dir = object_registry.theater_manager.theater(theater_id).references_dir()
    file_path = (ref_dir / filename).resolve()
    if ref_dir.resolve() not in file_path.parents and file_path != ref_dir:
        raise HTTPException(status_code=400, detail="Invalid reference path")
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Theater reference file not found")
    from components.reference_images import reference_image_type

    target_file = file_path
    target_quality = _resolve_requested_quality(quality)
    if target_quality is not None and file_path.suffix.lower() == ".webp":
        target_file = await asyncio.to_thread(_get_or_create_low_quality_webp, theater_id, file_path, target_quality)

    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Cache-Control": "private, max-age=3600",
        "Vary": "Cookie",
    }
    stat_result = target_file.stat()
    try:
        media_type = await asyncio.to_thread(reference_image_type, target_file.name, target_file.read_bytes())
    except ValueError:
        # Existing deployments may contain documents accepted before validation.
        fallback_resp = FileResponse(target_file, media_type="application/octet-stream", filename=target_file.name, headers=headers, stat_result=stat_result)
        if StaticFiles().is_not_modified(fallback_resp.headers, request.headers):
            return NotModifiedResponse(fallback_resp.headers)
        return fallback_resp
    response = FileResponse(target_file, media_type=media_type, headers=headers, stat_result=stat_result)
    if StaticFiles().is_not_modified(response.headers, request.headers):
        return NotModifiedResponse(response.headers)
    return response

@app.get("/theaters/{theater_id}/playlists/{playlist_name}/{filename:path}")
async def serve_theater_playlist_track(
    request: Request,
    theater_id: str,
    playlist_name: str,
    filename: str,
    join_key: Optional[str] = None,
) -> Response:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    playlists_root = object_registry.theater_manager.theater(theater_id).playlists_dir().resolve()
    playlist_root = (playlists_root / playlist_name).resolve()
    file_path = (playlist_root / filename).resolve()
    if playlists_root not in playlist_root.parents or playlist_root not in file_path.parents:
        raise HTTPException(status_code=400, detail="Invalid playlist path")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Theater playlist track not found")
    from components.playlist_audio import playlist_audio_type

    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'; media-src 'self'",
        "Cache-Control": "private, max-age=3600",
        "Vary": "Cookie",
    }
    stat_result = file_path.stat()
    try:
        media_type = await asyncio.to_thread(playlist_audio_type, file_path.name, file_path.read_bytes())
    except ValueError:
        quarantine_headers = {
            **headers,
            "Content-Security-Policy": "sandbox; default-src 'none'",
        }
        fallback_resp = FileResponse(
            file_path,
            media_type="application/octet-stream",
            filename=file_path.name,
            headers=quarantine_headers,
            stat_result=stat_result,
        )
        if StaticFiles().is_not_modified(fallback_resp.headers, request.headers):
            return NotModifiedResponse(fallback_resp.headers)
        return fallback_resp
    response = FileResponse(file_path, media_type=media_type, headers=headers, stat_result=stat_result)
    if StaticFiles().is_not_modified(response.headers, request.headers):
        return NotModifiedResponse(response.headers)
    return response

@app.get("/theaters/{theater_id}/animations/{filename:path}")
async def serve_theater_animation(
    request: Request,
    theater_id: str,
    filename: str,
    join_key: str | None = None,
    quality: str | None = None,
) -> Response:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    theater = object_registry.theater_manager.theater(theater_id)
    try:
        file_path = safe_asset_path(theater.directory(), f"animations/{filename}")
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Invalid animation path") from error
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Theater animation file not found")
    target_file = file_path
    target_quality = _resolve_requested_quality(quality)
    if target_quality is not None and file_path.suffix.lower() == ".webp":
        target_file = await asyncio.to_thread(_get_or_create_low_quality_webp, theater_id, file_path, target_quality)
    response = FileResponse(target_file, headers={
        "Cache-Control": "private, max-age=3600", "Vary": "Cookie",
        "X-Content-Type-Options": "nosniff",
    }, stat_result=target_file.stat())
    if StaticFiles().is_not_modified(response.headers, request.headers):
        return NotModifiedResponse(response.headers)
    return response


@app.get("/theaters/{theater_id}/avatars/{avatar_id}/{filename:path}")
async def serve_theater_avatar(
    request: Request, theater_id: str, avatar_id: str, filename: str,
) -> FileResponse:
    await _require_canvas_access_async(request, theater_id)
    _safe_path_param(theater_id, "theater_id")
    theater = object_registry.theater_manager.theater(theater_id)
    try:
        target = safe_asset_path(theater.directory(), f"avatars/{avatar_id}/{filename}")
    except ValueError as error:
        raise HTTPException(status_code=404, detail="Avatar asset not found") from error
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Avatar asset not found")
    media_type = (
        "model/gltf-binary" if filename == "model.glb"
        else "text/plain; charset=utf-8" if Path(filename).suffix.lower() in SHADER_EXTENSIONS
        else None
    )
    return FileResponse(
        target,
        media_type=media_type,
        headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"},
    )


def _is_private_story_database(path: Path) -> bool:
    name = path.name.casefold()
    return any(name == database or name.startswith(f"{database}-") for database in ("story.sqlite", "story_adk.sqlite"))


@app.get("/theaters/{theater_id}/output/{filename:path}")
async def serve_theater_output(
    request: Request,
    theater_id: str,
    filename: str,
    join_key: Optional[str] = None,
    quality: Optional[str] = None,
) -> Response:
    await _require_canvas_access_async(request, theater_id, join_key=join_key)
    _safe_path_param(theater_id, "theater_id")
    output_dir = object_registry.theater_manager.theater(theater_id).output_dir()
    resolved_output_dir = output_dir.resolve()
    file_path = (output_dir / filename).resolve()
    if resolved_output_dir not in file_path.parents:
        raise HTTPException(status_code=400, detail="Invalid output path")
    if not file_path.exists():
        # Check subdirectories of output directory (e.g. output/images/filename)
        sub_path = (output_dir / "images" / filename).resolve()
        if resolved_output_dir in sub_path.parents and sub_path.exists():
            file_path = sub_path
        else:
            safe_name = Path(filename).name
            if not safe_name or safe_name != filename or any(ch in safe_name for ch in "*?[]"):
                raise HTTPException(status_code=404, detail="Theater output file not found")
            found = [
                candidate
                for candidate in resolved_output_dir.rglob("*")
                if candidate.is_file() and candidate.name == safe_name
            ]
            if found:
                file_path = found[0]
            else:
                raise HTTPException(status_code=404, detail="Theater output file not found")
    if not file_path.is_file() or _is_private_story_database(file_path.resolve()):
        raise HTTPException(status_code=404, detail="Theater output file not found")

    target_file = file_path
    target_quality = _resolve_requested_quality(quality)
    if target_quality is not None and file_path.suffix.lower() == ".webp":
        target_file = await asyncio.to_thread(_get_or_create_low_quality_webp, theater_id, file_path, target_quality)

    output_headers = {
        "Cache-Control": "no-store" if filename == "story_log.jsonl" else "private, max-age=3600",
        "Vary": "Cookie",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
    }
    response = FileResponse(target_file, headers=output_headers, stat_result=target_file.stat())
    if filename != "story_log.jsonl" and StaticFiles().is_not_modified(response.headers, request.headers):
        return NotModifiedResponse(response.headers)
    return response

# ========================================
# Deployer & Theater API Endpoints
# ========================================

@app.post("/api/theaters/resolve-join-key")
def resolve_join_key(req: ResolveJoinKeyRequest, request: Request, response: Response):
    dep = object_registry.db.get_theater_by_join_key(req.join_key)
    if not dep:
        raise HTTPException(status_code=404, detail="Invalid Join Key. No matching active theater found.")

    meta = object_registry.theater_manager.get_theater(dep["theater_id"])
    if not meta:
        db_meta = object_registry.db.get_theater_metadata_from_db(dep["theater_id"])
        if not db_meta:
            raise HTTPException(status_code=404, detail="Theater files no longer exist.")
        meta = TheaterMetadata(**db_meta)

    _grant_canvas_access(response, request, meta.theater_id, dep["join_key"])
    return {"status": "ok", "theater_id": meta.theater_id, "name": meta.name, "user_id": dep.get("user_id")}

class TheaterSummary(BaseModel):
    theater_id: str
    name: str = ""
    status: str = "created"
    join_key: str = ""
    created_at: str = ""
    last_used_at: str = ""
    is_owner: bool = True
    mounted_references: list[str] = Field(default_factory=list)
    mounted_playlists: dict[str, list[str]] = Field(default_factory=dict)

    def __getitem__(self, item: str) -> str | bool | list[str] | dict[str, list[str]]:
        if item == "theater_id":
            return self.theater_id
        if item == "name":
            return self.name
        if item == "status":
            return self.status
        if item == "join_key":
            return self.join_key
        if item == "created_at":
            return self.created_at
        if item == "last_used_at":
            return self.last_used_at
        if item == "is_owner":
            return self.is_owner
        if item == "mounted_references":
            return self.mounted_references
        if item == "mounted_playlists":
            return self.mounted_playlists
        raise KeyError(item)

    def get(
        self,
        item: str,
        default: str | bool | list[str] | dict[str, list[str]] | None = None,
    ) -> str | bool | list[str] | dict[str, list[str]] | None:
        if item in {
            "theater_id",
            "name",
            "status",
            "join_key",
            "created_at",
            "last_used_at",
            "is_owner",
            "mounted_references",
            "mounted_playlists",
        }:
            return self[item]
        return default


@app.get("/api/theaters", response_model=list[TheaterSummary])
def list_theaters(request: Request) -> list[TheaterSummary]:
    """List deployed theaters for the authenticated user without leaking private canvas state or config."""
    current_user = get_current_user(request)
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required to view theaters.")

    current_user_id = current_user["id"]
    result: list[TheaterSummary] = []
    for record in object_registry.db.get_user_theater_records(current_user_id):
        theater_id = record["theater_id"]
        disk_metadata = object_registry.theater_manager.get_theater(theater_id)
        raw_meta = disk_metadata.model_dump() if disk_metadata else record.get("metadata", {})
        last_used = record.get("last_used_at") or raw_meta.get("created_at") or ""
        summary = TheaterSummary(
            theater_id=theater_id,
            name=raw_meta.get("name") or theater_id,
            status=raw_meta.get("status", "created"),
            join_key=raw_meta.get("join_key", ""),
            created_at=raw_meta.get("created_at", ""),
            last_used_at=last_used,
            is_owner=True,
            mounted_references=raw_meta.get("mounted_references", []),
            mounted_playlists=raw_meta.get("mounted_playlists", {}),
        )
        result.append(summary)

    result.sort(key=lambda theater: theater.last_used_at or theater.created_at, reverse=True)
    return result


@app.get("/api/adventures")
def list_adventures_endpoint(request: Request, response: Response, refresh: bool = False) -> list[dict[str, JsonValue]]:
    """List premade adventures stored in GCS/shared storage sorted newest first."""
    adventures = object_registry.adventure_service.list_adventures(force_refresh=refresh)
    user = get_current_user(request, record_activity=False)
    scores = object_registry.db.adventure_scores(user["id"] if user else None)
    response.headers["Cache-Control"] = "private, no-store"
    # The adventure service shares cached metadata across visitors.
    default_score: AdventureScore = {"score": 0, "upvotes": 0, "total_votes": 0, "my_vote": 0}
    return [{**adv, **scores.get(adv["id"], default_score)} for adv in adventures]


class AdventureVoteRequest(BaseModel):
    direction: Literal["up", "down"]


@app.post("/api/adventures/{adventure_id}/vote")
def vote_on_adventure(request: Request, adventure_id: str, ballot: AdventureVoteRequest) -> dict[str, int]:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to vote.")
    get_adventure_endpoint(adventure_id)
    result: AdventureScore = object_registry.db.vote_on_adventure(
        adventure_id, user["id"], 1 if ballot.direction == "up" else -1
    )
    return dict(result)


@app.get("/api/adventures/{adventure_id}")
def get_adventure_endpoint(adventure_id: str):
    """Get metadata for a specific premade adventure."""
    _safe_path_param(adventure_id, "adventure_id")
    adv = object_registry.adventure_service.get_adventure(adventure_id)
    if not adv:
        raise HTTPException(status_code=404, detail="Adventure not found")
    return adv


@app.get("/api/adventures/{adventure_id}/cover")
def get_adventure_cover_endpoint(adventure_id: str):
    """Stream or return the cover image of a premade adventure."""
    _safe_path_param(adventure_id, "adventure_id")
    res = object_registry.adventure_service.get_adventure_cover(adventure_id)
    if not res:
        raise HTTPException(status_code=404, detail="Cover image not found")
    content, ctype = res
    return Response(content=content, media_type=ctype)


@app.get("/api/games")
def list_games_endpoint(refresh: bool = False) -> list[dict[str, JsonValue]]:
    """List pre-defined games stored in GCS/shared storage sorted newest first."""
    return object_registry.game_service.list_games(force_refresh=refresh)


@app.get("/api/games/{game_id}")
def get_game_endpoint(game_id: str) -> dict[str, JsonValue]:
    """Get metadata for a specific pre-defined game."""
    _safe_path_param(game_id, "game_id")
    game = object_registry.game_service.get_game(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    return game


@app.get("/api/games/{game_id}/cover")
def get_game_cover_endpoint(game_id: str) -> Response:
    """Stream or return the cover image of a pre-defined game."""
    _safe_path_param(game_id, "game_id")
    res = object_registry.game_service.get_game_cover(game_id)
    if not res:
        raise HTTPException(status_code=404, detail="Cover image not found")
    content, ctype = res
    return Response(content=content, media_type=ctype)


@app.get("/api/avatars")
def list_avatars_endpoint(refresh: bool = False) -> list[dict[str, JsonValue]]:
    """List pre-defined avatars stored in GCS/shared storage sorted newest first."""
    return object_registry.avatar_service.list_avatars(force_refresh=refresh)


@app.get("/api/avatars/{avatar_id}")
def get_avatar_endpoint(avatar_id: str) -> dict[str, JsonValue]:
    """Get metadata for a specific pre-defined avatar."""
    _safe_path_param(avatar_id, "avatar_id")
    avatar = object_registry.avatar_service.get_avatar(avatar_id)
    if not avatar:
        raise HTTPException(status_code=404, detail="Avatar not found")
    return avatar


@app.get("/api/avatars/{avatar_id}/cover")
def get_avatar_cover_endpoint(avatar_id: str) -> Response:
    """Stream or return the cover image of a pre-defined avatar."""
    _safe_path_param(avatar_id, "avatar_id")
    res = object_registry.avatar_service.get_avatar_cover(avatar_id)
    if not res:
        raise HTTPException(status_code=404, detail="Cover image not found")
    content, ctype = res
    return Response(content=content, media_type=ctype)


@app.get("/api/theaters/default-config")
async def get_default_theater_config():
    """Return the complete creation-editor baseline from theater_default.yaml."""
    config = deepcopy(get_theater_default_config())
    return {"config_yaml": yaml.safe_dump(config, default_flow_style=False, sort_keys=False)}

@app.get("/api/theaters/{theater_id}")
async def get_theater(theater_id: str, request: Request):
    """Retrieve metadata and mounted assets for a specific theater."""
    # Access validation already resolves the authenticated principal and the
    # deployment. Reuse both request-scoped results below rather than issuing
    # another deployment lookup for this same theater.
    deployment = await _require_canvas_access_async(request, theater_id)
    theater_dir = object_registry.theater_manager.theater(theater_id).directory()
    if not theater_dir.exists() or not (theater_dir / "theater.json").exists():
        object_registry.theater_repository.reconstruct_theater(theater_id, theater_dir)

    meta = object_registry.theater_manager.get_theater(theater_id)
    if not meta and theater_dir.exists() and (theater_dir / "theater.yaml").is_file():
        theater_config = object_registry.theater_manager.get_theater_config(theater_id)
        name_val = str(deployment.get("name") or theater_id)
        join_key_val = str(deployment.get("join_key") or "")
        meta = TheaterMetadata(theater_id=theater_id, name=name_val, join_key=join_key_val or "KEY-test", config=theater_config, status="deployed")
        object_registry.theater_manager._save_metadata(meta)
    if not meta:
        raise HTTPException(status_code=404, detail="Theater not found")

    current_user = await get_current_user_async(request, record_activity=False)
    owner_id = deployment.get("user_id")
    is_owner = (current_user is not None and owner_id == current_user["id"])
    active_orator_id = deployment.get("active_orator_id")
    is_active_orator = (
        current_user is not None
        and (
            active_orator_id == current_user["id"]
            or (active_orator_id is None and is_owner)
        )
    )
    raw_allowed = deployment.get("contributors") or "[]"
    try:
        allowed_ids = json.loads(raw_allowed) if isinstance(raw_allowed, str) else list(raw_allowed)
    except Exception:
        allowed_ids = []
    is_contributor = current_user is not None and current_user["id"] in allowed_ids

    # Analytics must not hold up the canvas reload, especially with a remote DB.
    client_ip = request.client.host if request.client else None
    asyncio.create_task(
        object_registry.db.record_theater_view_async(
            theater_id,
            current_user["id"] if current_user else None,
            client_ip,
        )
    )

    config_path = theater_dir / "theater.yaml"
    if config_path.is_file():
        try:
            yaml_text = await asyncio.to_thread(config_path.read_text, encoding="utf-8")
            meta.config = parse_theater_config_yaml(yaml_text, allow_empty=True)
        except (OSError, UnicodeError, TheaterConfigUpdateError):
            logger.warning("Using saved metadata for theater %s with unreadable YAML", theater_id)
    meta_dict = meta.model_dump()
    meta_dict["is_owner"] = is_owner
    meta_dict["is_active_orator"] = is_active_orator
    meta_dict["is_contributor"] = is_contributor
    meta_dict["is_adventure_mode"] = bool(
        meta_dict.get("config", {}).get("story_planning", {}).get("adventure_mode", False)
    )
    if deployment.get("join_key"):
        meta_dict["join_key"] = deployment["join_key"]
    elif not is_owner:
        meta_dict["join_key"] = "🔒 Owner Only"

    return {
        "metadata": meta_dict,
        "references": object_registry.theater_manager.get_theater_references(theater_id),
        "playlists": object_registry.theater_manager.get_theater_playlists(theater_id),
    }

@app.get("/api/theaters/{theater_id}/config")
async def get_theater_config_endpoint(theater_id: str, request: Request):
    """Get raw theater.yaml configuration for a theater session."""
    await _require_canvas_access_async(request, theater_id)
    _safe_path_param(theater_id, "theater_id")

    theater_dir = object_registry.theater_manager.theater(theater_id).directory()
    yaml_path = theater_dir / "theater.yaml"

    if not yaml_path.exists():
        get_theater_config(theater_id, theater_manager=object_registry.theater_manager)

    if yaml_path.exists():
        try:
            content = yaml_path.read_text(encoding="utf-8")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to read theater.yaml: {e}")
    else:
        default_config = get_theater_default_config()
        content = yaml.safe_dump(default_config, default_flow_style=False)

    return {"theater_id": theater_id, "config_yaml": content}

@app.post("/api/theaters/{theater_id}/config")
async def save_theater_config_endpoint(
    theater_id: str,
    req: SaveTheaterConfigRequest,
    request: Request,
) -> dict[str, str]:
    """Save raw theater.yaml configuration directly to local theater directory and DB."""
    _safe_path_param(theater_id, "theater_id")
    current_user = await get_current_user_async(request)
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    deployment = object_registry.db.get_deployment(theater_id)
    if not deployment:
        raise HTTPException(status_code=404, detail="Theater not found.")
    if deployment.get("user_id") is None or deployment["user_id"] != current_user["id"]:
        raise HTTPException(status_code=403, detail="Only the theater owner can modify theater configuration.")

    try:
        config_data = yaml.safe_load(req.config_yaml)
        if config_data is None:
            config_data = {}
        if not isinstance(config_data, dict):
            raise HTTPException(status_code=400, detail="Invalid YAML: Root structure must be a mapping/object.")
    except yaml.YAMLError as err:
        raise HTTPException(status_code=400, detail=f"YAML Syntax Error: {err}")
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Failed to parse YAML: {err}")

    # Save to local theater directory
    theater_dir = object_registry.theater_manager.theater(theater_id).directory()
    theater_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = theater_dir / "theater.yaml"

    async with checkout_locks.setdefault(theater_id, asyncio.Lock()):
        atomic_write_text(yaml_path, req.config_yaml)

    return {
        "status": "ok",
        "message": "Saved directly to current theater. Restart to apply configs, and ensure you save the theater state to keep these settings.",
        "theater_id": theater_id
    }

def _apply_theater_config_yaml(theater_id: str, config_yaml: str) -> None:
    """Write validated theater.yaml to disk and refresh cached runtime metadata."""
    theater_dir = object_registry.theater_manager.theater(theater_id).directory()
    theater_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = theater_dir / "theater.yaml"
    atomic_write_text(yaml_path, config_yaml)
    object_registry.theater_manager.notify_storage_changed(theater_id)
    metadata = object_registry.theater_manager.get_theater(theater_id)
    if metadata is not None:
        loaded = yaml.safe_load(config_yaml) or {}
        if type(loaded) is dict:
            metadata.config = TypeAdapter(dict[str, JsonValue]).validate_python(loaded)
            object_registry.theater_manager._save_metadata(metadata)
    object_registry.canvas_states.reload_package(theater_id)
    theater_access_cache.invalidate_theater(theater_id)


async def _require_settings_owner(theater_id: str, request: Request) -> None:
    _safe_path_param(theater_id, "theater_id")
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(401, "Authentication required.")
    deployment = await asyncio.to_thread(object_registry.db.get_deployment, theater_id)
    if not deployment:
        raise HTTPException(404, "Theater not found.")
    if deployment.get("user_id") != user["id"]:
        raise HTTPException(403, "Only the theater owner can edit settings.")


def _read_settings_yaml(theater_id: str) -> str:
    manager = object_registry.theater_manager
    path = manager.theater(theater_id).directory() / "theater.yaml"
    if not path.is_file():
        object_registry.theater_repository.reconstruct_theater(theater_id, path.parent)
    if not path.is_file():
        get_theater_config(theater_id, theater_manager=manager)
    return path.read_text(encoding="utf-8")


@app.get("/api/theaters/{theater_id}/config/settings")
async def list_theater_settings(theater_id: str, request: Request, response: Response) -> list[TheaterSetting]:
    await _require_settings_owner(theater_id, request)
    async with checkout_locks.setdefault(theater_id, asyncio.Lock()):
        yaml_text = await asyncio.to_thread(_read_settings_yaml, theater_id)
        try:
            current = parse_theater_config_yaml(yaml_text, allow_empty=True)
            settings = searchable_settings(current, get_app_config())
        except TheaterConfigUpdateError as error:
            raise HTTPException(422, "The current theater configuration could not be read.") from error
    response.headers["Cache-Control"] = "no-store"
    return settings


def _persist_setting_yaml(theater_id: str, previous_yaml: str, updated_yaml: str, setting: TheaterSetting) -> None:
    manager = object_registry.theater_manager
    builder = TheaterBuilderStore(manager.base_dir, object_registry.db, manager.notify_storage_changed)
    draft = builder.load(theater_id)
    path = manager.theater(theater_id).directory() / "theater.yaml"
    try:
        atomic_write_text(path, updated_yaml)
        if draft is not None:
            revised = draft.model_copy(update={"revision": draft.revision + 1})
            if draft.saved_revision == draft.revision:
                revised.saved_revision = revised.revision
            builder.save_info(revised)
        object_registry.theater_repository.update_theater_config(
            theater_id, lambda previous: patch_saved_setting_yaml(previous, setting),
        )
    except Exception:
        atomic_write_text(path, previous_yaml)
        if draft is not None:
            builder.save_info(draft)
        raise


@app.patch("/api/theaters/{theater_id}/config/settings")
async def save_theater_setting(theater_id: str, update: SettingUpdate, request: Request) -> TheaterSetting:
    await _require_settings_owner(theater_id, request)
    async with checkout_locks.setdefault(theater_id, asyncio.Lock()):
        yaml_text = await asyncio.to_thread(_read_settings_yaml, theater_id)
        try:
            current = parse_theater_config_yaml(yaml_text, allow_empty=True)
            setting, updated_yaml = update_setting(current, get_app_config(), update)
        except SettingConflictError as error:
            raise HTTPException(409, str(error)) from error
        except TheaterConfigUpdateError as error:
            raise HTTPException(422, str(error)) from error

        if updated_yaml is not None:
            try:
                await asyncio.to_thread(_persist_setting_yaml, theater_id, yaml_text, updated_yaml, setting)
            except Exception as error:
                logger.exception("Failed to save theater setting for %s", theater_id)
                raise HTTPException(503, "Could not save the setting. Try again.") from error
            object_registry.canvas_states.schedule_package_reload(theater_id)
        return setting


@app.post("/api/theaters/{theater_id}/config/natural-language")
async def update_theater_config_natural_language(
    theater_id: str,
    req: NaturalLanguageConfigRequest,
    request: Request,
) -> dict[str, JsonValue]:
    """Update theater.yaml from a natural-language owner request, validate, and persist."""
    _safe_path_param(theater_id, "theater_id")
    if not req.prompt.strip():
        raise HTTPException(status_code=400, detail="Describe the configuration change you want to make.")

    current_user = await get_current_user_async(request)
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    owner_id = int(current_user["id"])

    async with _billing_locks.setdefault(owner_id, asyncio.Lock()), checkout_locks.setdefault(theater_id, asyncio.Lock()):
        deployment = await asyncio.to_thread(object_registry.db.get_deployment, theater_id)
        if not deployment:
            raise HTTPException(status_code=404, detail="Theater not found.")
        if deployment.get("user_id") is None or deployment["user_id"] != owner_id:
            raise HTTPException(status_code=403, detail="Only the theater owner can modify theater configuration.")

        cost = float(object_registry.pricing_controller.get_rates()["theater_editor_assistant_credit_rate"])
        user = await asyncio.to_thread(object_registry.db.get_user_by_id, owner_id)
        if not user or float(user["credits"]) < cost:
            raise HTTPException(
                status_code=402,
                detail=f"Updating theater configuration requires {cost:g} credits. Top up your credits to continue.",
            )

        theater_dir = object_registry.theater_manager.theater(theater_id).directory()
        yaml_path = theater_dir / "theater.yaml"
        if not yaml_path.exists():
            await asyncio.to_thread(get_theater_config, theater_id, theater_manager=object_registry.theater_manager)
        if yaml_path.exists():
            current_yaml = await asyncio.to_thread(yaml_path.read_text, encoding="utf-8")
        else:
            default_config = get_theater_default_config()
            current_yaml = yaml.safe_dump(default_config, default_flow_style=False, sort_keys=False)

        try:
            app_config = TypeAdapter(dict[str, JsonValue]).validate_python(get_app_config())
            updater = build_default_theater_config_updater(app_config)
            result = await asyncio.to_thread(updater.propose_update, current_yaml, req.prompt)
        except TheaterConfigUpdateError as error:
            logger.warning("Natural-language theater config validation failed for %s: %s", theater_id, error)
            raise HTTPException(
                status_code=502,
                detail=f"Could not apply a valid configuration update: {error} No credits were charged.",
            ) from error
        except Exception as error:
            logger.exception("Natural-language theater config update failed for %s", theater_id)
            raise HTTPException(
                status_code=502,
                detail="Could not generate a valid theater configuration update. No credits were charged. Please try again.",
            ) from error

        if not result.changed:
            return {
                "status": "unchanged",
                "theater_id": theater_id,
                "changed": False,
                "summary": result.summary,
                "changes": [],
                "config_yaml": result.config_yaml,
                "credits_charged": 0.0,
                "credits": float(user["credits"]),
            }

        object_registry.live_agent_manager.stop_session(theater_id)
        await asyncio.to_thread(_apply_theater_config_yaml, theater_id, result.config_yaml)
        saved = await _export_canvas_theater_async(theater_id, lock_held=True)
        if not saved:
            await asyncio.to_thread(_apply_theater_config_yaml, theater_id, current_yaml)
            raise HTTPException(
                status_code=503,
                detail="Could not save the updated theater configuration. No credits were charged. Please try again.",
            )

        try:
            updated = await asyncio.to_thread(
                object_registry.db.record_user_usage,
                owner_id,
                credit_cost=cost,
                idempotency_key=f"theater:nl_config:{theater_id}:{uuid.uuid4().hex}",
            )
        except Exception as error:
            logger.exception("Natural-language theater config billing failed for %s", theater_id)
            raise HTTPException(
                status_code=503,
                detail="Configuration saved, but credit settlement failed. Please refresh your balance.",
            ) from error

        auth_session_cache.invalidate_user(owner_id)
        return {
            "status": "saved",
            "theater_id": theater_id,
            "changed": True,
            "summary": result.summary,
            "changes": [change.model_dump(mode="json") for change in result.changes],
            "config_yaml": result.config_yaml,
            "credits_charged": cost,
            "credits": float(updated["credits"]),
        }


@app.post("/api/theaters/format-yaml")
async def format_yaml_endpoint(req: SaveTheaterConfigRequest):
    """Validate and format a YAML string, returning pretty-printed YAML or syntax error details."""
    try:
        data = yaml.safe_load(req.config_yaml)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Invalid YAML: Root structure must be a mapping/object.")
        formatted = yaml.safe_dump(data, default_flow_style=False, sort_keys=False)
        return {"status": "ok", "formatted_yaml": formatted}
    except yaml.YAMLError as err:
        raise HTTPException(status_code=400, detail=f"YAML Syntax Error: {err}")
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Failed to format YAML: {err}")


def configure_with_assets(
    config: Dict[str, Any],
    *,
    special_instructions: str = "",
    style: str = "",
    enable_image_generation: bool = True,
    use_generated_music: bool = False,
    enable_sound_effects: bool = False,
    enable_scene_animations: bool = False,
    enable_interactive_canvas: bool = False,
    enable_adventure_mode: bool = False,
    story_planning_style: str = "",
) -> Dict[str, Any]:
    """Applies asset/form configuration options onto a base theater configuration."""
    agent_config = config.setdefault("live_agent", {})
    if not isinstance(agent_config, dict):
        raise HTTPException(status_code=400, detail="Invalid theater configuration: agent must be a mapping.")
    if special_instructions:
        agent_config["special_instructions"] = special_instructions

    image_config = config.setdefault("image_generation", {})
    if not isinstance(image_config, dict):
        raise HTTPException(status_code=400, detail="Invalid theater configuration: image_generation must be a mapping.")
    if style:
        image_config["style"] = style
    image_config["enabled"] = enable_image_generation

    music_config = config.setdefault("music", {})
    if not isinstance(music_config, dict):
        raise HTTPException(status_code=400, detail="Invalid theater configuration: music must be a mapping.")
    music_config["use_generated_music"] = use_generated_music

    sound_effects_config = config.setdefault("sound_effects", {})
    if type(sound_effects_config) is not dict:
        raise HTTPException(status_code=400, detail="Invalid theater configuration: sound_effects must be a mapping.")
    sound_effects_config["enabled"] = enable_sound_effects

    animation_config = config.setdefault("animation", {})
    if not isinstance(animation_config, dict):
        raise HTTPException(status_code=400, detail="Invalid theater configuration: animation must be a mapping.")
    animation_config["generation_enabled"] = enable_scene_animations

    interactive_canvas_config = config.setdefault("interactive_canvas", {})
    if not isinstance(interactive_canvas_config, dict):
        raise HTTPException(status_code=400, detail="Invalid theater configuration: interactive_canvas must be a mapping.")
    interactive_canvas_config["enabled"] = enable_interactive_canvas

    story_planning_config = config.setdefault("story_planning", {})
    if not isinstance(story_planning_config, dict):
        raise HTTPException(status_code=400, detail="Invalid theater configuration: story_planning must be a mapping.")
    story_planning_config["adventure_mode"] = enable_adventure_mode
    if story_planning_style:
        story_planning_config["style"] = story_planning_style
    if enable_adventure_mode:
        config.pop("avatar", None)

    return config


def build_theater_config(
    *,
    creation_mode: str = "blank",
    folder_config_yaml: Optional[Union[str, dict]] = None,
    adv_config: Optional[dict] = None,
    special_instructions: str = "",
    style: str = "",
    enable_image_generation: bool = True,
    use_generated_music: bool = False,
    enable_sound_effects: bool = False,
    enable_scene_animations: bool = False,
    enable_interactive_canvas: bool = False,
    enable_adventure_mode: bool = False,
    story_planning_style: str = "",
) -> Dict[str, Any]:
    """Build theater configuration according to source/mode.

    - If uploaded from a folder or sourced from an adventure, don't bother with theater_default.yaml.
    - Otherwise use theater_default.yaml and apply updates from configure_with_assets.
    """
    if creation_mode == "folder":
        if not folder_config_yaml:
            raise HTTPException(status_code=400, detail="Folder uploads must include a theater.yaml file.")
        try:
            theater_config = yaml.safe_load(folder_config_yaml) if isinstance(folder_config_yaml, str) else folder_config_yaml
            if not isinstance(theater_config, dict):
                raise ValueError("Theater configuration must be a YAML mapping.")
        except (yaml.YAMLError, ValueError) as error:
            raise HTTPException(status_code=400, detail=f"Invalid theater configuration: {error}")

    elif adv_config:
        theater_config = deepcopy(adv_config)
        if enable_adventure_mode or creation_mode == "adventure":
            theater_config.setdefault("story_planning", {})["adventure_mode"] = True

    else:
        theater_config = get_theater_default_config()
        configure_with_assets(
            theater_config,
            special_instructions=special_instructions,
            style=style,
            enable_image_generation=enable_image_generation,
            use_generated_music=use_generated_music,
            enable_sound_effects=enable_sound_effects,
            enable_scene_animations=enable_scene_animations,
            enable_interactive_canvas=enable_interactive_canvas,
            enable_adventure_mode=enable_adventure_mode,
            story_planning_style=story_planning_style,
        )

    return theater_config


@app.post("/api/theaters/create-and-deploy")
async def create_and_deploy_theater(request: Request):
    """API endpoint to handle multi-file asset upload and deploy a theater."""
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required to deploy theaters.")

    form = await request.form()
    name = str(form.get("name", "Narratron Theater"))
    style = str(form.get("agent_style", "")).strip()
    special_instructions = str(form.get("agent_special_instructions", "")).strip()
    creation_mode = str(form.get("creation_mode", "blank"))
    folder_config_yaml = form.get("folder_theater_config_yaml")
    advanced_config = form.get("advanced_config")
    use_generated_music = str(form.get("use_generated_music", "false")).lower() == "true"
    enable_sound_effects = str(form.get("enable_sound_effects", "false")).lower() == "true"
    # Default to enabled so older clients and existing integrations retain
    # their current behavior when they do not send the new field.
    enable_image_generation = str(form.get("enable_image_generation", "true")).lower() == "true"
    enable_scene_animations = str(form.get("enable_scene_animations", "false")).lower() == "true"
    enable_interactive_canvas = str(form.get("enable_interactive_canvas", "false")).lower() == "true"
    enable_adventure_mode = (
        creation_mode == "adventure"
        or str(form.get("enable_adventure_mode", "false")).lower() == "true"
    )
    story_planning_style = str(form.get("story_planning_style", "")).strip()
    if len(story_planning_style) > 500:
        raise HTTPException(status_code=400, detail="Story planning style must be 500 characters or fewer.")

    preset_adventure_id = str(form.get("preset_adventure_id", "")).strip()
    reference_files = []
    playlists_data = {}
    lore_files = []
    adventure_metadata = None
    catalog_assets: dict[str, storage.Blob] = {}

    # If an adventure preset is chosen, load its assets first
    adv_config: dict = {}
    if preset_adventure_id:
        adv_refs, adv_playlists, adv_lore, adv_config = await asyncio.to_thread(
            object_registry.adventure_service.load_adventure_assets, preset_adventure_id,
            catalog_assets=catalog_assets,
        )
        reference_files.extend(adv_refs)
        lore_files.extend(adv_lore)
        for pl_name, tracks in adv_playlists.items():
            if pl_name not in playlists_data:
                playlists_data[pl_name] = []
            playlists_data[pl_name].extend(tracks)
        adventure_metadata = object_registry.adventure_service.get_adventure(preset_adventure_id)

    # Important to provide music for first time experience. Blank theater will not have any music tracks by default
    # otherwise. Adventures launched from adventures/ or deploy/ should not attach the default playlist.
    if creation_mode == "blank":
        quick_deploy_track = PROJECT_ROOT / "example_theater" / "playlists" / "default" / "new story.mp3"
        if not quick_deploy_track.is_file():
            quick_deploy_track = PROJECT_ROOT / "example_theater" / "playlists" / "default" / "new_story.mp3"
        if not quick_deploy_track.is_file():
            quick_deploy_track = PROJECT_ROOT / "playlists" / "default" / "new story.mp3"
        if quick_deploy_track.is_file():
            playlists_data["default"] = [("new_story.mp3", quick_deploy_track.read_bytes())]

    for key, value in form.multi_items():
        if type(value) is not str:
            upload_file: UploadFile = value
            filename = upload_file.filename or ""
            if filename:
                content = await upload_file.read(MAX_FILE_UPLOAD_BYTES + 1)
                if len(content) > MAX_FILE_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=400,
                        detail=f"File '{filename}' exceeds maximum allowed size of 10MB.",
                    )
                if not content:
                    continue
                # Check for uploaded ZIP package
                if key in ("asset_zip", "asset_package") or filename.lower().endswith(".zip"):
                    try:
                        zip_refs, zip_playlists, zip_lore, zip_config_yaml = extract_asset_package(content)
                    except ValueError as ve:
                        raise HTTPException(status_code=400, detail=str(ve))
                    reference_files.extend(zip_refs)
                    lore_files.extend(zip_lore)
                    for pl_name, tracks in zip_playlists.items():
                        if pl_name not in playlists_data:
                            playlists_data[pl_name] = []
                        playlists_data[pl_name].extend(tracks)
                    if creation_mode == "folder" and zip_config_yaml:
                        folder_config_yaml = zip_config_yaml
                elif key in ("asset_folder_files", "asset_files"):
                    # Folder upload with relative path info
                    rel_path = filename.replace("\\", "/")
                    try:
                        parts = validate_asset_path(filename)
                    except ValueError as error:
                        raise HTTPException(status_code=400, detail=str(error)) from error
                    clean_name = parts[-1] if parts else filename

                    if clean_name.lower() == "metadata.json" or filename.lower() == "metadata.json":
                        try:
                            adventure_metadata = json.loads(content.decode("utf-8"))
                        except Exception:
                            pass
                        reference_files.append(("metadata.json", content))
                    elif "/".join(parts[-2:]) in GAME_FILES:
                        reference_files.append((f"game/{parts[-1]}", content))
                    elif "game" in parts and parts.index("game") < len(parts) - 1 and (clean_name.lower().endswith(".svg") or parts[parts.index("game") + 1:] == ["panel.html"]):
                        reference_files.append(("/".join(parts[parts.index("game"):]), content))
                    elif "animations" in parts:
                        reference_files.append(("/".join(parts[parts.index("animations"):]), content))
                    elif "avatars" in parts:
                        avatar_parts = parts[parts.index("avatars"):]
                        if is_avatar_asset(avatar_parts):
                            reference_files.append(("/".join(avatar_parts), content))
                    elif "references" in parts or (
                        clean_name.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))
                        and "playlists" not in parts
                    ):
                        reference_files.append((rel_path, content))
                    elif "playlists" in parts or clean_name.lower().endswith(
                        (".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac")
                    ):
                        if "playlists" in parts:
                            idx = parts.index("playlists")
                            pl_name = parts[idx + 1] if idx + 1 < len(parts) - 1 else "default"
                        else:
                            pl_name = "default"
                        if pl_name not in playlists_data:
                            playlists_data[pl_name] = []
                        playlists_data[pl_name].append((clean_name, content))
                    elif "lore" in parts:
                        if not clean_name.lower().endswith(LORE_TEXT_EXTENSIONS):
                            raise HTTPException(status_code=400, detail="Lore documents must be .txt or .md files.")
                        if len(content) > MAX_LORE_DOCUMENT_BYTES:
                            raise HTTPException(
                                status_code=400,
                                detail=f"Lore documents must be at most {MAX_LORE_DOCUMENT_BYTES // 1024}KB.",
                            )
                        try:
                            content.decode("utf-8")
                        except UnicodeDecodeError:
                            raise HTTPException(
                                status_code=400,
                                detail="Lore documents must be UTF-8 encoded text.",
                            )
                        lore_files.append((rel_path, content))
                elif key == "reference_files":
                    try:
                        parts = validate_asset_path(filename)
                    except ValueError as error:
                        raise HTTPException(status_code=400, detail=str(error)) from error
                    reference_files.append(("/".join(parts), content))
                elif key.startswith("playlist_"):
                    pl_name = key[len("playlist_"):]
                    _safe_path_param(pl_name, "playlist_name")
                    try:
                        parts = validate_asset_path(filename)
                    except ValueError as error:
                        raise HTTPException(status_code=400, detail=str(error)) from error
                    if len(parts) != 1:
                        raise HTTPException(
                            status_code=400,
                            detail="Playlist track filename must be a single path component.",
                        )
                    if pl_name not in playlists_data:
                        playlists_data[pl_name] = []
                    playlists_data[pl_name].append((parts[0], content))

    # Build theater configuration
    if advanced_config:
        try:
            theater_config = yaml.safe_load(advanced_config) if isinstance(advanced_config, str) else advanced_config
            if not isinstance(theater_config, dict):
                raise ValueError("Theater configuration must be a YAML mapping.")
        except (yaml.YAMLError, ValueError) as error:
            raise HTTPException(status_code=400, detail=f"Invalid theater configuration: {error}")
    else:
        theater_config = build_theater_config(
            creation_mode=creation_mode,
            folder_config_yaml=folder_config_yaml,
            adv_config=adv_config,
            special_instructions=special_instructions,
            style=style,
            enable_image_generation=enable_image_generation,
            use_generated_music=use_generated_music,
            enable_sound_effects=enable_sound_effects,
            enable_scene_animations=enable_scene_animations,
            enable_interactive_canvas=enable_interactive_canvas,
            enable_adventure_mode=enable_adventure_mode,
            story_planning_style=story_planning_style,
        )

    avatar_package = enabled_avatar_package(theater_config)
    if avatar_package:
        existing_avatar_paths = {
            name.replace("\\", "/")
            for name, _ in reference_files
            if name.replace("\\", "/").startswith("avatars/")
        }
        for relative_path, avatar_source in example_theater_avatar_paths(
            PROJECT_ROOT / "example_theater",
            package=avatar_package,
        ):
            if relative_path not in existing_avatar_paths:
                reference_files.append((relative_path, avatar_source.read_bytes()))

    total_new_bytes = sum(len(c) for _, c in reference_files)
    total_new_bytes += sum(len(c) for tracks in playlists_data.values() for _, c in tracks)
    total_new_bytes += sum(len(c) for _, c in lore_files)
    if adventure_metadata:
        total_new_bytes += len(json.dumps(adventure_metadata))
    try:
        check_user_theaters_storage_allowance(user["id"], total_new_bytes, db=object_registry.db)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    theater_id = f"theater_{uuid.uuid4().hex[:8]}"
    try:
        metadata = object_registry.theater_manager.create_theater(
            name=name,
            theater_id=theater_id,
            reference_files=reference_files,
            playlists_data=playlists_data,
            lore_files=lore_files,
            theater_config=theater_config,
            metadata_json=adventure_metadata,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    deployed_meta = object_registry.theater_manager.deploy_theater(metadata.theater_id)

    deployment_recorded = False
    try:
        # Record deployment & deduct credits (0.0 cost)
        if not object_registry.db.record_deployment(
            deployed_meta.theater_id,
            user["id"],
            deployed_meta.join_key,
            cost=0.0,
            name=name or deployed_meta.name,
        ):
            raise HTTPException(
                status_code=503,
                detail="Could not register the new theater. Please try again.",
            )
        deployment_recorded = True
        if catalog_assets:
            saved = await _export_canvas_theater_async(deployed_meta.theater_id, catalog_assets)
        else:
            saved = await _export_canvas_theater_async(deployed_meta.theater_id)
        if not saved:
            raise HTTPException(
                status_code=503,
                detail="Could not save the new theater. Please try again.",
            )
    except Exception:
        if deployment_recorded:
            object_registry.db.delete_deployment(deployed_meta.theater_id)
        object_registry.theater_manager.destroy_theater(deployed_meta.theater_id)
        object_registry.theater_repository.delete_theater(deployed_meta.theater_id)
        object_registry.canvas_states.evict(deployed_meta.theater_id)
        object_registry.suggestion_service.evict(deployed_meta.theater_id)
        checkout_locks.pop(deployed_meta.theater_id, None)
        raise
    auth_session_cache.invalidate_user(user["id"])
    theater_access_cache.invalidate_theater(deployed_meta.theater_id)

    res_dict = deployed_meta.model_dump()
    res_dict["is_owner"] = True
    return {"status": "ok", "theater_id": deployed_meta.theater_id, "theater": res_dict}

@app.post("/api/theaters/{theater_id}/deploy")
def deploy_existing_theater(theater_id: str, request: Request) -> dict[str, str | TheaterMetadata]:
    """Deploy an existing theater owned by the authenticated user."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        validate_theater_id(theater_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid theater identifier: {exc}") from exc

    dep = object_registry.db.get_deployment(theater_id)
    ownership = object_registry.db.get_theater_ownership(theater_id)
    if ownership is not None:
        if ownership["status"] != "active":
            raise HTTPException(status_code=404, detail="Theater not found.")
        if ownership["owner_user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Only the theater owner can deploy this theater.")

    if not dep:
        raise HTTPException(status_code=404, detail="Theater not found.")
    if dep.get("user_id") is None or dep["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Only the theater owner can deploy this theater.")

    theater_dir = object_registry.theater_manager.theater(theater_id).directory()
    if not theater_dir.exists() or not (theater_dir / "theater.json").exists():
        reconstructed = object_registry.theater_repository.reconstruct_theater(theater_id, theater_dir)
        if not reconstructed and not (theater_dir / "theater.json").exists():
            raise HTTPException(status_code=404, detail="Theater files not found.")

    # Stop any other currently deployed theaters owned by the caller.
    owned_theater_ids = set(object_registry.db.get_user_theater_ids(int(user["id"])))
    existing_theaters = object_registry.theater_manager.list_theaters()
    for theater_meta in existing_theaters:
        if (
            theater_meta.theater_id != theater_id
            and theater_meta.theater_id in owned_theater_ids
            and theater_meta.status == "deployed"
        ):
            try:
                object_registry.theater_manager.stop_theater(theater_meta.theater_id)
            except Exception:
                logger.warning("Failed to stop previous theater '%s' during deploy", theater_meta.theater_id, exc_info=True)

    try:
        meta = object_registry.theater_manager.deploy_theater(theater_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Theater files not found.") from exc
    theater_access_cache.invalidate_theater(theater_id)
    return {"status": "ok", "theater": meta}

@app.delete("/api/theaters/{theater_id}")
def destroy_theater(theater_id: str, request: Request) -> dict[str, str]:
    """Remove and clean up a local theater instance. Requires owner login."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required to delete theaters.")

    try:
        validate_theater_id(theater_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid theater identifier: {e}") from e

    dep = object_registry.db.get_deployment(theater_id)
    if not dep:
        raise HTTPException(status_code=404, detail="Theater not found or could not be removed")

    if dep.get("user_id") is None or dep["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Permission denied. Only the theater owner can delete this theater.")

    object_registry.live_agent_manager.stop_session(theater_id=theater_id)
    disk_removed = object_registry.theater_manager.destroy_theater(theater_id)
    repo_removed = object_registry.theater_repository.delete_theater(theater_id)
    db_deleted = object_registry.db.delete_deployment(theater_id)
    theater_access_cache.invalidate_theater(theater_id)
    object_registry.canvas_states.evict(theater_id)
    object_registry.suggestion_service.evict(theater_id)
    checkout_locks.pop(theater_id, None)

    if not (disk_removed or repo_removed or db_deleted):
        raise HTTPException(status_code=404, detail="Theater not found or could not be removed")

    return {"status": "ok", "theater_id": theater_id}

@app.patch("/api/theaters/{theater_id}")
@app.post("/api/theaters/{theater_id}/retitle")
async def retitle_theater(
    theater_id: str,
    req: RetitleTheaterRequest,
    request: Request,
) -> dict[str, str]:
    """Update the title of an existing theater. Requires owner authentication."""
    _safe_path_param(theater_id, "theater_id")
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required to retitle theater.")

    dep = object_registry.db.get_deployment(theater_id)
    if not dep:
        raise HTTPException(status_code=404, detail="Theater not found.")
    if dep.get("user_id") is None or dep["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Permission denied. Only the theater owner can retitle this theater.")

    new_name = req.name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="Theater title cannot be empty.")

    meta = object_registry.theater_manager.get_theater(theater_id)
    if meta:
        meta.name = new_name
        object_registry.theater_manager._save_metadata(meta)

    object_registry.db.update_theater_name(theater_id, new_name)
    theater_access_cache.invalidate_theater(theater_id)

    return {"status": "ok", "theater_id": theater_id, "name": new_name}

# ========================================
# Baton Passing API Endpoints
# ========================================

@app.get("/api/theaters/{theater_id}/baton")
async def get_theater_baton_state(theater_id: str, request: Request):
    await _require_canvas_access_async(request, theater_id)
    state = await object_registry.db.get_theater_baton_state_async(theater_id)
    if not state:
        raise HTTPException(status_code=404, detail="Theater baton state not found.")

    connections = object_registry.canvas_states.get(theater_id).connections
    viewers = {
        user["id"]: {"id": user["id"], "username": user.get("username", "")}
        for user in connections.active_user_connections.values()
        if user and "id" in user
    }
    state["active_viewers"] = list(viewers.values())
    return state


@app.post("/api/theaters/{theater_id}/baton/contributors")
async def add_contributor(theater_id: str, req: AddContributorRequest, request: Request):
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        updated_state = await object_registry.db.add_contributor_async(theater_id, owner_id=user["id"], target_user_id=req.target_user_id)
        theater_access_cache.invalidate_theater(theater_id)
        await broadcast_baton_update(theater_id, updated_state)
        return updated_state
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/theaters/{theater_id}/baton/contributors/{target_user_id}")
async def remove_contributor(theater_id: str, target_user_id: int, request: Request):
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        updated_state = await object_registry.db.remove_contributor_async(theater_id, owner_id=user["id"], target_user_id=target_user_id)
        theater_access_cache.invalidate_theater(theater_id)
        await _sync_agent_controller(theater_id, updated_state)
        await broadcast_baton_update(theater_id, updated_state)
        return updated_state
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/theaters/{theater_id}/baton/request")
async def request_baton_pass(theater_id: str, req: RequestBatonRequest, request: Request):
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        updated_state = await object_registry.db.request_baton_async(
            theater_id,
            owner_id=user["id"],
            target_user_id=req.target_user_id,
            timeout_seconds=req.timeout_seconds or 30
        )
        await broadcast_baton_update(theater_id, updated_state)
        return updated_state
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/theaters/{theater_id}/baton/accept")
async def accept_baton_pass(theater_id: str, request: Request):
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        updated_state = await object_registry.db.accept_baton_async(theater_id, target_user_id=user["id"])
        theater_access_cache.invalidate_theater(theater_id)
        await _sync_agent_controller(theater_id, updated_state)
        await broadcast_baton_update(theater_id, updated_state)
        return updated_state
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/theaters/{theater_id}/baton/decline")
async def decline_baton_pass(theater_id: str, request: Request):
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        updated_state = await object_registry.db.decline_baton_async(theater_id, target_user_id=user["id"])
        await broadcast_baton_update(theater_id, updated_state)
        return updated_state
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/theaters/{theater_id}/baton/takeback")
async def take_back_baton(theater_id: str, request: Request):
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        updated_state = await object_registry.db.take_back_baton_async(theater_id, owner_id=user["id"])
        theater_access_cache.invalidate_theater(theater_id)
        await _sync_agent_controller(theater_id, updated_state)
        await broadcast_baton_update(theater_id, updated_state)
        return updated_state
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/theaters/{theater_id}/save")
async def save_theater_to_db(theater_id: str, request: Request) -> dict[str, str]:
    """Save canvas state and assets, reporting success after the repository export."""
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    dep = object_registry.db.get_deployment(theater_id)
    if not dep:
        raise HTTPException(status_code=404, detail="Active theater not found.")
    if dep["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Only the theater owner can save this theater.")

    if not await _export_canvas_theater_async(theater_id):
        raise HTTPException(status_code=500, detail="Failed to save theater to the repository. Please try again.")
    return {"status": "saved", "theater_id": theater_id}

@app.get("/api/theaters/{theater_id}/export-assets")
def export_theater_assets(theater_id: str, request: Request):
    """Package and export all theater assets into a ZIP file."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    dep = object_registry.db.get_deployment(theater_id)
    if not dep:
        raise HTTPException(status_code=404, detail="Active theater not found.")
    if dep["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Only the theater owner can export this theater.")

    theater_dir = object_registry.theater_manager.theater(theater_id).directory()
    if not theater_dir.exists():
        object_registry.theater_repository.reconstruct_theater(theater_id, theater_dir)
    # Ensure current displayed image is saved into the theater directory
    cs = object_registry.canvas_states.get(theater_id)
    cs.save_local_theater_data(theater_dir=theater_dir)

    import io
    import zipfile
    from fastapi.responses import Response

    zip_buffer = io.BytesIO()

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        if theater_dir.exists():
            for file_path in theater_dir.rglob("*"):
                if file_path.is_file() and not _is_private_story_database(file_path.resolve()):
                    arc_name = file_path.relative_to(theater_dir)
                    zip_file.write(file_path, arcname=str(arc_name).replace("\\", "/"))

    zip_buffer.seek(0)
    headers = {
        "Content-Disposition": f'attachment; filename="{theater_id}_assets.zip"'
    }
    return Response(content=zip_buffer.getvalue(), media_type="application/zip", headers=headers)


@app.get("/theaters/{theater_id}/suggestions")
@app.get("/api/theaters/{theater_id}/suggestions")
async def get_theater_suggestions(theater_id: str, request: Request):
    """Generate structured scene suggestions from the current notepad entries."""
    await _require_canvas_access_async(request, theater_id)
    _safe_path_param(theater_id, "theater_id")

    session = object_registry.live_agent_manager.get_session(theater_id)
    notepad = session.notepad if session is not None else object_registry.canvas_states.get(theater_id).notepad
    named_elements = notepad.get_present_elements()

    force_refresh = request.query_params.get("refresh") in ("true", "1")
    res, fingerprint = object_registry.suggestion_service.generate_suggestions(
        named_elements=named_elements,
        theater_id=theater_id,
        force_refresh=force_refresh,
    )
    return {
        "suggestions": [item.model_dump() for item in res.suggestions],
        "elements_fingerprint": fingerprint,
    }


@app.get("/theaters/{theater_id}/sticky-notes")
@app.get("/api/theaters/{theater_id}/sticky-notes")
async def get_theater_sticky_notes(theater_id: str, request: Request) -> dict[str, JsonValue]:
    """Retrieve active sticky notes held by the story planning tool or canvas state."""
    await _require_canvas_access_async(request, theater_id)
    _safe_path_param(theater_id, "theater_id")

    session = object_registry.live_agent_manager.get_session(theater_id)
    notepad = session.notepad if session is not None else object_registry.canvas_states.get(theater_id).notepad
    sticky_notes = notepad.get_present_sticky_notes()
    hidden_stickies = notepad.get_hidden_sticky_notes()

    return {
        "sticky_notes": sticky_notes,
        "hidden_stickies": hidden_stickies,
        "count": len(sticky_notes),
    }



