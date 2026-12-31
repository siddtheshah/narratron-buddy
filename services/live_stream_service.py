from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Optional, TYPE_CHECKING

from fastapi import WebSocket, WebSocketDisconnect
from google.genai import types

from components.canvas_state import CanvasStateManager
from components.reference_manager import ReferenceManager
from services.audio_codecs import LiveAudioDecoder
from services.theater_checkout import checkout_locks

if TYPE_CHECKING:
    from components.canvas.audio_state import AudioState
    from components.canvas.visual_state import VisualState
    from services.live_agent_manager import LiveAgentSessionManager

logger = logging.getLogger(__name__)


def format_reminder_media_state(
    visual: VisualState,
    audio: AudioState,
) -> str:
    """Format current image and music state for live agent tool reminders.

    Never exposes local filesystem paths or filenames.
    """
    if visual.shown_image_path is not None:
        image_desc = visual.shown_image_prompt or "shown (no description)"
    else:
        image_desc = "none"

    music_id = audio.current_music_id or audio.current_playlist
    if music_id:
        music_desc = f"{music_id} (paused)" if audio.music_paused else music_id
    else:
        music_desc = "none"

    return f"Current image: {image_desc} | Current music: {music_desc}"


def format_canvas_state(
    canvas_state_manager: CanvasStateManager,
    reference_manager: Optional[ReferenceManager] = None,
) -> str:
    """Format canvas and current-scene state injected into the live agent context."""
    notepad = canvas_state_manager.notepad

    visual = canvas_state_manager.visual
    audio = canvas_state_manager.audio

    image_path = visual.shown_image_path
    image_status = "shown" if image_path is not None else "none"
    image_prompt = visual.shown_image_prompt or "none"
    playlist = audio.current_playlist or "none"
    parts = [f"[Canvas Image]: {image_status}, {image_prompt}", f"[Canvas music]: {playlist}"]
    if visual.pinned:
        parts.append(
            "[Canvas Pin]: The orator has pinned the current canvas. Do not request image or "
            "animation changes until it is unpinned; those tools will decline while pinned. "
            "An explicit Orator Action for a new image grants one create_image call while preserving the pin."
        )

    if not canvas_state_manager.story.adventure_mode:
        elements = notepad.get_present_elements() if notepad is not None else []
        if elements:
            rendered_elements = "; ".join(
                f"{element['name']}: {element['content']}" for element in elements
            )
            parts.append(f"[Sticky Notes]: {rendered_elements}")

    if reference_manager is not None:
        tags = reference_manager.recent_reference_tags(limit=10)
        if tags:
            parts.append(
                f"[Available References]: {', '.join(tags)}. "
                "Use these exact reference tags in image and animation prompts. "
                "Showing up to 10 most recently updated references; use list_references "
                "or search_references to find others."
            )

    return "\n".join(parts)



def get_bound_tool_instance(agent: object, tool_name: str) -> object:
    """Return the object owning the named function tool registered on an agent."""
    if not hasattr(agent, "tools") or not agent.tools:
        return None
    for tool in agent.tools:
        if getattr(tool, "name", None) == tool_name and hasattr(tool, "func"):
            instance = getattr(tool.func, "__self__", None)
            if instance is not None:
                return instance
    return None


async def handle_live_websocket_connection(
    websocket: WebSocket,
    theater_id: str,
    live_agent_manager: LiveAgentSessionManager,
    user_id: Optional[int] = None,
    send_setup_complete_immediately: bool = True,
) -> None:
    """Handles WebSocket attachment and upstream audio/text/image frames forwarding to LiveAgentSession."""
    await websocket.accept()

    async with checkout_locks.setdefault(theater_id, asyncio.Lock()):
        agent_session = live_agent_manager.get_or_create_session(theater_id=theater_id)

    await agent_session.add_websocket(websocket, user_id=user_id)
    # The endpoint admitted this socket only for the active baton holder. Baton
    # transitions update this value without tearing down the live connection.
    agent_session.set_active_controller(user_id)

    if send_setup_complete_immediately:
        try:
            await websocket.send_text(json.dumps({"setupComplete": True}))
        except Exception:
            pass

    audio_chunk_count = 0
    total_audio_bytes = 0
    last_audio_log_time = time.monotonic()

    audio_decoder = LiveAudioDecoder(sample_rate=16000, channels=1)
    TARGET_AUDIO_CHUNK_BYTES = 960  # 30ms at 16kHz 16-bit mono PCM (16000 * 2 * 0.03)
    TARGET_AUDIO_FLUSH_INTERVAL = 0.030
    audio_buffer = bytearray()
    last_audio_flush_time = time.monotonic()

    def _send_audio_blob(chunk_bytes: bytes):
        nonlocal audio_chunk_count, total_audio_bytes, last_audio_log_time
        # A baton may change hands after a browser frame has entered this
        # per-socket buffer. Check again immediately before the shared live
        # queue receives it so stale partial audio cannot cross the handoff.
        if not chunk_bytes or not agent_session.can_accept_controller_input(user_id):
            return
        audio_chunk_count += 1
        total_audio_bytes += len(chunk_bytes)
        now = time.monotonic()
        if now - last_audio_log_time >= 5.0 or audio_chunk_count == 1:
            logger.info(
                f"[LiveStreamService] Audio chunk #{audio_chunk_count} ({len(chunk_bytes)} bytes, total {total_audio_bytes} bytes) sent to model for theater_id={theater_id}"
            )
            last_audio_log_time = now

        audio_blob = types.Blob(
            mime_type="audio/pcm;rate=16000", data=chunk_bytes
        )
        agent_session.record_audio_input(len(chunk_bytes))
        agent_session.send_realtime(audio_blob)

    def flush_audio_buffer(force_all: bool = False):
        nonlocal last_audio_flush_time
        while len(audio_buffer) >= TARGET_AUDIO_CHUNK_BYTES:
            chunk = bytes(audio_buffer[:TARGET_AUDIO_CHUNK_BYTES])
            del audio_buffer[:TARGET_AUDIO_CHUNK_BYTES]
            _send_audio_blob(chunk)
            last_audio_flush_time = time.monotonic()

        if force_all and audio_buffer:
            chunk = bytes(audio_buffer)
            audio_buffer.clear()
            _send_audio_blob(chunk)
            last_audio_flush_time = time.monotonic()

    try:
        while True:
            message = await websocket.receive()

            if "bytes" in message:
                audio_data = message.get("bytes")
                if not agent_session.can_accept_controller_input(user_id):
                    continue
                if not audio_data:
                    continue
                decoded_pcm = audio_decoder.decode(audio_data)
                if not decoded_pcm:
                    continue
                audio_buffer.extend(decoded_pcm)
                now = time.monotonic()
                if now - last_audio_flush_time >= TARGET_AUDIO_FLUSH_INTERVAL and len(audio_buffer) > 0:
                    flush_audio_buffer(force_all=True)
                else:
                    flush_audio_buffer(force_all=False)

            elif "text" in message:
                text_data = message.get("text")
                if not text_data:
                    continue
                try:
                    json_message = json.loads(text_data)
                except Exception:
                    logger.warning(f"Invalid JSON text received on websocket: {text_data}")
                    continue

                msg_type = json_message.get("type")
                if msg_type != "ping" and not agent_session.can_accept_controller_input(user_id):
                    continue
                if msg_type == "text":
                    user_text = json_message.get("text", "")
                    if user_text and user_text.strip():
                        content = types.Content(parts=[types.Part(text=user_text)])
                        if agent_session.send_user_content(content):
                            try:
                                await websocket.send_text(
                                    json.dumps({"type": "input_queued", "kind": "text"})
                                )
                            except Exception:
                                pass

                elif msg_type == "mic_detect":
                    rms = json_message.get("rms")
                    ts = json_message.get("ts")
                    logger.info(f"[Mic Detection] theater_id={theater_id} rms={rms} ts={ts}")

                elif msg_type == "activity_start":
                    logger.info(
                        "[Activity Start] theater_id=%s reason=%s",
                        theater_id,
                        json_message.get("reason", "unspecified"),
                    )
                    if hasattr(agent_session, "send_activity_start"):
                        agent_session.send_activity_start()

                elif msg_type == "activity_end":
                    logger.info(
                        "[Activity End] theater_id=%s reason=%s",
                        theater_id,
                        json_message.get("reason", "unspecified"),
                    )
                    # The final decoded frame can be smaller than the normal
                    # 30ms forwarding chunk. It belongs to the just-ended
                    # turn, so deliver it before closing the activity rather
                    # than leaving it buffered until another frame arrives.
                    flush_audio_buffer(force_all=True)
                    if agent_session.send_activity_end():
                        try:
                            await websocket.send_text(
                                json.dumps({"type": "input_queued", "kind": "voice"})
                            )
                        except Exception:
                            pass

                elif msg_type == "ping":
                    if agent_session.canvas_state_manager:
                        agent_session.canvas_state_manager.tool_response.set_activity("live", active=True, recent_seconds=10.0)
                    try:
                        await websocket.send_text(json.dumps({"type": "pong", "ts": json_message.get("ts")}))
                    except Exception:
                        pass

                elif msg_type == "image":
                    raw_data = json_message.get("data")
                    if raw_data:
                        try:
                            image_data = base64.b64decode(raw_data)
                            if image_data:
                                mime_type = json_message.get("mimeType", "image/jpeg")
                                image_blob = types.Blob(mime_type=mime_type, data=image_data)
                                agent_session.send_realtime(image_blob)
                        except Exception as e:
                            logger.warning(f"Failed to decode image payload: {e}")
    except (WebSocketDisconnect, RuntimeError):
        logger.debug(f"[LiveStreamService] Client disconnected for theater_id={theater_id}")
    finally:
        if audio_buffer:
            flush_audio_buffer(force_all=True)
        await agent_session.remove_websocket(websocket)

