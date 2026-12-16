"""Versioned session storage with atomic claims and revision-checked writes."""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from ._json import FrozenModel, FrozenObject
from .exceptions import SessionConflictError

_OpaqueIdentifier = Annotated[
    str, Field(strict=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
]


class SessionScope(FrozenModel):
    """Trusted application and tenant scope plus an opaque session identifier.

    The storage key is not an authorization mechanism. The host must authorize
    access before passing a scope to the engine.
    """

    application_id: _OpaqueIdentifier
    tenant_id: _OpaqueIdentifier
    session_id: _OpaqueIdentifier


class SessionClaim(FrozenModel):
    """An atomic lease and fencing token for a session writer."""

    owner: UUID
    fence: int = Field(ge=1)


class StoredSession(FrozenModel):
    """A revisioned persistence envelope with an immutable JSON snapshot."""

    version: Literal[1] = 1
    revision: int = Field(ge=1)
    state: FrozenObject


_LeaseSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]
_Revision = Annotated[int, Field(ge=1, strict=True)]


class AcquireSessionRequest(FrozenModel):
    """Claim the right to write one scoped session."""

    scope: SessionScope
    owner: UUID
    lease_seconds: _LeaseSeconds


class _ScopedClaim(FrozenModel):
    scope: SessionScope
    claim: SessionClaim


class ReleaseSessionRequest(_ScopedClaim):
    """Release an existing scoped claim without affecting other writers."""


class RenewSessionRequest(_ScopedClaim):
    """Extend a fenced claim on the same scoped session."""

    lease_seconds: _LeaseSeconds


class SaveSessionRequest(_ScopedClaim):
    """Save a JSON snapshot with a claim and compare-and-swap revision."""

    state: FrozenObject
    expected_revision: _Revision | None


class DeleteStoredSessionRequest(_ScopedClaim):
    """Remove a stored revision without deleting a concurrent update."""

    expected_revision: _Revision


class PersistenceABC(ABC):
    """Application-owned store with atomic claims and compare-and-swap writes.

    A durable implementation must atomically validate its lease, fencing token,
    and expected revision with each write. Lease expiry must permit recovery
    after a crashed writer; a session ID alone must never grant authorization.
    """

    @abstractmethod
    async def acquire(self, request: AcquireSessionRequest) -> SessionClaim:
        """Acquire an exclusive, expiring claim or raise a session conflict."""

    @abstractmethod
    async def renew(self, request: RenewSessionRequest) -> None:
        """Extend an active claim, rejecting expired or superseded claims."""

    @abstractmethod
    async def release(self, request: ReleaseSessionRequest) -> None:
        """Release only the caller's claim."""

    @abstractmethod
    async def load(self, scope: SessionScope) -> StoredSession | None:
        """Load an immutable snapshot or return ``None`` if it does not exist."""

    @abstractmethod
    async def save(self, request: SaveSessionRequest) -> StoredSession:
        """Atomically save JSON state if the revision and claim still match."""

    @abstractmethod
    async def delete(self, request: DeleteStoredSessionRequest) -> None:
        """Atomically delete one session if the revision and claim still match."""


class InMemoryPersistence(PersistenceABC):
    """Thread-safe ephemeral persistence for tests and small apps."""

    def __init__(self) -> None:
        self._states: dict[SessionScope, StoredSession] = {}
        self._claims: dict[SessionScope, tuple[SessionClaim, float]] = {}
        self._fences: dict[SessionScope, int] = {}
        self._lock = threading.RLock()

    def _active(self, scope: SessionScope, claim: SessionClaim) -> bool:
        current = self._claims.get(scope)
        return current is not None and current[0] == claim and current[1] > time.monotonic()

    async def acquire(self, request: AcquireSessionRequest) -> SessionClaim:
        scope, owner, lease_seconds = request.scope, request.owner, request.lease_seconds
        with self._lock:
            current = self._claims.get(scope)
            if current is not None and current[1] > time.monotonic():
                raise SessionConflictError("session already has an active writer")
            fence = self._fences.get(scope, 0) + 1
            self._fences[scope] = fence
            claim = SessionClaim(owner=owner, fence=fence)
            self._claims[scope] = (claim, time.monotonic() + lease_seconds)
            return claim

    async def renew(self, request: RenewSessionRequest) -> None:
        scope, claim, lease_seconds = request.scope, request.claim, request.lease_seconds
        with self._lock:
            if not self._active(scope, claim):
                raise SessionConflictError("session claim is expired or superseded")
            self._claims[scope] = (claim, time.monotonic() + lease_seconds)

    async def release(self, request: ReleaseSessionRequest) -> None:
        scope, claim = request.scope, request.claim
        with self._lock:
            current = self._claims.get(scope)
            if current is not None and current[0] == claim:
                del self._claims[scope]

    async def load(self, scope: SessionScope) -> StoredSession | None:
        with self._lock:
            return self._states.get(scope)

    async def save(self, request: SaveSessionRequest) -> StoredSession:
        scope, claim = request.scope, request.claim
        with self._lock:
            if not self._active(scope, claim):
                raise SessionConflictError("session claim is expired or superseded")
            current = self._states.get(scope)
            revision = None if current is None else current.revision
            if request.expected_revision != revision:
                raise SessionConflictError("session revision changed")
            saved = StoredSession(revision=(revision or 0) + 1, state=request.state)
            self._states[scope] = saved
            return saved

    async def delete(self, request: DeleteStoredSessionRequest) -> None:
        scope, claim = request.scope, request.claim
        with self._lock:
            if not self._active(scope, claim):
                raise SessionConflictError("session claim is expired or superseded")
            current = self._states.get(scope)
            if current is None or current.revision != request.expected_revision:
                raise SessionConflictError("session revision changed")
            del self._states[scope]
