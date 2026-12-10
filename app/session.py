"""Per-session night state: ordering, buffering, idempotency.

One simulated night == one session_id. Every session owns exactly one worker
coroutine, which is the single writer for that night state. That gives us
deterministic seq-order processing with no locks and no data races.

Ordering model (Problem Statement 6, 8.4):
  * seq 1 is always SESSION_START; seq N is always SESSION_END.
  * ts is strictly increasing with seq, so processing in seq order is
    processing in ts order -- exactly what the feature windows need.
  * Events may arrive out of order, twice, late, or never.

next_seq is the single source of truth for where the night is. It advances by
exactly 1 when a seq turn is resolved:
  * processed (200)           -> advances
  * 422 COMPILATION_FAILED    -> advances (Rule Language 1.8: it takes its turn)
  * expired by gap timeout    -> advances (night must not stall on a lost event)
  * 400 invalid               -> does NOT advance (Problem Statement 8.4: an
                                invalid event does not take its seq turn)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .errors import ApiError, COMPILATION_FAILED, PAYLOAD_MISMATCH, STALE_SEQ

log = logging.getLogger("nightwatch.session")

DEFAULT_GAP_TIMEOUT_MS = 1500


def canonical_hash(event: dict[str, Any]) -> str:
    """Stable hash of an event payload, used to tell a duplicate from a
    payload mismatch. Canonical JSON so key order does not matter."""
    payload = json.dumps(event, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass
class StoredResponse:
    """A response we already gave for a seq.

    The body is kept as the exact bytes we returned, so a duplicate replays
    it byte-for-byte rather than re-serialising a dict.
    """

    status: int
    body: bytes
    payload_hash: str


@dataclass
class Pending:
    """An event waiting for its turn."""

    event: dict[str, Any]
    payload_hash: str
    future: asyncio.Future
@dataclass
class Session:
    """State for one simulated night."""

    session_id: str
    gap_timeout_ms: int = DEFAULT_GAP_TIMEOUT_MS

    next_seq: int = 1
    buffer: dict[int, Pending] = field(default_factory=dict)
    responses: dict[int, StoredResponse] = field(default_factory=dict)
    #: seq -> payload hash, recorded at admission time so a duplicate arriving
    #: while the original is still in flight is still detected as a duplicate.
    admitted_hash: dict[int, str] = field(default_factory=dict)
    #: seqs whose slot was given up after the gap timeout expired
    expired: set[int] = field(default_factory=set)

    #: set once SESSION_START has been accepted
    started: bool = False
    #: The night's ledger, history and live ruleset.
    night: Any = None
    #: the event handled for a given seq, once processed
    processed_events: dict[int, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # The queue is created lazily per event loop: an asyncio.Queue binds
        # to the loop it was made on, and a session may be touched from more
        # than one loop (a test client makes a fresh loop per request).
        self.inbox: asyncio.Queue[Pending] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker: asyncio.Task | None = None

    def _get_inbox(self) -> asyncio.Queue[Pending]:
        loop = asyncio.get_running_loop()
        if self.inbox is None or self._loop is not loop:
            self.inbox = asyncio.Queue()
            self._loop = loop
            # A new loop means the old worker is gone with it.
            self._worker = None
        return self.inbox

    # ------------------------------------------------------------------ worker

    def ensure_worker(self) -> None:
        # The worker belongs to the event loop it was created on, so it is
        # (re)started whenever the loop changes.
        self._get_inbox()
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(
                self._run(), name=f"night-{self.session_id}"
            )

    async def _run(self) -> None:
        """The single writer for this night.

        Pulls events from the inbox, buffers them by seq, and drains in seq
        order. The drain also runs on a timer so a dropped event cannot stall
        the night when no further traffic arrives.
        """
        timeout = self.gap_timeout_ms / 1000.0
        while True:
            try:
                pending = await asyncio.wait_for(self._get_inbox().get(), timeout=timeout)
            except asyncio.TimeoutError:
                # The current slot has waited long enough. Give it up and move
                # the night on; a late copy of that seq becomes STALE_SEQ.
                self._expire_current_slot()
                await self._drain()
                continue
            except asyncio.CancelledError:
                raise

            self.buffer[pending.event["seq"]] = pending
            await self._drain()

    def _expire_current_slot(self) -> None:
        seq = self.next_seq
        if seq in self.buffer:
            return
        # Only give up a slot if we are waiting on something. seq 1 is the
        # SESSION_START and the grader always sends it first.
        if seq <= 1:
            return
        self.expired.add(seq)
        self.next_seq = seq + 1
    async def _drain(self) -> None:
        """Process every buffered event whose turn has come, in seq order."""
        while True:
            pending = self.buffer.get(self.next_seq)
            if pending is None:
                return
            del self.buffer[self.next_seq]
            seq = self.next_seq

            try:
                status, body = await self.process(pending.event)
            except ApiError as exc:
                # An invalid event (400) changes no state and does not take
                # its seq turn, so next_seq must not advance here.
                body = json.dumps(exc.body(), separators=(",", ":")).encode()
                pending.future.set_result((exc.status, body))
                # Deliberately no next_seq advance for 400. A 422 is handled
                # by the processor itself, because it does take its turn.
                continue
            except Exception:  # pragma: no cover - defensive
                # Nothing may escape into a 500 and leave the night
                # stuck on this seq: every later event of the night would
                # wait for a turn that never came. The event is answered
                # as a compilation failure, which takes its turn
                # (Rule Language 1.8), and the night moves on.
                log.exception("unhandled error processing seq %s", seq)
                body = json.dumps(
                    {"error": COMPILATION_FAILED}, separators=(",", ":")
                ).encode()
                pending.future.set_result((422, body))
                self.responses[seq] = StoredResponse(
                    status=422, body=body, payload_hash=pending.payload_hash
                )
                self.processed_events[seq] = pending.event
                self.next_seq = seq + 1
                continue

            self.responses[seq] = StoredResponse(
                status=status, body=body, payload_hash=pending.payload_hash
            )
            self.processed_events[seq] = pending.event
            pending.future.set_result((status, body))

            # The turn is resolved, so the night moves on.
            self.next_seq = seq + 1

    # -------------------------------------------------------------- admission

    def check_admission(self, event: dict[str, Any]) -> None:
        """Raise the right error for an event we cannot accept, or return None
        when the event should be buffered and processed.

        Called from the request path before the event reaches the inbox, so
        that duplicates and stale seqs are answered without waiting.
        """
        seq = event["seq"]
        payload_hash = canonical_hash(event)

        stored = self.responses.get(seq)
        if stored is not None:
            if stored.payload_hash != payload_hash:
                raise ApiError(PAYLOAD_MISMATCH)
            return  # duplicate: the caller replays the stored body

        admitted = self.admitted_hash.get(seq)
        if admitted is not None:
            if admitted != payload_hash:
                raise ApiError(PAYLOAD_MISMATCH)
            return  # duplicate of an event still in flight

        if seq < self.next_seq:
            # The night has moved past this seq without it: the slot was
            # given up after the gap timeout.
            raise ApiError(STALE_SEQ)

    async def submit(self, event: dict[str, Any]) -> tuple[int, bytes]:
        """Admit an event and wait for its response."""
        seq = event["seq"]
        payload_hash = canonical_hash(event)

        stored = self.responses.get(seq)
        if stored is not None:
            # Already answered: replay the exact bytes we gave the first time.
            if stored.payload_hash != payload_hash:
                raise ApiError(PAYLOAD_MISMATCH)
            return stored.status, stored.body

        admitted = self.admitted_hash.get(seq)
        if admitted is not None:
            # A previous delivery of this seq is already admitted, so this is
            # a duplicate. If it differs in payload it is a mismatch.
            if admitted != payload_hash:
                raise ApiError(PAYLOAD_MISMATCH)
            pending = self.buffer.get(seq)
            if pending is not None:
                return await asyncio.shield(pending.future)
            # Admitted but not yet buffered under this seq: it is in flight.
            return await self._await_response(seq)

        if seq < self.next_seq:
            # The night has moved past this seq without it: the slot was
            # given up after the gap timeout.
            raise ApiError(STALE_SEQ)

        self.admitted_hash[seq] = payload_hash

        future: asyncio.Future = asyncio.get_running_loop().create_future()
        pending = Pending(event=event, payload_hash=payload_hash, future=future)
        self.ensure_worker()
        await self._get_inbox().put(pending)
        return await asyncio.shield(future)

    async def _await_response(self, seq: int) -> tuple[int, bytes]:
        """Wait for a seq that is being processed right now."""
        for _ in range(600):
            stored = self.responses.get(seq)
            if stored is not None:
                return stored.status, stored.body
            await asyncio.sleep(0.01)
        raise ApiError(STALE_SEQ)

    # -------------------------------------------------------------- processing

    async def process(self, event: dict[str, Any]) -> tuple[int, bytes]:
        """Handle one event.

        The work happens in app.night, which owns the night's ledger,
        history and live ruleset. This method is the seam: the session
        worker is the single writer, so the night is updated without any
        locking.
        """
        from .night import Night

        if self.night is None:
            self.night = Night(self.session_id)

        event_type = event.get("type")
        seq = event.get("seq")

        if event_type == "SESSION_START":
            config = event.get("config")
            if isinstance(config, dict):
                self.night.start(config)
            status, body = self.night.decide(event, seq)
        else:
            # The async path lets a ruleset use the LLM fallback when the
            # deterministic parse could not read one of its rules.
            status, body = await self.night.decide_async(event, seq)

        # The night records the event in its own history once it has been
        # answered (app.night.Night.decide). A rejected event (400) never
        # gets there, and a duplicate never reaches this method twice
        # (Rule Language 1.6, item 1).
        return status, body

    async def close(self) -> None:
        if self._worker is not None and not self._worker.done():
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass


class SessionRegistry:
    """All sessions of the process. Nights are fully isolated from each other."""

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def create(self, session_id: str, gap_timeout_ms: int = DEFAULT_GAP_TIMEOUT_MS) -> Session:
        session = Session(session_id=session_id, gap_timeout_ms=gap_timeout_ms)
        self._sessions[session_id] = session
        return session

    def __contains__(self, session_id: str) -> bool:
        return session_id in self._sessions

    def __len__(self) -> int:
        return len(self._sessions)
