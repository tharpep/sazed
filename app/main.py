"""Sazed — personal AI agent entry point."""

import logging
from contextlib import asynccontextmanager

import sentry_sdk
from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

from app import spend_alert
from app.activity import gateway_feed as activity_feed
from app.activity import live as activity_live
from app.activity import public_map
from app.agent import idle_sessions
from app.automations import runner as automation_runner
from app.board import comment_answers
from app.board import names as card_names
from app.buzzes import morning as buzz_morning
from app.config import settings
from app.db import close_pool, init_pool
from app.dependencies import verify_api_key
from app.devices import live as device_live
from app.http_client import shutdown as http_client_shutdown
from app.http_client import startup as http_client_startup
from app.jobs import ci_watch, reaper
from app.notes import links as notes_links
from app.notes import sweep as notes_sweep
from app.routers import (
    activity,
    agent_profiles,
    approvals,
    audio,
    audit,
    automations,
    backlog,
    bakeoffs,
    board,
    buzzes,
    chat,
    claude_usage,
    comments,
    conversations,
    devices,
    dispatch,
    events,
    finance,
    health,
    home,
    jobs,
    journal,
    kb,
    learning,
    memory,
    merging,
    notes,
    phone,
    procedures,
    record,
    routines,
    sessions,
    stored,
    think,
    tools,
    use,
    voice,
    work,
    worker,
)

logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO, including API keys that some providers take as query
# parameters (GNews, Google Maps, fact checks). Keep it at WARNING so keys never reach the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def _configure_logging() -> None:
    level = logging.DEBUG if settings.debug else logging.INFO
    logging.basicConfig(level=level, force=True)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    if settings.debug:
        logger.debug("DEBUG logging enabled — full agent flow output active")


def _configure_sentry() -> None:
    """No-op unless SENTRY_DSN is set — nothing to configure until a Sentry
    project exists. logger.error/exception calls are captured automatically
    via the logging integration once it is."""
    if not settings.sentry_dsn:
        return
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        integrations=[
            FastApiIntegration(),
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        traces_sample_rate=settings.sentry_traces_sample_rate,
        send_default_pii=False,
    )
    logger.info("Sentry error tracking enabled")


@asynccontextmanager
async def lifespan(app: FastAPI):
    _configure_logging()
    _configure_sentry()
    await init_pool()
    await http_client_startup()
    await automation_runner.start()
    await ci_watch.start()
    await reaper.start()
    await idle_sessions.start()
    await notes_sweep.start()
    await spend_alert.start()
    await buzz_morning.start()
    await activity_live.start()
    await activity_feed.start()
    await public_map.start()
    await device_live.start()
    await card_names.start()
    await comment_answers.start()
    yield
    await comment_answers.stop()
    await card_names.stop()
    await device_live.stop()
    await public_map.stop()
    await activity_feed.stop()
    await activity_live.stop()
    await automation_runner.stop()
    await ci_watch.stop()
    await reaper.stop()
    await idle_sessions.stop()
    await notes_sweep.stop()
    await notes_links.stop()
    await spend_alert.stop()
    await buzz_morning.stop()
    await http_client_shutdown()
    await close_pool()


app = FastAPI(
    title="Sazed",
    description="Personal AI agent",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[audio.ENGINE_HEADER],
)

app.add_exception_handler(RequestValidationError, stored.refused)

app.include_router(health.router)
app.include_router(
    audio.router, prefix="/audio", tags=["audio"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    voice.router, prefix="/voice", tags=["voice"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    chat.router, prefix="/chat", tags=["chat"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    conversations.router,
    prefix="/conversations",
    tags=["conversations"],
    dependencies=[Depends(verify_api_key)],
)
app.include_router(
    memory.router, prefix="/memory", tags=["memory"], dependencies=[Depends(verify_api_key)]
)
app.include_router(kb.router, prefix="/kb", tags=["kb"], dependencies=[Depends(verify_api_key)])
app.include_router(
    tools.router, prefix="/tools", tags=["tools"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    audit.router, prefix="/audit", tags=["audit"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    finance.router, prefix="/finance", tags=["finance"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    home.router, prefix="/home", tags=["home"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    routines.router, prefix="/routines", tags=["routines"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    buzzes.router, prefix="/buzzes", tags=["buzzes"], dependencies=[Depends(verify_api_key)]
)
app.include_router(use.router, prefix="/use", tags=["use"], dependencies=[Depends(verify_api_key)])
app.include_router(
    journal.router, prefix="/journal", tags=["journal"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    notes.router, prefix="/notes", tags=["notes"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    phone.router, prefix="/phone", tags=["phone"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    think.router, prefix="/think", tags=["think"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    automations.router,
    prefix="/automations",
    tags=["automations"],
    dependencies=[Depends(verify_api_key)],
)
app.include_router(
    activity.router, prefix="/activity", tags=["activity"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    approvals.router,
    prefix="/approvals",
    tags=["approvals"],
    dependencies=[Depends(verify_api_key)],
)
app.include_router(
    backlog.router, prefix="/backlog", tags=["backlog"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    comments.router, prefix="/board", tags=["board"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    merging.router, prefix="/board", tags=["board"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    board.router, prefix="/board", tags=["board"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    work.router, prefix="/work", tags=["work"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    agent_profiles.router,
    prefix="/agents",
    tags=["agents"],
    dependencies=[Depends(verify_api_key)],
)
app.include_router(
    dispatch.router, prefix="/dispatch", tags=["dispatch"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    sessions.router, prefix="/sessions", tags=["sessions"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    jobs.router, prefix="/jobs", tags=["jobs"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    bakeoffs.router, prefix="/bakeoffs", tags=["bakeoffs"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    learning.router,
    prefix="/learning",
    tags=["learning"],
    dependencies=[Depends(verify_api_key)],
)
app.include_router(
    events.router, prefix="/events", tags=["events"], dependencies=[Depends(verify_api_key)]
)
app.include_router(claude_usage.ingest_router, prefix="/claude-usage", tags=["claude-usage"])
app.include_router(
    claude_usage.router,
    prefix="/claude-usage",
    tags=["claude-usage"],
    dependencies=[Depends(verify_api_key)],
)
# The worker authenticates with its own key (X-Worker-Key), checked inside the router.
app.include_router(worker.router, prefix="/worker", tags=["worker"])
# pinned by test_main_mounts_only_the_token_routes_without_the_api_key
app.include_router(devices.token_router, prefix="/devices", tags=["devices"])
app.include_router(
    devices.router, prefix="/devices", tags=["devices"], dependencies=[Depends(verify_api_key)]
)
app.include_router(
    procedures.router,
    prefix="/procedures",
    tags=["procedures"],
    dependencies=[Depends(verify_api_key)],
)
app.include_router(
    record.router, prefix="/record", tags=["record"], dependencies=[Depends(verify_api_key)]
)
