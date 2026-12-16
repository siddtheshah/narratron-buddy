"""Application-wide objects and runtime flags.

Application entry points and HTTP routes access shared services through module
attributes (for example, ``object_registry.db``). Classes receive collaborators
explicitly from this composition root or a calling factory. Keeping construction
here ensures the HTTP routes, agent runtime, and test configuration operate on
the same instances.
"""

import atexit
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from pathlib import Path
import os
import sys
import uuid

from absl import flags
from dotenv import load_dotenv
from fastapi import FastAPI
from google.cloud import storage

from components.canvas.canvas_state_service import CanvasStateService
from components.theater_manager import TheaterManager
from pricing.pricing_controller import PricingController
from providers.registry import get_configured_decision_provider, get_text_response_provider
from services.adventure_service import AdventureService, CACHE_CHECK_INTERVAL_SECONDS, ensure_adventures_root
from services.avatar_service import AvatarService, ensure_avatars_root
from services.game_service import GameService, ensure_games_root
from services.live_agent_manager import LiveAgentSessionManager
from services.music_catalog import MusicCatalog
from services.sound_effects_catalog import SoundEffectsCatalog
from services.suggestion_service import SuggestionService
from services.text_beautifier import TextBeautifier
from services.user_stamp_resolver import UserStampResolver
from storage.database import CloudPostgresDatabaseManager, LocalDatabaseManager
from storage.stamp_storage import StampStorage, ensure_stamps_root
from storage.theater_repository import TheaterRepository, ensure_theaters_root
from storage.local_theater_repository import LocalTheaterRepository
from storage.gcs_theater_repository import GCSTheaterRepository
from utils.config_loader import get_app_config
from utils.frontend_build import ensure_canvas_assets_built

# Repository-level paths are shared application constants, alongside the
# service instances below.  Route modules should import this from the registry
# rather than deriving their own location from ``__file__``.
PROJECT_ROOT = Path(__file__).resolve().parent
SERVER_RUN_ID = str(uuid.uuid4())


flags.DEFINE_boolean(
    "use_in_memory_artifacts",
    False,
    "Use PreloadedInMemoryArtifactService pre-loaded with test artifacts.",
)
if "testing_use_local" not in flags.FLAGS:
    flags.DEFINE_boolean(
        "testing_use_local",
        False,
        "Use local resources (database, adventures, theater repository) for testing and development.",
    )
flags.DEFINE_boolean(
    "with_empty_db",
    False,
    "Replace the local development database before starting (requires --testing_use_local).",
)
flags.DEFINE_boolean(
    "allow_mock_payments",
    False,
    "Allow mock/simulated credit purchases when the live gateway is unconfigured.",
)
flags.DEFINE_string("host", "localhost", "Host to run the app on.")
flags.DEFINE_integer("port", 8000, "Port to run the app on.")
flags.DEFINE_string("log_prefixes", "", "Comma-separated substrings; only matching logs are shown.")
flags.DEFINE_bool("suppress_polling", True, "Suppress frequent polling logs.")
flags.DEFINE_float(
    "database_connection_timeout_seconds",
    5.0,
    "Maximum duration of a live database operation.",
)
flags.DEFINE_integer(
    "database_pool_size",
    8,
    "Maximum number of live database connections.",
)
flags.DEFINE_float(
    "database_pool_checkout_timeout_seconds",
    5.0,
    "Maximum duration a request waits for an idle database connection.",
)

FLAGS = flags.FLAGS
sys.argv = FLAGS(sys.argv, known_only=True)


def shutdown_database_connection() -> None:
    """Close active database connections when the server receives Ctrl+C / shutdown signal."""
    db.close()


STORAGE_BILLING_CHECK_INTERVAL_SECONDS: float = float(
    os.getenv("STORAGE_BILLING_CHECK_INTERVAL_SECONDS", "3600.0")
)


async def run_storage_billing_loop(stop: asyncio.Event) -> None:
    """Periodically charge storage billing and advance the watermark without blocking the event loop."""
    try:
        await asyncio.to_thread(db.run_storage_billing_tick)
    except Exception:
        logging.getLogger(__name__).exception("Initial storage billing tick failed.")

    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=STORAGE_BILLING_CHECK_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            try:
                await asyncio.to_thread(db.run_storage_billing_tick)
            except Exception:
                logging.getLogger(__name__).exception("Storage billing tick failed.")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Run for every entry point, including uvicorn main:app and api_server.app:app.
    await asyncio.to_thread(ensure_canvas_assets_built)
    # Route modules are loaded by the time the ASGI lifespan begins. Rebuild
    # from rendered pages so search always reflects the deployed docs.
    from api_server.pages import rebuild_docs_search_index

    rebuild_docs_search_index()
    # Finish the first load before accepting requests; subsequent checks never
    # put filesystem scans on the card-listing request path.
    await asyncio.to_thread(adventure_service.list_adventures, force_refresh=True)
    await asyncio.to_thread(game_service.list_games, force_refresh=True)
    await asyncio.to_thread(avatar_service.list_avatars, force_refresh=True)
    stop = asyncio.Event()
    monitor = asyncio.create_task(monitor_adventure_catalog(stop))
    storage_billing_task = asyncio.create_task(run_storage_billing_loop(stop))
    try:
        yield
    finally:
        stop.set()
        try:
            await monitor
        finally:
            try:
                await storage_billing_task
            finally:
                shutdown_database_connection()


async def monitor_adventure_catalog(stop: asyncio.Event) -> None:
    """Check shared adventure storage without blocking the server event loop."""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=CACHE_CHECK_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            try:
                await asyncio.to_thread(adventure_service.refresh_if_changed)
                await asyncio.to_thread(game_service.refresh_if_changed)
                await asyncio.to_thread(avatar_service.refresh_if_changed)
            except Exception:
                logging.getLogger(__name__).exception("Adventure catalog refresh failed; retaining cached cards.")


load_dotenv()
config = get_app_config()
app = FastAPI(lifespan=lifespan, docs_url="/fastapi-docs")


def invalidate_theater_storage(theater_id: str) -> None:
    """Resolve the active database when a working copy or saved package changes."""
    db.invalidate_theater_storage(theater_id)


theater_manager = TheaterManager(storage_changed=invalidate_theater_storage)
theater_repository: TheaterRepository
if FLAGS.testing_use_local:
    theater_repository = LocalTheaterRepository(ensure_theaters_root(), storage_changed=invalidate_theater_storage)
else:
    theater_repository = GCSTheaterRepository(
        ensure_theaters_root(),
        bucket=storage.Client().bucket(os.getenv("GCS_BUCKET", "narratron-buddy-app-storage")),
        storage_changed=invalidate_theater_storage,
    )
pricing_controller = PricingController.from_env()
local_database_path = PROJECT_ROOT / "deployer.db"
if FLAGS.testing_use_local and FLAGS.with_empty_db:
    # This is deliberately opt-in: local mode is also used to resume a canvas
    # after restarting the server, so its database must survive by default.
    for database_file in (
        local_database_path,
        local_database_path.with_name(f"{local_database_path.name}-wal"),
        local_database_path.with_name(f"{local_database_path.name}-shm"),
    ):
        database_file.unlink(missing_ok=True)
db = (
    LocalDatabaseManager(local_database_path, pricing_controller=pricing_controller)
    if FLAGS.testing_use_local or "pytest" in sys.modules
    else CloudPostgresDatabaseManager(
        pricing_controller=pricing_controller,
        connection_timeout=FLAGS.database_connection_timeout_seconds,
        pool_size=FLAGS.database_pool_size,
        checkout_timeout=FLAGS.database_pool_checkout_timeout_seconds,
    )
)
decision_provider = get_configured_decision_provider(config)
text_beautifier = TextBeautifier(
    text_provider=get_text_response_provider(
        "gemini-2-5", options={"model": config.get("text_beautifier_model", "gemini-3.5-flash-lite")},
    ),
    decision_provider=decision_provider,
)
stamp_storage = StampStorage(ensure_stamps_root())
user_stamp_resolver = UserStampResolver(db, stamp_storage)
canvas_states = CanvasStateService(
    theater_manager, text_beautifier=text_beautifier, user_stamp_resolver=user_stamp_resolver.resolve,
)
music_catalog = MusicCatalog.from_config(
    decision_provider=decision_provider,
    config=config,
    database_manager=db,
)
sound_effects_catalog = SoundEffectsCatalog.from_config(
    decision_provider=decision_provider,
    config=config,
    database_manager=db,
)
live_agent_manager = LiveAgentSessionManager(
    app_name="narratron-combined",
    config=config,
    theater_manager=theater_manager,
    database_manager=db,
    music_catalog=music_catalog,
    sound_effects_catalog=sound_effects_catalog,
    canvas_state_service=canvas_states,
    decision_provider=decision_provider,
)
suggestion_service = SuggestionService(config=config)
adventure_service = AdventureService(ensure_adventures_root())
game_service = GameService(ensure_games_root())
avatar_service = AvatarService(ensure_avatars_root())

atexit.register(shutdown_database_connection)
