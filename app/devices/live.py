"""Wakes the device sockets this process holds when a command for their device is inserted."""

import asyncio
import contextlib
import logging
import uuid

import asyncpg

from app.config import settings

logger = logging.getLogger(__name__)

CHANNEL = "device_command"
KEEPALIVE_TIMEOUT_S = 5
_wakers: dict[uuid.UUID, tuple[uuid.UUID, asyncio.Event]] = {}
_task: asyncio.Task | None = None


def register(device_id: uuid.UUID, conn_id: uuid.UUID) -> asyncio.Event:
    wake = asyncio.Event()
    _wakers[device_id] = (conn_id, wake)
    return wake


def unregister(device_id: uuid.UUID, conn_id: uuid.UUID) -> None:
    held = _wakers.get(device_id)
    if held is not None and held[0] == conn_id:
        del _wakers[device_id]


def wake(device_id: uuid.UUID) -> None:
    held = _wakers.get(device_id)
    if held is not None:
        held[1].set()


def wake_all() -> None:
    for _conn_id, event in list(_wakers.values()):
        event.set()


def _on_command(_conn, _pid, _channel, payload: str) -> None:
    try:
        wake(uuid.UUID(payload))
    except ValueError:
        return


async def _listen_forever() -> None:
    dsn = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    while True:
        conn = None
        try:
            conn = await asyncpg.connect(dsn)
            await conn.add_listener(CHANNEL, _on_command)
            logger.info("Device command listener connected")
            # pinned by test_listener_wakes_every_socket_once_it_connects
            wake_all()
            while not conn.is_closed():
                await asyncio.sleep(15)
                # pinned by test_listener_keep_alive_times_out
                await conn.execute("SELECT 1", timeout=KEEPALIVE_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Device command listener lost its connection; retrying", exc_info=True)
        finally:
            if conn is not None and not conn.is_closed():
                # pinned by test_listener_keep_alive_times_out
                conn.terminate()
        await asyncio.sleep(5)


async def start() -> None:
    global _task
    if not settings.database_url:
        return
    _task = asyncio.create_task(_listen_forever())


async def stop() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _task
    _task = None
