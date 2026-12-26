"""Filesystem-backed theater lifecycle and asset management."""

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import logging
from pathlib import Path, PurePosixPath, PureWindowsPath
import secrets
import shutil
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple, TypedDict
from urllib.parse import quote, unquote
import zipfile

from pydantic import BaseModel, Field, JsonValue

from absl import flags
from game_engine.game_source import GAME_FILES
from components.playlist_audio import playlist_audio_type
from components.reference_images import reference_image_type
from components.theater_package import is_avatar_asset, safe_asset_path

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parent.parent

MAX_ZIP_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 10 * 1024 * 1024
LORE_TEXT_EXTENSIONS = (".txt", ".md")
MAX_LORE_DOCUMENT_BYTES = 256 * 1024
WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "123456789¹²³"
}

FLAGS = flags.FLAGS
if "testing_use_local" not in flags.FLAGS:
    flags.DEFINE_boolean(
        "testing_use_local",
        False,
        "Use local ephemeral storage for testing.",
    )


def validate_asset_path(filename: str) -> list[str]:
    """Validate an upload path before stripping package or asset prefixes."""
    normalized = filename.replace("\\", "/")
    parts = normalized.split("/")
    if (
        not filename
        or PurePosixPath(normalized).is_absolute()
        or PureWindowsPath(filename).drive
        or any(part in {"", ".", ".."} for part in parts)
        or any(
            any(character in '<>:"|?*' or ord(character) < 32 for character in part)
            or part.endswith((".", " "))
            or part.split(".")[0].upper() in WINDOWS_RESERVED_NAMES
            for part in parts
        )
    ):
        raise ValueError("Asset paths must be relative paths without traversal or invalid components.")
    return parts


def validate_theater_id(theater_id: str) -> str:
    """Validate a theater identifier and reject paths, traversals, and reserved names."""
    if not theater_id or not theater_id.strip():
        raise ValueError("Theater ID cannot be empty.")
    if "%" in theater_id:
        raise ValueError("Theater ID must not contain percent-encoded characters.")
    parts = validate_asset_path(theater_id)
    if len(parts) != 1:
        raise ValueError("Theater ID must be a single path component.")
    unquoted = unquote(theater_id)
    if unquoted != theater_id:
        unquoted_parts = validate_asset_path(unquoted)
        if len(unquoted_parts) != 1:
            raise ValueError("Theater ID must be a single path component.")
    return parts[0]


def asset_destination(root: Path, relative_path: str) -> Path:
    """Resolve an asset destination and reject escapes through existing links."""
    parts = validate_asset_path(relative_path)
    destination = (root / Path(*parts)).resolve()
    if root.resolve() not in destination.parents:
        raise ValueError("Asset path cannot escape its destination directory.")
    return destination


def get_ephemeral_root() -> Path:
    """Return the ephemeral theater workspace root for the active runtime."""
    if "testing_use_local" in FLAGS and FLAGS["testing_use_local"].value:
        return Path(__file__).parent.parent / "ephemeral"
    return Path("/tmp/ephemeral")


def ensure_ephemeral_root() -> Path:
    """Return and create the ephemeral theater workspace root."""
    root = get_ephemeral_root().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


class TheaterScene(TypedDict):
    id: str
    name: str
    description: str
    url: str
    image_url: str
    path: str


class TheaterCharacter(TypedDict):
    id: str
    name: str
    description: str
    personality: str
    motivation: str
    quirk: str
    gender: str
    voice_tags: list[str]
    url: str
    image_url: str
    path: str


class TheaterMetadata(BaseModel):
    """Persisted metadata for one filesystem-backed theater."""

    theater_id: str
    name: str
    status: str = "created"
    join_key: str = Field(default_factory=lambda: f"KEY-{''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(6))}")
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_connected_at: Optional[str] = None
    last_disconnected_at: Optional[str] = None
    last_auto_begin_at: Optional[str] = None
    mounted_references: List[str] = Field(default_factory=list)
    mounted_playlists: Dict[str, List[str]] = Field(default_factory=dict)
    config: Dict = Field(default_factory=dict)
    canvas_state: Dict = Field(default_factory=dict)
    contributors: List[int] = Field(default_factory=list)
    active_orator_id: Optional[int] = None
    baton_request: Optional[Dict] = None


@dataclass(frozen=True)
class Theater:
    """A theater-bound filesystem and lifecycle interface."""

    manager: "TheaterManager"
    theater_id: str = ""

    def directory(self) -> Path:
        return self.manager._get_theater_dir(self.theater_id)

    def references_dir(self) -> Path:
        return self.manager._get_theater_reference_dir(self.theater_id)

    def stamps_dir(self) -> Path:
        return self.directory() / "stamps"

    def stamps(self) -> list[dict[str, str]]:
        """List theater stamps with identities distinct from user stamp IDs."""
        root = self.stamps_dir().resolve()
        if not root.is_dir():
            return []
        stamps: list[dict[str, str]] = []
        for image in sorted(root.rglob("*")):
            if not image.is_file() or root not in image.resolve().parents:
                continue
            if image.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                continue
            filename = image.relative_to(root).as_posix()
            stamps.append({
                "id": f"theater:{self.theater_id}:{filename}",
                "name": image.stem,
                "url": f"/theaters/{quote(self.theater_id, safe='')}/stamps/{quote(filename, safe='/')}",
            })
        return stamps

    def scenes(self) -> list[TheaterScene]:
        """List theater scenes with identities, images, and descriptions."""
        scenes: list[TheaterScene] = []
        seen_keys: set[str] = set()

        authored_root = self.scenes_dir().resolve()
        updated_root = self.updated_scenes_dir().resolve()

        candidate_folders: dict[str, list[Path]] = {}
        for root in (updated_root, authored_root):
            if not root.is_dir():
                continue
            for directory in sorted(root.iterdir()):
                if directory.is_dir() and root in directory.resolve().parents:
                    key = directory.name.lower().replace("_", " ").strip()
                    if key:
                        candidate_folders.setdefault(key, []).append(directory)

        for key, folders in sorted(candidate_folders.items(), key=lambda t: t[0]):
            primary = folders[0]
            name = primary.name.replace("_", " ")
            seen_keys.add(key)

            image_path: Optional[Path] = None
            for folder in folders:
                image_candidates = [
                    f for f in sorted(folder.iterdir())
                    if f.is_file() and f.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
                ]
                if image_candidates:
                    def _sort_scene_key(p: Path) -> tuple[int, float]:
                        stem = p.stem
                        num = int(stem) if stem.isdigit() else 0
                        return (num, p.stat().st_mtime if p.exists() else 0.0)
                    image_candidates.sort(key=_sort_scene_key)
                    image_path = image_candidates[-1]
                    break

            description = ""
            for folder in folders:
                scene_yaml = folder / "scene.yaml"
                if scene_yaml.is_file():
                    try:
                        import yaml
                        content = yaml.safe_load(scene_yaml.read_text(encoding="utf-8"))
                        if type(content) is dict:
                            raw_desc = content.get("description", "")
                            if type(raw_desc) is str:
                                description = raw_desc
                                break
                    except Exception as exc:
                        logger.warning("Failed to parse scene.yaml in %s: %s", folder, exc)

            url = self.get_url_for_path(str(image_path)) if image_path is not None else ""
            scenes.append({
                "id": f"theater:{self.theater_id}:scene:{name}",
                "name": name,
                "description": description,
                "url": url,
                "image_url": url,
                "path": str(image_path) if image_path is not None else "",
            })

        if authored_root.is_dir():
            for image in sorted(authored_root.iterdir()):
                if (
                    image.is_file()
                    and image.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
                    and authored_root in image.resolve().parents
                ):
                    key = image.stem.lower().replace("_", " ").strip()
                    if key and key not in seen_keys:
                        seen_keys.add(key)
                        name = image.stem.replace("_", " ")
                        img_url = self.get_url_for_path(str(image))
                        scenes.append({
                            "id": f"theater:{self.theater_id}:scene:{name}",
                            "name": name,
                            "description": "",
                            "url": img_url,
                            "image_url": img_url,
                            "path": str(image),
                        })

        return scenes

    def characters(self) -> list[TheaterCharacter]:
        """List theater characters with identities, portraits, and traits."""
        characters: list[TheaterCharacter] = []
        seen_keys: set[str] = set()

        authored_root = self.characters_dir().resolve()
        updated_root = self.updated_characters_dir().resolve()

        candidate_folders: dict[str, list[Path]] = {}
        for root in (updated_root, authored_root):
            if not root.is_dir():
                continue
            for directory in sorted(root.iterdir()):
                if directory.is_dir() and root in directory.resolve().parents:
                    key = directory.name.lower().replace("_", " ").strip()
                    if key:
                        candidate_folders.setdefault(key, []).append(directory)

        for key, folders in sorted(candidate_folders.items(), key=lambda t: t[0]):
            primary = folders[0]
            name = primary.name.replace("_", " ")
            seen_keys.add(key)

            image_path: Optional[Path] = None
            for folder in folders:
                image_candidates = [
                    f for f in sorted(folder.iterdir())
                    if f.is_file() and f.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
                ]
                if image_candidates:
                    def _sort_char_key(p: Path) -> tuple[int, float]:
                        stem = p.stem
                        num = int(stem) if stem.isdigit() else 0
                        return (num, p.stat().st_mtime if p.exists() else 0.0)
                    image_candidates.sort(key=_sort_char_key)
                    image_path = image_candidates[-1]
                    break

            description = ""
            personality = ""
            motivation = ""
            quirk = ""
            gender = ""
            voice_tags: list[str] = []

            for folder in folders:
                char_yaml = folder / "character.yaml"
                if char_yaml.is_file():
                    try:
                        import yaml
                        content = yaml.safe_load(char_yaml.read_text(encoding="utf-8"))
                        if type(content) is dict:
                            desc = content.get("description", "")
                            if type(desc) is str:
                                description = desc
                            pers = content.get("personality", "")
                            if type(pers) is str:
                                personality = pers
                            mot = content.get("motivation", "")
                            if type(mot) is str:
                                motivation = mot
                            qk = content.get("quirk", "")
                            if type(qk) is str:
                                quirk = qk
                            gen = content.get("gender", "")
                            if type(gen) is str:
                                gender = gen
                            vt = content.get("voice_tags", [])
                            if type(vt) is list:
                                voice_tags = [str(item) for item in vt]
                            break
                    except Exception as exc:
                        logger.warning("Failed to parse character.yaml in %s: %s", folder, exc)

            url = self.get_url_for_path(str(image_path)) if image_path is not None else ""
            characters.append({
                "id": f"theater:{self.theater_id}:character:{name}",
                "name": name,
                "description": description,
                "personality": personality,
                "motivation": motivation,
                "quirk": quirk,
                "gender": gender,
                "voice_tags": voice_tags,
                "url": url,
                "image_url": url,
                "path": str(image_path) if image_path is not None else "",
            })

        if authored_root.is_dir():
            for image in sorted(authored_root.iterdir()):
                if (
                    image.is_file()
                    and image.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
                    and authored_root in image.resolve().parents
                ):
                    key = image.stem.lower().replace("_", " ").strip()
                    if key and key not in seen_keys:
                        seen_keys.add(key)
                        name = image.stem.replace("_", " ")
                        img_url = self.get_url_for_path(str(image))
                        characters.append({
                            "id": f"theater:{self.theater_id}:character:{name}",
                            "name": name,
                            "description": "",
                            "personality": "",
                            "motivation": "",
                            "quirk": "",
                            "gender": "",
                            "voice_tags": [],
                            "url": img_url,
                            "image_url": img_url,
                            "path": str(image),
                        })

        return characters

    def playlists_dir(self) -> Path:
        return self.manager._get_theater_playlists_dir(self.theater_id)

    def animations_dir(self) -> Path:
        """Saved animations, including assets supplied with the theater."""
        return self.directory() / "animations"

    def lore_dir(self) -> Path:
        """Directory containing text-only story reference documents."""
        return self.manager._get_theater_lore_dir(self.theater_id)

    def output_dir(self) -> Path:
        return self.manager._get_theater_output_dir(self.theater_id)

    def characters_dir(self) -> Path:
        """Author-owned character images shipped with this theater."""
        return self.manager._get_theater_characters_dir(self.theater_id)

    def updated_characters_dir(self) -> Path:
        """Session-owned character images and generated portrait iterations."""
        return self.artifacts_dir() / "updated_references" / "characters"

    def scenes_dir(self) -> Path:
        """Author-owned scene images shipped with this theater."""
        return self.references_dir() / "scenes"

    def updated_scenes_dir(self) -> Path:
        """Session-owned scene images and generated scene iterations."""
        return self.artifacts_dir() / "updated_references" / "scenes"

    def canvas_captures_dir(self) -> Path:
        """Directory of observed canvas snapshots; usable as references, never displayable."""
        return self.output_dir() / "canvas_captures"

    def artifacts_dir(self) -> Path:
        return self.manager._get_theater_artifacts_dir(self.theater_id)

    def image_artifacts_dir(self) -> Path:
        return self.manager._get_theater_image_artifacts_dir(self.theater_id)

    def music_artifacts_dir(self) -> Path:
        return self.manager._get_theater_music_artifacts_dir(self.theater_id)

    def chats_dir(self) -> Path:
        """Directory containing exported chat session logs."""
        return self.manager._get_theater_chats_dir(self.theater_id)

    def config(self) -> Dict[str, Any]:
        """Retrieve and merge configuration for this theater."""
        return self.manager.get_theater_config(self.theater_id)

    def get_config(self) -> Dict[str, Any]:
        """Alias for config()."""
        return self.config()

    def get_url_for_path(self, file_path: str) -> str:
        return self.manager.get_url_for_path(self.theater_id, file_path)


    @property
    def metadata(self) -> Optional[TheaterMetadata]:
        return self.manager.get_theater(self.theater_id)

    def deploy(self) -> TheaterMetadata:
        return self.manager.deploy_theater(self.theater_id)

    def stop(self) -> TheaterMetadata:
        return self.manager.stop_theater(self.theater_id)

    def destroy(self) -> bool:
        return self.manager.destroy_theater(self.theater_id)

    def storage_changed(self) -> None:
        self.manager.notify_storage_changed(self.theater_id)

    def references(self) -> list[dict[str, str | int]]:
        return self.manager.get_theater_references(self.theater_id)

    def playlists(self) -> dict[str, list[dict[str, str | int]]]:
        return self.manager.get_theater_playlists(self.theater_id)

    def lore_documents(self) -> List[str]:
        return self.manager.get_lore_documents(self.theater_id)

    def read_lore_document(self, document: str) -> str:
        return self.manager.read_lore_document(self.theater_id, document)

    def read_output_file_lines(self, file_path: str) -> List[str]:
        return self.manager.read_output_file_lines(self.theater_id, file_path)

    def append_output_file(self, file_path: str, content: str | bytes) -> None:
        self.manager.append_output_file(self.theater_id, file_path, content)

    def planning_schema_path(self) -> Optional[Path]:
        for name in ("planning.yaml", "planning.yml"):
            p = self.directory() / name
            if p.is_file():
                return p
        return None

    def read_planning_schema(self) -> Optional[Dict[str, Any]]:
        path = self.planning_schema_path()
        if path:
            try:
                import yaml
                with open(path, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f)
                    return data if isinstance(data, dict) else None
            except Exception as e:
                logger.warning("Failed to load planning schema from %s: %s", path, e)
        return None


MAX_ZIP_COMPRESSION_RATIO = 100
_ZIP_READ_CHUNK_BYTES = 65536


def _read_zip_entry_bounded(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    filename: str,
    max_file_bytes: int,
    remaining_total_bytes: int,
) -> bytes:
    """Stream-read a ZIP entry while enforcing per-file, total, and ratio limits."""
    if info.file_size > max_file_bytes:
        raise ValueError(f"File '{info.filename}' exceeds maximum allowed size of 10MB.")
    if info.file_size > remaining_total_bytes:
        raise ValueError("ZIP uncompressed size exceeds allowable limit.")
    if info.compress_size > 0 and info.file_size > 1024 * 1024 and (info.file_size / info.compress_size) > MAX_ZIP_COMPRESSION_RATIO:
        raise ValueError(f"File '{filename}' exceeds maximum allowed compression ratio.")

    chunks: List[bytes] = []
    entry_bytes = 0
    with archive.open(info, "r") as entry:
        while True:
            chunk = entry.read(_ZIP_READ_CHUNK_BYTES)
            if not chunk:
                break
            entry_bytes += len(chunk)
            if entry_bytes > max_file_bytes:
                raise ValueError(f"File '{filename}' exceeds maximum allowed size of 10MB.")
            if entry_bytes > remaining_total_bytes:
                raise ValueError("ZIP uncompressed size exceeds allowable limit.")
            if info.compress_size > 0 and entry_bytes > 1024 * 1024 and (entry_bytes / info.compress_size) > MAX_ZIP_COMPRESSION_RATIO:
                raise ValueError(f"File '{filename}' exceeds maximum allowed compression ratio.")
            chunks.append(chunk)
    return b"".join(chunks)


def extract_asset_package(
    zip_bytes: bytes, max_bytes: int = MAX_ZIP_BYTES,
) -> Tuple[List[Tuple[str, bytes]], Dict[str, List[Tuple[str, bytes]]], List[Tuple[str, bytes]], Optional[str]]:
    """Read supported assets, text-only lore, and an optional ``theater.yaml`` from a ZIP archive."""
    if len(zip_bytes) > max_bytes:
        raise ValueError(f"ZIP archive exceeds max allowed size of {max_bytes // (1024 * 1024)}MB.")

    reference_files: List[Tuple[str, bytes]] = []
    playlists_data: Dict[str, List[Tuple[str, bytes]]] = {}
    lore_files: List[Tuple[str, bytes]] = []
    theater_config_yaml: Optional[str] = None
    max_total_uncompressed = max_bytes * 2
    total_uncompressed = 0
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as archive:
            for info in archive.infolist():
                # Validate directory entries too, before any path classification.
                parts = validate_asset_path(info.filename.rstrip("/") if info.is_dir() else info.filename)
                if info.is_dir():
                    continue
                parts = [part for part in parts if part != "__MACOSX"]
                if not parts or parts[-1].startswith("."):
                    continue
                filename = parts[-1]
                remaining_budget = max_total_uncompressed - total_uncompressed
                content = _read_zip_entry_bounded(
                    archive,
                    info,
                    filename,
                    MAX_FILE_BYTES,
                    remaining_budget,
                )
                total_uncompressed += len(content)
                if "/".join(parts[-2:]) in GAME_FILES:
                    reference_files.append((f"game/{parts[-1]}", content))
                elif "game" in parts and parts.index("game") < len(parts) - 1 and (filename.lower().endswith(".svg") or parts[parts.index("game") + 1:] == ["panel.html"]):
                    reference_files.append(("/".join(parts[parts.index("game"):]), content))
                elif filename.lower() in ("planning.yaml", "planning.yml"):
                    reference_files.append(("planning.yaml", content))
                elif "avatars" in parts:
                    avatar_parts = parts[parts.index("avatars"):]
                    if is_avatar_asset(avatar_parts):
                        relative = "/".join(avatar_parts)
                        safe_asset_path(Path("."), relative)
                        reference_files.append((relative, content))
                elif "animations" in parts:
                    relative = "/".join(parts[parts.index("animations"):])
                    safe_asset_path(Path("."), relative)
                    reference_files.append((relative, content))
                elif "references" in parts or (filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")) and "playlists" not in parts):
                    reference_files.append((info.filename, content))
                elif "playlists" in parts or filename.lower().endswith((".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac")):
                    if "playlists" in parts:
                        index = parts.index("playlists")
                        playlist = parts[index + 1] if index + 1 < len(parts) - 1 else "default"
                    else:
                        playlist = "default"
                    playlists_data.setdefault(playlist, []).append((filename, content))
                elif "lore" in parts and filename.lower().endswith(LORE_TEXT_EXTENSIONS):
                    if len(content) > MAX_LORE_DOCUMENT_BYTES:
                        raise ValueError(
                            f"Lore document '{filename}' exceeds the {MAX_LORE_DOCUMENT_BYTES // 1024}KB limit."
                        )
                    try:
                        content.decode("utf-8")
                    except UnicodeDecodeError:
                        raise ValueError(f"Lore document '{filename}' must be UTF-8 encoded text.")
                    lore_files.append((info.filename, content))
                elif filename.lower() == "theater.yaml":
                    try:
                        theater_config_yaml = content.decode("utf-8")
                    except UnicodeDecodeError:
                        raise ValueError("theater.yaml must be UTF-8 encoded.")
    except ValueError:
        raise
    except Exception as error:
        logger.error("Error parsing asset ZIP package: %s", error)
    return reference_files, playlists_data, lore_files, theater_config_yaml


def enabled_avatar_package(config: Mapping[str, JsonValue]) -> str:
    """Return the configured avatar package ID when avatar support is enabled."""
    raw_avatar = config.get("avatar")
    if type(raw_avatar) is not dict or raw_avatar.get("enabled") is not True:
        return ""
    package = raw_avatar.get("package")
    return package.strip() if type(package) is str else ""


def example_theater_avatar_paths(
    example_theater_dir: Path | None = None,
    *,
    package: str | None = None,
) -> list[tuple[str, Path]]:
    """Return validated (relative_posix_path, source_path) pairs for example_theater/avatars."""
    root = example_theater_dir if example_theater_dir is not None else PROJECT_ROOT / "example_theater"
    avatars_dir = root / "avatars"
    if not avatars_dir.is_dir():
        return []
    resolved_avatars_dir = avatars_dir.resolve()
    assets: list[tuple[str, Path]] = []
    for source_path in sorted(avatars_dir.rglob("*")):
        if not source_path.is_file():
            continue
        resolved_source = source_path.resolve()
        if resolved_avatars_dir not in resolved_source.parents:
            continue
        relative_parts = ("avatars", *source_path.relative_to(avatars_dir).parts)
        if not is_avatar_asset(relative_parts):
            continue
        if package is not None and relative_parts[1] != package:
            continue
        relative_path = "/".join(relative_parts)
        validate_asset_path(relative_path)
        assets.append((relative_path, source_path))
    return assets


class TheaterManager:
    """Own theater workspace creation, lifecycle metadata, and asset lookup."""

    def __init__(self, base_theaters_dir: Optional[str | Path] = None,
                 storage_changed: Callable[[str], None] | None = None) -> None:
        self.base_dir = Path(base_theaters_dir).resolve() if base_theaters_dir else ensure_ephemeral_root()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.storage_changed = storage_changed

    def notify_storage_changed(self, theater_id: str) -> None:
        if self.storage_changed is not None:
            self.storage_changed(theater_id)

    def _get_theater_dir(self, theater_id: str) -> Path:
        validate_theater_id(theater_id)
        resolved_base = self.base_dir.resolve()
        theater_dir = (self.base_dir / theater_id).resolve()
        if (
            theater_dir == resolved_base
            or theater_dir == resolved_base.parent
            or resolved_base not in theater_dir.parents
            or theater_dir.parent != resolved_base
        ):
            raise ValueError(f"Theater path cannot escape base directory: {theater_id}")
        return theater_dir

    def theater(self, theater_id: str) -> Theater:
        """Return a theater-bound interface without creating its workspace."""
        validate_theater_id(theater_id)
        return Theater(manager=self, theater_id=theater_id)

    def _get_theater_reference_dir(self, theater_id: str) -> Path:
        return self._get_theater_dir(theater_id) / "references"

    def _get_theater_playlists_dir(self, theater_id: str) -> Path:
        return self._get_theater_dir(theater_id) / "playlists"

    def _get_theater_lore_dir(self, theater_id: str) -> Path:
        return self._get_theater_dir(theater_id) / "lore"

    def _get_theater_output_dir(self, theater_id: str) -> Path:
        return self._get_theater_dir(theater_id) / "output"

    def _get_theater_characters_dir(self, theater_id: str) -> Path:
        return self._get_theater_dir(theater_id) / "references" / "characters"

    def _get_theater_artifacts_dir(self, theater_id: str) -> Path:
        return self._get_theater_output_dir(theater_id) / "artifacts"

    def _get_theater_image_artifacts_dir(self, theater_id: str) -> Path:
        return self._get_theater_artifacts_dir(theater_id) / "images"

    def _get_theater_music_artifacts_dir(self, theater_id: str) -> Path:
        return self._get_theater_output_dir(theater_id) / "music"

    def _get_theater_chats_dir(self, theater_id: str) -> Path:
        return self._get_theater_output_dir(theater_id) / "chats"

    def get_theater_config(self, theater_id: str) -> Dict[str, Any]:
        """Retrieve and merge configuration for a specific theater."""
        from utils.config_loader import get_theater_config

        return get_theater_config(theater_id, theater_manager=self)

    def get_url_for_path(self, theater_id: str, file_path: str) -> str:
        if not file_path:
            return ""
        path_obj = Path(file_path)
        if not path_obj.is_absolute() and path_obj.parts and path_obj.parts[0] in {"references", "animations"}:
            sel_path_obj = (self._get_theater_dir(theater_id) / path_obj).resolve()
        elif not path_obj.is_absolute():
            sel_path_obj = (self._get_theater_output_dir(theater_id) / path_obj).resolve()
        else:
            sel_path_obj = path_obj.resolve()

        animations_dir = self.theater(theater_id).animations_dir().resolve()
        if animations_dir in sel_path_obj.parents:
            relative_animation = sel_path_obj.relative_to(animations_dir).as_posix()
            return f"/theaters/{theater_id}/animations/{quote(relative_animation, safe='/')}"

        if "references" in sel_path_obj.parts or "reference_library" in sel_path_obj.parts:
            if "references" in sel_path_obj.parts:
                try:
                    relative_reference = sel_path_obj.relative_to(self._get_theater_reference_dir(theater_id).resolve()).as_posix()
                except ValueError:
                    reference_index = len(sel_path_obj.parts) - 1 - sel_path_obj.parts[::-1].index("references")
                    relative_reference = Path(*sel_path_obj.parts[reference_index + 1:]).as_posix()
                return f"/theaters/{theater_id}/references/{quote(relative_reference, safe='/')}"
            return f"/theaters/{theater_id}/references/{quote(sel_path_obj.name)}"

        output_dir = self._get_theater_output_dir(theater_id).resolve()
        try:
            relative_path = sel_path_obj.relative_to(output_dir).as_posix()
        except ValueError:
            parts = sel_path_obj.parts
            if "output" in parts:
                output_idx = len(parts) - 1 - parts[::-1].index("output")
                relative_path = Path(*parts[output_idx + 1:]).as_posix()
            else:
                relative_path = sel_path_obj.name
        return f"/theaters/{theater_id}/output/{relative_path}"


    def _metadata_path(self, theater_id: str) -> Path:
        return self._get_theater_dir(theater_id) / "theater.json"

    def _save_metadata(self, metadata: TheaterMetadata) -> None:
        theater_dir = self._get_theater_dir(metadata.theater_id)
        theater_dir.mkdir(parents=True, exist_ok=True)
        self._metadata_path(metadata.theater_id).write_text(metadata.model_dump_json(indent=2), encoding="utf-8")
        self.notify_storage_changed(metadata.theater_id)

    def update_theater_name(self, theater_id: str, new_name: str) -> Optional[TheaterMetadata]:
        metadata = self.get_theater(theater_id)
        if not metadata:
            return None
        metadata.name = new_name
        self._save_metadata(metadata)
        return metadata

    def record_theater_connected(
        self, theater_id: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Persist a connection timestamp and return prior connection lifecycle times."""
        metadata = self.get_theater(theater_id)
        if metadata is None:
            return None, None
        previous = (metadata.last_connected_at, metadata.last_disconnected_at)
        metadata.last_connected_at = datetime.now(timezone.utc).isoformat()
        self._save_metadata(metadata)
        return previous

    def record_theater_disconnected(self, theater_id: str) -> None:
        """Persist the time at which the last active theater connection ended."""
        metadata = self.get_theater(theater_id)
        if metadata is None:
            return
        metadata.last_disconnected_at = datetime.now(timezone.utc).isoformat()
        self._save_metadata(metadata)

    def record_auto_begin(self, theater_id: str) -> Optional[str]:
        """Persist and return the time at which Adventure Mode auto-began."""
        metadata = self.get_theater(theater_id)
        if metadata is None:
            return None
        metadata.last_auto_begin_at = datetime.now(timezone.utc).isoformat()
        self._save_metadata(metadata)
        return metadata.last_auto_begin_at

    def create_theater(self, name: str, theater_id: str, reference_files: Optional[List[tuple[str, bytes]]] = None, playlists_data: Optional[Dict[str, List[tuple[str, bytes]]]] = None, lore_files: Optional[List[tuple[str, bytes]]] = None, theater_config: Optional[Dict] = None, metadata_json: Optional[Any] = None) -> TheaterMetadata:
        # Import lazily so config loading can reuse the theater-root helper.
        from utils.config_loader import get_theater_default_config, save_theater_config

        # Validate the whole batch before creating a workspace or writing assets.
        validate_theater_id(theater_id)
        theater_dir = self._get_theater_dir(theater_id)
        if theater_dir.exists():
            raise ValueError(f"Theater with ID '{theater_id}' already exists.")
        reference_dir = theater_dir / "references"
        playlists_dir = theater_dir / "playlists"
        lore_dir = theater_dir / "lore"
        characters_dir = theater_dir / "references" / "characters"
        game_declaration: str | None = None
        needs_panel = False
        has_panel = False
        panel_content: bytes | None = None
        svg_contents: dict[str, bytes] = {}
        for filename, content in reference_files or []:
            if len(content) > MAX_FILE_BYTES:
                raise ValueError(f"File '{filename}' exceeds maximum allowed size of 10MB.")
            parts = validate_asset_path(filename)
            if parts[0] == "avatars":
                safe_asset_path(theater_dir, "/".join(parts))
                continue
            if "animations" in parts:
                safe_asset_path(theater_dir, "/".join(parts[parts.index("animations"):]))
                continue
            if "/".join(parts[-2:]) in GAME_FILES:
                from game_engine.game_runtime import validate_game_package, MAX_GAME_BYTES

                if game_declaration is not None:
                    raise ValueError("Keep only one game declaration: game.yaml, game.yml, or game.json.")
                game_declaration = parts[-1]
                if len(content) > MAX_GAME_BYTES:
                    raise ValueError("Game definition exceeds size limit.")
                needs_panel = validate_game_package(content, filename=parts[-1]).definition.panel is not None
                continue
            if "game" in parts and parts[parts.index("game") + 1:] == ["panel.html"]:
                from game_engine.panel_html import validate_panel_html

                validate_panel_html(content)
                panel_content = content
                has_panel = True
                continue
            if "game" in parts and parts.index("game") < len(parts) - 1 and parts[-1].lower().endswith(".svg"):
                from game_engine.game_runtime import validate_game_svg

                asset_destination(theater_dir / "game", "/".join(parts[parts.index("game") + 1:]))
                validate_game_svg(content)
                svg_contents["/".join(parts[parts.index("game") + 1:])] = content
                continue
            if "stamps" in parts or parts[-1].lower() in {"metadata.json", "planning.yaml", "planning.yml"}:
                if "stamps" in parts:
                    asset_destination(theater_dir / "stamps", "/".join(parts[parts.index("stamps") + 1:]))
                    if Path(parts[-1]).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                        raise ValueError("Unsupported stamp image format")
                continue
            relative_name = "/".join(parts[parts.index("references") + 1:]) if "references" in parts else parts[-1]
            if "characters" in parts:
                character_parts = parts[parts.index("characters") + 1:]
                if len(character_parts) < 2:
                    raise ValueError("Character portraits must be inside references/characters/<Character Name>/.")
                relative_name = "/".join(character_parts)
                asset_destination(characters_dir, relative_name)
                if character_parts[-1] != "character.yaml":
                    reference_image_type(filename, content)
                continue
            asset_destination(reference_dir, relative_name)
            scene_parts = relative_name.split("/")
            if not (len(scene_parts) == 3 and scene_parts[0] == "scenes" and scene_parts[-1] == "scene.yaml"):
                reference_image_type(filename, content)
        if needs_panel and not has_panel:
            raise ValueError("A panel declaration requires game/panel.html.")
        if panel_content is not None:
            from game_engine.game_runtime import normalize_game_svg_path, validate_game_svg
            from game_engine.panel_html import validate_panel_bundle

            validate_panel_bundle(panel_content, {
                normalize_game_svg_path(name): validate_game_svg(content)
                for name, content in svg_contents.items()
            })
        for playlist_name, files in (playlists_data or {}).items():
            if len(validate_asset_path(playlist_name)) != 1:
                raise ValueError("Playlist names must be a single path component.")
            playlist_dir = asset_destination(playlists_dir, playlist_name)
            for filename, content in files:
                if len(content) > MAX_FILE_BYTES:
                    raise ValueError(f"File '{filename}' exceeds maximum allowed size of 10MB.")
                parts = validate_asset_path(filename)
                asset_destination(playlist_dir, parts[-1])
                playlist_audio_type(parts[-1], content)
        for filename, content in lore_files or []:
            parts = validate_asset_path(filename)
            relative_name = "/".join(parts[parts.index("lore") + 1:]) if "lore" in parts else parts[-1]
            asset_destination(lore_dir, relative_name)
            if not parts[-1].lower().endswith(LORE_TEXT_EXTENSIONS):
                raise ValueError("Lore documents must be .txt or .md files.")
            if len(content) > MAX_LORE_DOCUMENT_BYTES:
                raise ValueError(f"Lore documents must be at most {MAX_LORE_DOCUMENT_BYTES // 1024}KB.")
            try:
                content.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError("Lore documents must be UTF-8 encoded text.") from error
        reference_dir.mkdir(parents=True)
        playlists_dir.mkdir()
        lore_dir.mkdir()
        characters_dir.mkdir()
        (theater_dir / "stamps").mkdir()
        (theater_dir / "animations").mkdir()
        self._get_theater_output_dir(theater_id).mkdir()

        if metadata_json is not None:
            meta_file = asset_destination(theater_dir, "metadata.json")
            if isinstance(metadata_json, dict):
                meta_file.write_text(json.dumps(metadata_json, indent=2), encoding="utf-8")
            elif isinstance(metadata_json, str):
                meta_file.write_text(metadata_json, encoding="utf-8")
            elif isinstance(metadata_json, (bytes, bytearray)):
                meta_file.write_bytes(metadata_json)

        mounted_references = []
        for relative_filename, content in reference_files or []:
            parts = validate_asset_path(relative_filename)
            if parts[0] == "avatars":
                target = safe_asset_path(theater_dir, "/".join(parts))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                continue
            if "animations" in parts:
                target = safe_asset_path(theater_dir, "/".join(parts[parts.index("animations"):]))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                continue
            if "stamps" in parts:
                stamp_path = asset_destination(theater_dir / "stamps", "/".join(parts[parts.index("stamps") + 1:]))
                stamp_path.parent.mkdir(parents=True, exist_ok=True)
                stamp_path.write_bytes(content)
                continue
            if relative_filename == "metadata.json" or (parts and parts[-1].lower() == "metadata.json"):
                asset_destination(theater_dir, "metadata.json").write_bytes(content)
                continue
            if "/".join(parts[-2:]) in GAME_FILES:
                from game_engine.game_runtime import validate_game_package, MAX_GAME_BYTES

                if len(content) > MAX_GAME_BYTES:
                    raise ValueError("Game definition exceeds size limit.")
                validate_game_package(content, filename=parts[-1])
                game_path = asset_destination(theater_dir, f"game/{parts[-1]}")
                game_path.parent.mkdir(parents=True, exist_ok=True)
                game_path.write_bytes(content)
                continue
            if "game" in parts and parts[parts.index("game") + 1:] == ["panel.html"]:
                panel_path = asset_destination(theater_dir, "game/panel.html")
                panel_path.parent.mkdir(parents=True, exist_ok=True)
                panel_path.write_bytes(content)
                continue
            if "game" in parts and parts.index("game") < len(parts) - 1 and parts[-1].lower().endswith(".svg"):
                svg_path = asset_destination(theater_dir / "game", "/".join(parts[parts.index("game") + 1:]))
                svg_path.parent.mkdir(parents=True, exist_ok=True)
                svg_path.write_bytes(content)
                continue
            if relative_filename in ("planning.yaml", "planning.yml") or (parts and parts[-1].lower() in ("planning.yaml", "planning.yml")):
                asset_destination(theater_dir, "planning.yaml").write_bytes(content)
                continue
            if "characters" in parts:
                relative_name = "/".join(parts[parts.index("characters") + 1:])
                target = asset_destination(characters_dir, relative_name)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                continue
            relative_path = Path(*parts[parts.index("references") + 1:]) if "references" in parts else Path(parts[-1])
            target = asset_destination(reference_dir, relative_path.as_posix())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            mounted_references.append(relative_path.as_posix())
        default_references = PROJECT_ROOT / "example_theater" / "references"
        if not default_references.exists():
            default_references = PROJECT_ROOT / "reference_library"
        if default_references.exists():
            for reference in default_references.iterdir():
                if reference.is_file() and reference.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                    target = asset_destination(reference_dir, reference.name)
                    if not target.exists():
                        shutil.copy2(reference, target)
                        mounted_references.append(reference.name)

        mounted_playlists: Dict[str, List[str]] = {}
        for playlist_name, files in (playlists_data or {}).items():
            playlist_dir = asset_destination(playlists_dir, playlist_name)
            playlist_dir.mkdir(parents=True, exist_ok=True)
            mounted_playlists[playlist_name] = []
            for filename, content in files:
                clean_name = validate_asset_path(filename)[-1]
                asset_destination(playlist_dir, clean_name).write_bytes(content)
                mounted_playlists[playlist_name].append(clean_name)

        for relative_filename, content in lore_files or []:
            parts = validate_asset_path(relative_filename)
            relative_path = Path(*parts[parts.index("lore") + 1:]) if "lore" in parts else Path(parts[-1])
            if not relative_path.parts:
                continue
            target = asset_destination(lore_dir, relative_path.as_posix())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        if theater_config is not None:
            config = deepcopy(theater_config)
        else:
            config = get_theater_default_config()
        avatar_package = enabled_avatar_package(config)
        if avatar_package:
            for relative_path, avatar_source in example_theater_avatar_paths(package=avatar_package):
                target = safe_asset_path(theater_dir, relative_path)
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(avatar_source, target)
        save_theater_config(theater_id, config, theater_manager=self)
        metadata = TheaterMetadata(theater_id=theater_id, name=name, mounted_references=mounted_references, mounted_playlists=mounted_playlists, config=config)
        self._save_metadata(metadata)
        return metadata

    def get_theater(self, theater_id: str) -> Optional[TheaterMetadata]:
        metadata_path = self._metadata_path(theater_id)
        if not metadata_path.exists():
            return None
        metadata_data = json.loads(metadata_path.read_text(encoding="utf-8"))

        # Early canvas persistence wrote a canvas-only theater.json for some
        # restored deployments.  Normalize those legacy records before
        # validating so an agent restart cannot be blocked by missing identity
        # fields.  Use the directory ID as the safe fallback display name when
        # the original name was not persisted.
        needs_normalization = not metadata_data.get("theater_id") or not metadata_data.get("name")
        if not metadata_data.get("theater_id"):
            metadata_data["theater_id"] = theater_id
        if not metadata_data.get("name"):
            metadata_data["name"] = theater_id

        metadata = TheaterMetadata.model_validate(metadata_data)
        if needs_normalization:
            self._save_metadata(metadata)
        return metadata

    def get_lore_documents(self, theater_id: str) -> List[str]:
        """List text documents available to the story planner for a theater."""
        lore_dir = self._get_theater_lore_dir(theater_id)
        if not lore_dir.is_dir():
            return []
        return sorted(
            path.relative_to(lore_dir).as_posix()
            for path in lore_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in LORE_TEXT_EXTENSIONS
        )

    def read_lore_document(self, theater_id: str, document: str) -> str:
        """Read one UTF-8 lore document without leaving its theater workspace."""
        lore_dir = self._get_theater_lore_dir(theater_id).resolve()
        requested = Path(str(document or "").replace("\\", "/"))
        if not document or requested.is_absolute() or requested.suffix.lower() not in LORE_TEXT_EXTENSIONS:
            raise ValueError("Lore documents must be relative .txt or .md paths.")
        target = (lore_dir / requested).resolve()
        if lore_dir not in target.parents or not target.is_file():
            raise ValueError("Lore document was not found.")
        if target.stat().st_size > MAX_LORE_DOCUMENT_BYTES:
            raise ValueError(f"Lore documents must be at most {MAX_LORE_DOCUMENT_BYTES // 1024}KB.")
        try:
            return target.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("Lore documents must be UTF-8 encoded text.") from error

    def read_output_file_lines(self, theater_id: str, file_path: str) -> List[str]:
        """Read lines from a file in the theater output directory."""
        output_dir = self._get_theater_output_dir(theater_id).resolve()
        requested = Path(str(file_path or "").replace("\\", "/"))
        if not file_path or requested.is_absolute():
            raise ValueError("Output file path must be a relative path.")
        target = (output_dir / requested).resolve()
        if output_dir not in target.parents:
            raise ValueError("Output file path cannot escape the output directory.")
        if not target.is_file():
            return []
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                return f.readlines()
        except OSError as error:
            logger.warning("Failed to read output file %s: %s", target, error)
            return []

    def append_output_file(self, theater_id: str, file_path: str, content: str | bytes) -> None:
        """Append text or bytes to a file in the theater output directory."""
        output_dir = self._get_theater_output_dir(theater_id).resolve()
        requested = Path(str(file_path or "").replace("\\", "/"))
        if not file_path or requested.is_absolute():
            raise ValueError("Output file path must be a relative path.")
        target = (output_dir / requested).resolve()
        if output_dir not in target.parents:
            raise ValueError("Output file path cannot escape the output directory.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, (bytes, bytearray)):
            with open(target, "ab") as f:
                f.write(content)
        else:
            with open(target, "a", encoding="utf-8") as f:
                f.write(str(content))
        self.notify_storage_changed(theater_id)

    def list_theaters(self) -> List[TheaterMetadata]:
        theaters = []
        for entry in self.base_dir.iterdir() if self.base_dir.exists() else []:
            if entry.is_dir() and (entry / "theater.json").exists():
                try:
                    validate_theater_id(entry.name)
                except ValueError:
                    continue
                try:
                    theaters.append(TheaterMetadata.model_validate_json((entry / "theater.json").read_text(encoding="utf-8")))
                except (OSError, ValueError) as error:
                    logger.warning("Skipping invalid theater metadata in %s: %s", entry, error)
        return sorted(theaters, key=lambda theater: theater.created_at, reverse=True)

    def deploy_theater(self, theater_id: str) -> TheaterMetadata:
        return self._set_status(theater_id, "deployed")

    def stop_theater(self, theater_id: str) -> TheaterMetadata:
        return self._set_status(theater_id, "stopped")

    def _set_status(self, theater_id: str, status: str) -> TheaterMetadata:
        metadata = self.get_theater(theater_id)
        if metadata is None:
            raise FileNotFoundError(f"Theater '{theater_id}' not found.")
        metadata.status = status
        self._save_metadata(metadata)
        return metadata

    def destroy_theater(self, theater_id: str) -> bool:
        theater_dir = self._get_theater_dir(theater_id)
        resolved_base = self.base_dir.resolve()
        resolved_dir = theater_dir.resolve()
        if (
            resolved_dir == resolved_base
            or resolved_dir == resolved_base.parent
            or resolved_base not in resolved_dir.parents
            or resolved_dir.parent != resolved_base
        ):
            raise ValueError(f"Unsafe theater directory for destruction: {resolved_dir}")
        if not theater_dir.exists():
            return False
        shutil.rmtree(theater_dir)
        self.notify_storage_changed(theater_id)
        return True

    def get_theater_references(self, theater_id: str) -> list[dict[str, str | int]]:
        reference_dir = self._get_theater_reference_dir(theater_id)
        if not reference_dir.exists():
            return []
        references: list[dict[str, str | int]] = []
        for file in sorted(reference_dir.rglob("*")):
            if not file.is_file() or reference_dir.resolve() not in file.resolve().parents or file.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                continue
            filename = file.relative_to(reference_dir).as_posix()
            parts = file.relative_to(reference_dir).parts
            ref_name = parts[1] if len(parts) >= 3 and parts[0] in ("characters", "scenes") else file.stem
            references.append({"name": ref_name, "filename": filename, "url": f"/theaters/{theater_id}/references/{quote(filename, safe='/')}", "size_bytes": file.stat().st_size})
        return references

    def get_theater_playlists(self, theater_id: str) -> dict[str, list[dict[str, str | int]]]:
        playlists_dir = self._get_theater_playlists_dir(theater_id)
        if not playlists_dir.exists():
            return {}
        playlists: dict[str, list[dict[str, str | int]]] = {}
        for directory in sorted(playlists_dir.iterdir()):
            if not directory.is_dir() or playlists_dir.resolve() not in directory.resolve().parents:
                continue
            tracks: list[dict[str, str | int]] = []
            for track in sorted(directory.rglob("*")):
                if not track.is_file() or directory.resolve() not in track.resolve().parents or track.suffix.lower() not in {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac"}:
                    continue
                filename = track.relative_to(directory).as_posix()
                tracks.append({"filename": filename, "url": f"/theaters/{theater_id}/playlists/{quote(directory.name)}/{quote(filename, safe='/')}", "size_bytes": track.stat().st_size})
            playlists[directory.name] = tracks
        return playlists

    def get_theater_scenes(self, theater_id: str) -> list[TheaterScene]:
        return self.theater(theater_id).scenes()

    def get_theater_characters(self, theater_id: str) -> list[TheaterCharacter]:
        return self.theater(theater_id).characters()
