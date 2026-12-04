"""One writer per conversation: a lease on the session, held by one turn or one note at a time.

Design: My-AI plans/living-sazed-2026-12-01/one-writer-design.md. The row in
`conversation_leases` is the lease; the in-process state beside it cancels a superseded turn and
wakes the next waiter without polling.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from app.db import get_pool

logger = logging.getLogger(__name__)

USER = "user"
SAZED = "sazed"

LEASE_TTL_S = 30.0
HEARTBEAT_S = 10.0
# A healthy turn ends well inside this (each LLM call times out at turn_timeout_seconds); past it
# the heartbeat stops the turn, before its row can lapse to another holder.
LEASE_MAX_S = 1200.0
USER_WAIT_S = 120.0
SAZED_WAIT_S = LEASE_MAX_S + 2 * LEASE_TTL_S
# How often a waiter re-reads the row while another process holds it.
POLL_S = 1.0
# How long a takeover waits for a stopped turn's cleanup writes before writing anyway.
TAKEOVER_WAIT_S = 10.0


class ConversationBusy(Exception):
    """The conversation stayed held past the waiter's limit."""


@dataclass(eq=False)
class Lease:
    session_id: uuid.UUID
    device: str | None
    kind: str
    token: uuid.UUID = field(default_factory=uuid.uuid4)
    task: asyncio.Task | None = None
    stopped: str | None = None
    acquired_at: float = 0.0
    deadline: float = 0.0
    wake: asyncio.Event | None = None
    heartbeat: asyncio.Task | None = None

    def replaced_by(self, newer: "Lease") -> bool:
        return (
            newer.kind == USER
            and self.kind == USER
            and newer.device is not None
            and self.device == newer.device
        )


class PgLeaseStore:
    async def claim(self, lease: Lease) -> bool:
        holder = await get_pool().fetchval(
            """
            INSERT INTO conversation_leases AS l (session_id, holder, device, kind, expires_at)
            VALUES ($1, $2, $3, $4, NOW() + make_interval(secs => $5))
            ON CONFLICT (session_id) DO UPDATE
               SET holder = EXCLUDED.holder, device = EXCLUDED.device, kind = EXCLUDED.kind,
                   acquired_at = NOW(), heartbeat_at = NOW(), expires_at = EXCLUDED.expires_at
             WHERE l.expires_at < NOW() OR l.holder = EXCLUDED.holder
            RETURNING holder
            """,
            lease.session_id,
            lease.token,
            lease.device,
            lease.kind,
            LEASE_TTL_S,
        )
        return holder == lease.token

    async def renew(self, lease: Lease) -> bool:
        status = await get_pool().execute(
            "UPDATE conversation_leases SET heartbeat_at = NOW(),"
            " expires_at = NOW() + make_interval(secs => $3)"
            " WHERE session_id = $1 AND holder = $2",
            lease.session_id,
            lease.token,
            LEASE_TTL_S,
        )
        return status != "UPDATE 0"

    async def release(self, lease: Lease) -> None:
        await get_pool().execute(
            "DELETE FROM conversation_leases WHERE session_id = $1 AND holder = $2",
            lease.session_id,
            lease.token,
        )


store = PgLeaseStore()


class _Conversation:
    def __init__(self) -> None:
        self.holder: Lease | None = None
        self.waiting: list[Lease] = []

    def next_up(self) -> Lease | None:
        # Sazed's own writes wait behind every user turn, even ones that arrived later.
        return next((w for w in self.waiting if w.kind == USER), None) or next(
            iter(self.waiting), None
        )

    def wake_all(self) -> None:
        for w in self.waiting:
            w.wake.set()


_conversations: dict[uuid.UUID, _Conversation] = {}


def _now() -> float:
    return asyncio.get_running_loop().time()


def _stop(lease: Lease, reason: str) -> None:
    # Once only: a second cancel would cut short the shielded cleanup writes of a turn that is
    # already stopping.
    if lease.stopped:
        return
    lease.stopped = reason
    if lease.task is not None and not lease.task.done():
        lease.task.cancel()


def _forget_if_idle(lease: Lease) -> None:
    conv = _conversations.get(lease.session_id)
    if conv is not None and conv.holder is None and not conv.waiting:
        del _conversations[lease.session_id]


async def _release_row(lease: Lease) -> None:
    try:
        await asyncio.shield(store.release(lease))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("session %s: lease release failed", lease.session_id, exc_info=True)


async def _take_over_from(conv: _Conversation, holder: Lease) -> None:
    """Clear a holder whose task ended without releasing, or whose lease ran out.

    A running holder is stopped and given TAKEOVER_WAIT_S to finish its cleanup, so its last
    rows land before the next writer's first one.
    """
    if not holder.task.done():
        logger.warning(
            "session %s: turn held the lease past its expiry; stopping it", holder.session_id
        )
        _stop(holder, "expired")
        done, _ = await asyncio.wait({holder.task}, timeout=TAKEOVER_WAIT_S)
        if not done:
            logger.warning(
                "session %s: stopped turn still running after %ss; taking over",
                holder.session_id,
                TAKEOVER_WAIT_S,
            )
    if holder.heartbeat is not None:
        holder.heartbeat.cancel()
    if conv.holder is holder:
        conv.holder = None
    await _release_row(holder)


async def _heartbeat(lease: Lease) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_S)
        # Every way the lease can lapse stops the turn here first, so no other process that
        # claims the expired row ever writes beside it.
        if _now() - lease.acquired_at >= LEASE_MAX_S:
            logger.warning(
                "session %s: turn passed %ss; stopping it", lease.session_id, LEASE_MAX_S
            )
            _stop(lease, "expired")
            return
        renewed_at = _now()
        try:
            held = await store.renew(lease)
        except Exception:
            logger.warning("session %s: lease renew failed", lease.session_id, exc_info=True)
            # The row would lapse before the next beat could renew it.
            if _now() + HEARTBEAT_S >= lease.deadline:
                _stop(lease, "expired")
                return
            continue
        if not held:
            logger.warning(
                "session %s: lease taken by another holder; stopping the turn", lease.session_id
            )
            _stop(lease, "lost")
            return
        lease.deadline = renewed_at + LEASE_TTL_S


async def acquire(lease: Lease, wait_s: float, on_wait: Callable[[], None] | None = None) -> Lease:
    """Wait for the conversation, then hold it; the caller's task is the one a newer message
    from the same device cancels."""
    lease.task = asyncio.current_task()
    lease.wake = asyncio.Event()
    conv = _conversations.setdefault(lease.session_id, _Conversation())
    for other in [conv.holder, *conv.waiting]:
        if other is not None and other.replaced_by(lease):
            _stop(other, "superseded")
    conv.waiting.append(lease)
    give_up = _now() + wait_s
    told = False
    claiming = False
    try:
        while True:
            holder = conv.holder
            if holder is not None and (holder.task.done() or _now() >= holder.deadline):
                await _take_over_from(conv, holder)
                continue
            if conv.holder is None and conv.next_up() is lease:
                claiming = True
                claimed = await store.claim(lease)
                claiming = False
                if claimed:
                    conv.waiting.remove(lease)
                    conv.holder = lease
                    lease.acquired_at = _now()
                    lease.deadline = lease.acquired_at + LEASE_TTL_S
                    lease.heartbeat = asyncio.create_task(_heartbeat(lease))
                    return lease
            remaining = give_up - _now()
            if remaining <= 0:
                raise ConversationBusy(f"session {lease.session_id} is busy")
            if not told and on_wait is not None:
                on_wait()
                told = True
            if conv.holder is not None:
                timeout = max(conv.holder.deadline - _now(), 0.01)
            else:
                timeout = POLL_S
            lease.wake.clear()
            try:
                await asyncio.wait_for(lease.wake.wait(), min(remaining, timeout))
            except TimeoutError:
                pass
    except BaseException:
        if lease in conv.waiting:
            conv.waiting.remove(lease)
        try:
            # A claim cut off in flight may have committed; release by token or the row
            # blocks the conversation for a TTL.
            if claiming:
                await _release_row(lease)
        finally:
            conv.wake_all()
            _forget_if_idle(lease)
        raise


async def release(lease: Lease) -> None:
    if lease.heartbeat is not None:
        lease.heartbeat.cancel()
    conv = _conversations.get(lease.session_id)
    try:
        await _release_row(lease)
    finally:
        if conv is not None and conv.holder is lease:
            conv.holder = None
            conv.wake_all()
        _forget_if_idle(lease)


@asynccontextmanager
async def hold(
    lease: Lease, wait_s: float | None = None, on_wait: Callable[[], None] | None = None
) -> AsyncIterator[Lease]:
    if wait_s is None:
        wait_s = USER_WAIT_S if lease.kind == USER else SAZED_WAIT_S
    await acquire(lease, wait_s, on_wait)
    try:
        yield lease
    finally:
        await release(lease)
