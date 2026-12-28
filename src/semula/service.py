"""The service layer: the only code that reads or writes the database (ADR-0005)."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import re
import secrets
import statistics
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from . import canonical
from . import tokens as tok
from .canonical import (
    CanonicalRequest,
    FingerprintConfig,
    embedding_text,
    exact_fingerprint,
    lexical_tokens,
    normalised_fingerprint,
    preview_text,
    redact_request,
    roles_of,
    shape,
)
from .config import Settings
from .conversation import thread
from .db import Database
from .embeddings import Embedder, Indexer, VectorStore, load_embedder
from .errors import SemulaError
from .events import EventBus
from .exchange import FORMAT
from .ids import new_ulid
from .lexical import make_index, similarity
from .oidc import Identity
from .project_settings import FINGERPRINT_FIELDS, OPERATOR_FIELDS, ProjectSettings
from .responses import parse_answer, validate_tool_calls
from .roles import LEVEL as ROLE_LEVEL
from .roles import needs
from .schema import DEFAULT_PROJECT, DEFAULT_WORKSPACE, iso, now_iso
from .schema import alias as A
from .schema import api_token as T
from .schema import audit_log as AU
from .schema import call_log as L
from .schema import candidate as C
from .schema import device_login as DL
from .schema import entry as E
from .schema import entry_revision as R
from .schema import identity as ID
from .schema import image_blob as IB
from .schema import invitation as IV
from .schema import membership as MB
from .schema import pending as Q
from .schema import person as PE
from .schema import person_session as SE
from .schema import project as P
from .schema import signup_code as SC
from .schema import signup_open as SO
from .schema import signup_redemption as SR
from .schema import upstream_usage as UU
from .schema import workspace as WS
from .schema import workspace_usage as U
from .scope import Principal, Scope
from .skeleton import answer_shape
from .upstream import Upstream

log = logging.getLogger("semula.service")

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


SELECTIONS = ("first", "sequence", "cycle")

LEXICAL_POOL = 10  # entries the lexical index proposes before they are scored
MAX_CANDIDATES = 3  # weak matches queued for review per missed request
PRUNE_EVERY = 200  # call-log rows between retention sweeps
CONVERSATION_WINDOW = 500  # how many recent calls are looked at to place one in a conversation
MAX_LEASE = 3600.0  # the longest a claim_next lease may be, in seconds
SETTINGS_TTL = 1.0  # seconds a project's settings are reused between reads

MAX_REVISIONS = 50  # snapshots kept per entry; the oldest are dropped
ENTRY_SORTS = {"hits": "hit_count", "updated": "updated_at", "created": "created_at"}
# Stored answers are JSON written by json.dumps, so an answer that calls a tool holds exactly this
# text. A prose mention of it is escaped (\"tool_calls\": [) and cannot match.
TOOL_CALLS_LIKE = '%"tool_calls": [%'

STATS_OUTCOMES = {
    "hit": "hits",
    "forwarded": "forwarded",
    "miss": "misses",
    "recorded": "recorded",
    "record_timeout": "timed_out",
}
_WINDOW = re.compile(r"(\d+)([mhd])")
MAX_WINDOW_MINUTES = 24 * 60

TIERS = ("exact", "normalised", "alias", "words", "meaning")
# What one tier saw, kept only when test_match asks: tier -> (verdict, score, short reason).
Trace = dict[str, tuple[str, float | None, str]]


@dataclass(frozen=True)
class Match:
    entry_id: str
    tier: str
    stored: dict[str, Any]
    score: float = 1.0


@dataclass(frozen=True)
class Candidate:
    entry_id: str
    score: float
    tier: str = "bm25"


@dataclass(frozen=True)
class MatchResult:
    """A served match, or none plus the weak candidates a human might approve."""

    match: Match | None
    candidates: list[Candidate]
    # The most similar recorded entry whatever its score, to explain a miss. Never served.
    nearest: dict[str, Any] | None = None


# Calls the report counts as misses: no recorded answer was served.
MISS_OUTCOMES = ("miss", "record_timeout", "dry_run")

SIGNUP_CODE_PREFIX = "smla_code_"
INVITATION_DAYS = 7  # an invitation can be accepted for this long, once
IDLE_SESSION_SECONDS = 12 * 3600  # a sign-in ends after twelve idle hours ...
SESSION_SECONDS = 7 * 86400  # ... or seven days, however active
SESSION_TOUCH_EVERY = 60.0  # last-seen is written at most this often
WORKSPACE_GRACE_DAYS = 30  # a deleted workspace can be restored for this long, then it is purged
AUDIT_RETENTION_DAYS = 365  # the audit log is kept this long, then pruned (never edited)
DEVICE_LOGIN_SECONDS = 600  # a CLI sign-in waits ten minutes for a person to approve it
DEVICE_POLL_SECONDS = 5  # how often the CLI asks
DEVICE_LOGINS_WAITING = 2000  # most sign-ins waiting at once, so the table cannot be flooded
DEVICE_TOKEN_DAYS = 90  # a token made by a CLI sign-in expires after this
DEVICE_SCOPE_FOR = {"viewer": "replay", "editor": "record", "admin": "admin"}  # most a role gets
USER_CODE_ALPHABET = "BCDFGHJKMNPQRSTVWXZ23456789"  # no vowels, no 0/O/1/I/L: read aloud, typed


def _user_code() -> str:
    body = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(8))
    return f"{body[:4]}-{body[4:]}"


def _normal_code(code: str) -> str:
    """A code as typed: any case, with or without the hyphen."""
    plain = re.sub(r"[^A-Za-z0-9]", "", code or "").upper()
    return f"{plain[:4]}-{plain[4:]}"


TOKEN_CACHE_TTL = 30.0  # seconds a verified token is trusted without asking the database
TOKEN_TOUCH_EVERY = 60.0  # a token's last-used time is written at most this often


class _TokenState:
    """What every scoped copy of a service shares about tokens: verified ones (by hash) and
    when each token's last use was last written."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cache: dict[str, tuple[float, Principal, str | None]] = {}
        self.touched: dict[str, float] = {}


class Service:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        embedder: Embedder | None = None,
        upstream_transport: Any = None,
    ) -> None:
        self.db = db.for_workspace(DEFAULT_WORKSPACE)
        self.settings = settings
        self.upstream = Upstream(settings, upstream_transport)
        # Held calls waiting on an answer: pending id -> [(their event loop, their event)].
        # Answers arrive on worker threads, so waking a waiter must go through its loop.
        self._waiters: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self._waiters_lock = threading.Lock()
        # What a project follows until it chooses its own mode. Lives in memory: it starts from
        # SEMULA_MODE and PUT /api/v1/mode moves it, but a restart returns to the environment.
        self.workspace_id = DEFAULT_WORKSPACE  # ``for_scope`` binds a copy to another workspace
        # A project-bound token reaches this project and no other (ADR-0010); None is all.
        self.project_limit: str | None = None
        self.acting_as_token = False
        # Who is acting and where from, for the audit log (ADR-0010 section 4).
        self.principal: Principal | None = None
        self.request_id: str | None = None
        self.client: str | None = None
        self._process: dict[str, str] = {"mode": settings.mode}  # shared by every scoped copy
        self._tokens = _TokenState()
        self._bridge: Any = None
        self.lexical = make_index(self.db)
        # Semantic matching is optional: with no embedder none of this loads (ADR-0003).
        if embedder is None and settings.embeddings:
            embedder = load_embedder(
                settings.resolved_model_dir, offline=settings.embeddings_offline
            )
        self.vectors: VectorStore | None = VectorStore(self.db, embedder) if embedder else None
        self.indexer: Indexer | None = (
            Indexer(self.vectors, self._texts_to_embed, DEFAULT_WORKSPACE) if self.vectors else None
        )
        self.events = EventBus()
        self._settings_cache: dict[tuple[str, str], tuple[float, ProjectSettings]] = {}
        self._logged = 0

    # --- mode -----------------------------------------------------------------------
    @property
    def default_mode(self) -> str:
        """What a project follows until it chooses its own mode (one value per process)."""
        return self._process["mode"]

    @default_mode.setter
    def default_mode(self, mode: str) -> None:
        self._process["mode"] = mode

    def for_scope(self, scope: Scope) -> Service:
        """This service bound to ``scope``'s workspace: same database, caches and event bus,
        every query filtered by that workspace. Meaning-based matching is only built for the
        local workspace so far, so another workspace has it switched off."""
        if scope.workspace_id == self.workspace_id:
            return self
        bound = copy.copy(self)
        bound.workspace_id = scope.workspace_id
        principal = scope.principal
        bound.principal = principal
        bound.request_id = scope.request_id
        bound.client = scope.client
        bound.acting_as_token = principal is not None and principal.kind == "token"
        bound.project_limit = principal.project if bound.acting_as_token and principal else None
        bound.db = self.db.for_workspace(scope.workspace_id)
        bound.lexical = self.lexical.bound(bound.db)
        if scope.workspace_id != DEFAULT_WORKSPACE:
            bound.vectors = None
            bound.indexer = None
        return bound

    def _allowed(self, project: str) -> str:
        """404 for a project outside a bound token's own, exactly as if it did not exist."""
        if self.project_limit is not None and project != self.project_limit:
            raise SemulaError(404, "project_not_found", f"No project '{project}'.", param="project")
        return project

    def _narrow(self, project: str | None) -> str | None:
        """The project a listing is about: the one asked for (which must be allowed), else a bound
        token's own, else None for every project."""
        if project:
            return self._allowed(project)
        return self.project_limit

    def _own(self, project_id: str, code: str, what: str) -> None:
        """A row found by id belongs to a project this caller may see, or it is a 404."""
        if self.project_limit is not None and project_id != self.project_limit:
            raise SemulaError(404, code, what)

    def _require_role(self, role: str) -> None:
        """A signed-in person needs at least ``role`` here (ADR-0010 section 3). Local use and
        tokens are not people: they are governed by being local and by their scopes."""
        who = self.principal
        if who is None or who.kind != "person":
            return
        current = who.live_role() if who.live_role else who.role
        if ROLE_LEVEL.get(current or "", 0) < ROLE_LEVEL[role]:
            raise SemulaError(
                403,
                "insufficient_role",
                f"This needs the {role} role"
                + (f"; you are a {current}. " if current else ". ")
                + f"Ask an admin of this workspace for the {role} role.",
                err_type="authentication_error",
            )

    def _not_a_token(self) -> None:
        """Tokens, bound or not, never manage tokens or the operator's settings (ADR-0010)."""
        if self.acting_as_token:
            raise SemulaError(
                403,
                "forbidden",
                "Tokens cannot manage tokens. Sign in as an admin, or use the operator's CLI.",
                err_type="authentication_error",
            )

    def _pk(self, table: sa.Table, slug: str) -> tuple[Any, Any]:
        return (table.c.workspace_id == self.workspace_id, table.c.id == slug)

    def _rk(self, entry_id: str) -> tuple[Any, Any]:
        """Revisions of one entry, within this workspace."""
        return (R.c.workspace_id == self.workspace_id, R.c.entry_id == entry_id)

    # --- API tokens (ADR-0010) ---------------------------------------------------------
    @needs("admin")
    def create_token(
        self,
        name: str,
        scope: str,
        *,
        project: str | None = None,
        expires_at: str | None = None,
        created_by: str | None = None,
    ) -> dict[str, Any]:
        """Mint a token for this workspace. The secret is in the result once and never again."""
        self._not_a_token()
        return self._mint_token(
            name, scope, project=project, expires_at=expires_at, created_by=created_by
        )

    def _mint_token(
        self,
        name: str,
        scope: str,
        *,
        project: str | None = None,
        expires_at: str | None = None,
        created_by: str | None = None,
    ) -> dict[str, Any]:
        label = name.strip()
        if not label or len(label) > 80:
            raise SemulaError(
                422, "invalid_name", "A token needs a name of 1 to 80 characters.", param="name"
            )
        if scope not in tok.SCOPES:
            raise SemulaError(
                422, "invalid_scope", f"scope must be one of {list(tok.SCOPES)}.", param="scope"
            )
        if project is not None:
            self.require_project(project)
        cap = self.settings.quotas.tokens
        if cap is not None:
            active = self.usage()["used"]["tokens"]
            if active >= cap:
                raise self._over("tokens", cap, active)
        secret = tok.generate()
        token_id = new_ulid()
        with self.db.begin() as conn:
            self.db.execute(
                sa.insert(T).values(
                    workspace_id=self.workspace_id,
                    id=token_id,
                    project_id=project,
                    name=label,
                    scope=scope,
                    prefix=tok.display_prefix(secret),
                    token_hash=tok.digest(secret),
                    created_by=created_by,
                    expires_at=expires_at,
                ),
                conn,
            )
            self._audit(
                "token.create", token_id, {"scope": scope, "project": project, "name": label}, conn
            )
        return {**self._token_view(self._token_row(token_id)), "token": secret}

    @needs("admin")
    def list_tokens(self) -> list[dict[str, Any]]:
        self._not_a_token()
        rows = self.db.rows(
            sa.select(T)
            .where(T.c.workspace_id == self.workspace_id)
            .order_by(T.c.created_at, T.c.id)
        )
        return [self._token_view(r) for r in rows]

    @needs("admin")
    def revoke_token(self, token_id: str) -> dict[str, Any]:
        """Stop a token working. In this process the effect is immediate; another replica that
        has the token cached notices within ``TOKEN_CACHE_TTL`` seconds."""
        self._not_a_token()
        self._token_row(token_id)
        with self.db.begin() as conn:
            self.db.execute(
                sa.update(T)
                .where(*self._pk(T, token_id), T.c.revoked_at.is_(None))
                .values(revoked_at=now_iso()),
                conn,
            )
            self._audit("token.revoke", token_id, conn=conn)
        self._forget_token(token_id)
        return self._token_view(self._token_row(token_id))

    @needs("admin")
    def rotate_token(self, token_id: str, grace_seconds: float = 86400.0) -> dict[str, Any]:
        """Mint a successor with the same name, scope and project, and let the old token keep
        working for ``grace_seconds`` so deployed configuration can be swapped without an outage."""
        self._not_a_token()
        old = self._token_row(token_id)
        successor = self.create_token(
            old["name"],
            old["scope"],
            project=old["project_id"],
            expires_at=old["expires_at"],
            created_by=old["created_by"],
        )
        ends = iso(datetime.now(UTC) + timedelta(seconds=max(0.0, grace_seconds)))
        with self.db.begin() as conn:
            if old["expires_at"] is None or old["expires_at"] > ends:
                self.db.execute(
                    sa.update(T).where(*self._pk(T, token_id)).values(expires_at=ends), conn
                )
            self._audit("token.rotate", token_id, {"successor": successor["id"]}, conn)
        self._forget_token(token_id)
        return successor

    def cached_principal(self, secret: str) -> Principal | None:
        """The principal for a token verified within ``TOKEN_CACHE_TTL`` seconds, or None. It
        reads memory only and never blocks, so the auth middleware can ask it on the event loop
        and leave the thread pool for requests that need the database (SEM-121)."""
        if not tok.looks_like_a_token(secret):
            return None
        with self._tokens.lock:
            cached = self._tokens.cache.get(tok.digest(secret))
        if cached and cached[0] > time.monotonic() and (cached[2] is None or cached[2] > now_iso()):
            return cached[1]
        return None

    def authenticate_token(self, secret: str, client: str | None = None) -> Principal | None:
        """The principal a token stands for, or None. This is how a request finds its workspace,
        so it is not scoped to one; a verified token is trusted for ``TOKEN_CACHE_TTL`` seconds."""
        if not tok.looks_like_a_token(secret):
            return None
        digest = tok.digest(secret)
        now = time.monotonic()
        if (cached := self.cached_principal(secret)) is not None:
            return cached
        row = self.db.for_workspace(None).one(
            sa.select(
                T,
                WS.c.deleted_at.label("workspace_deleted_at"),
                WS.c.suspended_at.label("workspace_suspended_at"),
            )
            .select_from(T.join(WS, WS.c.id == T.c.workspace_id))
            .where(T.c.token_hash == digest)
        )
        if (
            row is None
            or row["workspace_deleted_at"] is not None
            or row["revoked_at"] is not None
            or (row["expires_at"] is not None and row["expires_at"] <= now_iso())
        ):
            with self._tokens.lock:
                self._tokens.cache.pop(digest, None)
            return None
        if row["workspace_suspended_at"] is not None:
            with self._tokens.lock:
                self._tokens.cache.pop(digest, None)
            raise self._suspended()
        principal = Principal(
            kind="token",
            id=row["id"],
            workspace_id=row["workspace_id"],
            scope=row["scope"],
            project=row["project_id"],
            name=row["name"],
        )
        with self._tokens.lock:
            self._tokens.cache[digest] = (now + TOKEN_CACHE_TTL, principal, row["expires_at"])
            due = now - self._tokens.touched.get(row["id"], -TOKEN_TOUCH_EVERY) >= TOKEN_TOUCH_EVERY
            if due:
                self._tokens.touched[row["id"]] = now
        if due:
            self.db.for_workspace(None).execute(
                sa.update(T)
                .where(T.c.workspace_id == row["workspace_id"], T.c.id == row["id"])
                .values(last_used_at=now_iso(), last_used_from=tok.coarse_address(client))
            )
        return principal

    def _token_row(self, token_id: str) -> Any:
        row = self.db.one(sa.select(T).where(*self._pk(T, token_id)))
        if not row:
            raise SemulaError(404, "token_not_found", f"No token {token_id}.")
        return row

    def _forget_token(self, token_id: str) -> None:
        with self._tokens.lock:
            for digest, (_, principal, _) in list(self._tokens.cache.items()):
                if principal.id == token_id:
                    del self._tokens.cache[digest]

    @staticmethod
    def _token_view(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "scope": row["scope"],
            "project": row["project_id"],
            "prefix": row["prefix"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "revoked_at": row["revoked_at"],
            "last_used_at": row["last_used_at"],
            "last_used_from": row["last_used_from"],
        }

    # --- quotas (ADR-0011 section 6) -------------------------------------------------------
    def _ensure_usage(self, conn: Connection) -> None:
        values = {"workspace_id": self.workspace_id, "projects": 0, "entries": 0, "bytes": 0}
        if self.db.dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt: Any = pg_insert(U).values(**values).on_conflict_do_nothing()
        else:
            from sqlalchemy.dialects.sqlite import insert as lite_insert

            stmt = lite_insert(U).values(**values).on_conflict_do_nothing()
        self.db.execute(stmt, conn)

    def _reserve(
        self, conn: Connection, *, projects: int = 0, entries: int = 0, size: int = 0
    ) -> None:
        """Add to this workspace's counters inside the write's own transaction, refusing the
        write (and so rolling it back) if a limit would be crossed. One guarded UPDATE, so
        concurrent writers cannot both slip past a limit; it never runs on a replay hit."""
        limits = self.settings.quotas
        deltas = {"projects": projects, "entries": entries, "bytes": size}
        caps = {"projects": limits.projects, "entries": limits.entries, "bytes": limits.bytes}
        values: dict[str, Any] = {}
        guards: list[Any] = []
        for name, delta in deltas.items():
            if not delta:
                continue
            grown = U.c[name] + delta
            values[name] = sa.case((grown < 0, 0), else_=grown)
            if delta > 0 and caps[name] is not None:
                guards.append(grown <= caps[name])
        if not values:
            return
        self._ensure_usage(conn)
        done = self.db.execute(
            sa.update(U).where(U.c.workspace_id == self.workspace_id, *guards).values(**values),
            conn,
        )
        if done:
            return
        row = self.db.one(sa.select(U).where(U.c.workspace_id == self.workspace_id), conn)
        for name, delta in deltas.items():
            cap = caps[name]
            if delta > 0 and cap is not None and row and row[name] + delta > cap:
                raise self._over("projects" if name == "projects" else name, cap, int(row[name]))
        raise RuntimeError("a quota update matched no row")  # pragma: no cover

    @staticmethod
    def _over(name: str, limit: int, used: int, status: int = 403) -> SemulaError:
        what = {"bytes": "stored bytes"}.get(name, name.replace("_", " "))
        code = "quota_exceeded" if status == 403 else "too_many_parked"
        return SemulaError(
            status,
            code,
            f"This workspace has reached its limit of {limit} {what}.",
            extra={"quota": {"name": name, "limit": limit, "used": used}},
        )

    @staticmethod
    def _entry_size(canonical_request: str, responses: str) -> int:
        return len(canonical_request) + len(responses)

    @needs("viewer")
    def usage(self) -> dict[str, Any]:
        """What this workspace holds against what it may: counters kept as writes happen, plus
        the live number of parked calls and active tokens. Whole-workspace figures, so not for a
        token bound to one project."""
        if self.project_limit is not None:
            raise SemulaError(
                403,
                "forbidden",
                "A token bound to a project cannot see the workspace's usage.",
                err_type="authentication_error",
            )
        row = self.db.one(sa.select(U).where(U.c.workspace_id == self.workspace_id))
        parked = self.db.one(
            sa.select(sa.func.count().label("n")).where(
                Q.c.workspace_id == self.workspace_id, Q.c.status == "pending"
            )
        )
        now = now_iso()
        live = self.db.one(
            sa.select(sa.func.count().label("n")).where(
                T.c.workspace_id == self.workspace_id,
                T.c.revoked_at.is_(None),
                sa.or_(T.c.expires_at.is_(None), T.c.expires_at > now),
            )
        )
        q = self.settings.quotas
        return {
            "used": {
                "projects": int(row["projects"]) if row else 0,
                "entries": int(row["entries"]) if row else 0,
                "bytes": int(row["bytes"]) if row else 0,
                "parked": int(parked["n"]) if parked else 0,
                "tokens": int(live["n"]) if live else 0,
            },
            "limits": {
                "projects": q.projects,
                "entries": q.entries,
                "bytes": q.bytes,
                "parked_per_project": q.parked_per_project,
                "parked_per_workspace": q.parked_per_workspace,
                "tokens": q.tokens,
                "members": q.members,
            },
        }

    @needs("admin")
    def recount_usage(self) -> dict[str, int]:
        """Rebuild the counters from what is stored (if they ever drift) and return them."""
        self._not_a_token()
        with self.db.begin() as conn:
            self._ensure_usage(conn)
            projects = self.db.one(
                sa.select(sa.func.count().label("n")).where(P.c.workspace_id == self.workspace_id),
                conn,
            )
            entries = self.db.one(
                sa.select(
                    sa.func.count().label("n"),
                    sa.func.coalesce(
                        sa.func.sum(
                            sa.func.length(E.c.canonical_request) + sa.func.length(E.c.responses)
                        ),
                        0,
                    ).label("size"),
                ).where(E.c.workspace_id == self.workspace_id),
                conn,
            )
            self.db.execute(
                sa.update(U)
                .where(U.c.workspace_id == self.workspace_id)
                .values(
                    projects=projects["n"] if projects else 0,
                    entries=entries["n"] if entries else 0,
                    bytes=int(entries["size"]) if entries else 0,
                ),
                conn,
            )
        used: dict[str, int] = self.usage()["used"]
        return used

    # --- audit log (ADR-0010 section 4) ---------------------------------------------------
    def _audit(
        self,
        action: str,
        target: str | None = None,
        detail: dict[str, Any] | None = None,
        conn: Connection | None = None,
    ) -> None:
        """Record who did ``action`` to ``target``, in ``conn``'s transaction when there is one.
        ``detail`` is for counts and key names only: never a prompt, an answer or a secret."""
        who = self.principal
        self.db.execute(
            sa.insert(AU).values(
                workspace_id=self.workspace_id,
                principal_kind=who.kind if who else "local",
                principal_id=who.id if who else "local",
                action=action,
                target=target,
                detail=json.dumps(detail, sort_keys=True) if detail else None,
                request_id=self.request_id,
                client=self.client,
            ),
            conn,
        )

    @needs("admin")
    def list_audit(
        self, limit: int = 50, before_id: int | None = None, action: str | None = None
    ) -> list[dict[str, Any]]:
        """This workspace's audit log, newest first. For people and the operator, not tokens."""
        self._not_a_token()
        conditions = [AU.c.workspace_id == self.workspace_id]
        if before_id is not None:
            conditions.append(AU.c.id < before_id)
        if action:
            conditions.append(AU.c.action == action)
        rows = self.db.rows(
            sa.select(AU).where(*conditions).order_by(AU.c.id.desc()).limit(max(1, min(limit, 500)))
        )
        return [
            {
                "id": r["id"],
                "ts": r["ts"],
                "principal_kind": r["principal_kind"],
                "principal_id": r["principal_id"],
                "action": r["action"],
                "target": r["target"],
                "detail": json.loads(r["detail"]) if r["detail"] else None,
                "request_id": r["request_id"],
                "client": r["client"],
            }
            for r in rows
        ]

    def prune_audit(self) -> int:
        """Delete this workspace's audit rows past the retention (the only way a row leaves)."""
        cutoff = iso(datetime.now(UTC) - timedelta(days=AUDIT_RETENTION_DAYS))
        return self.db.execute(
            sa.delete(AU).where(AU.c.workspace_id == self.workspace_id, AU.c.ts < cutoff)
        )

    def create_workspace(self, workspace_id: str, name: str | None = None) -> None:
        """Add a workspace (a tenant). Local use has only ``default``; this is for hosting."""
        if self.db.one(sa.select(WS.c.id).where(WS.c.id == workspace_id)):
            raise SemulaError(409, "workspace_exists", f"Workspace '{workspace_id}' exists.")
        with self.db.begin() as conn:
            self._create_workspace(conn, workspace_id, name)

    def _create_workspace(self, conn: Connection, workspace_id: str, name: str | None) -> None:
        """A workspace starts with the project calls fall back to."""
        self.db.execute(sa.insert(WS).values(id=workspace_id, name=name or workspace_id), conn)
        self.db.for_workspace(workspace_id).execute(
            sa.insert(P).values(workspace_id=workspace_id, id=DEFAULT_PROJECT, name="Default"),
            conn,
        )
        fresh = self.for_scope(Scope(workspace_id, self.principal, self.request_id, self.client))
        fresh._reserve(conn, projects=1)  # the default project
        fresh._audit("workspace.create", workspace_id, conn=conn)

    # --- signing up with an invite code (SEM-117) ----------------------------------------------
    def _operator_only(self) -> None:
        if self.principal is not None:
            raise SemulaError(
                403, "forbidden", "Only the operator does this.",
                err_type="authentication_error",
            )  # fmt: skip

    def create_signup_code(self, uses: int = 1, days: int = 14, note: str = "") -> dict[str, Any]:
        """An invite code for signing up. The code is in the result once; only its hash is kept.
        It works for ``uses`` people, each once, for ``days``."""
        self._operator_only()
        if not 1 <= uses <= 10_000:
            raise SemulaError(422, "invalid_uses", "uses is 1 to 10000.", param="uses")
        if not 1 <= days <= 365:
            raise SemulaError(422, "invalid_days", "days is 1 to 365.", param="days")
        note = note.strip()
        if len(note) > 200:
            raise SemulaError(
                422, "invalid_note", "A note is at most 200 characters.", param="note"
            )
        secret = SIGNUP_CODE_PREFIX + secrets.token_urlsafe(24)
        code_id = new_ulid()
        expires = iso(self._now() + timedelta(days=days))
        self.db.for_workspace(None).execute(
            sa.insert(SC).values(
                id=code_id,
                token_hash=tok.digest(secret),
                note=note,
                max_uses=uses,
                uses=0,
                expires_at=expires,
            )  # fmt: skip
        )
        return {"id": code_id, "code": secret, "uses": uses, "note": note, "expires_at": expires}

    def list_signup_codes(self) -> list[dict[str, Any]]:
        self._operator_only()
        now = iso(self._now())
        rows = self.db.for_workspace(None).rows(
            sa.select(SC).order_by(SC.c.created_at.desc(), SC.c.id)
        )
        return [
            {
                "id": r["id"],
                "note": r["note"],
                "uses": r["max_uses"],
                "used": r["uses"],
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
                "revoked": r["revoked_at"] is not None,
                "open": r["revoked_at"] is None
                and r["expires_at"] > now
                and r["uses"] < r["max_uses"],
            }  # fmt: skip
            for r in rows
        ]

    def revoke_signup_code(self, code_id: str) -> None:
        self._operator_only()
        db = self.db.for_workspace(None)
        if not db.one(sa.select(SC.c.id).where(SC.c.id == code_id)):
            raise SemulaError(404, "signup_code_not_found", f"No signup code {code_id}.")
        db.execute(
            sa.update(SC)
            .where(SC.c.id == code_id, SC.c.revoked_at.is_(None))
            .values(revoked_at=now_iso())
        )

    def redeem_signup_code(self, secret: str, person_id: str) -> dict[str, Any]:
        """Spend one use of a code to get a workspace of one's own, as its admin. A code that
        does not work says so in one way whatever is wrong with it (unknown, expired, revoked,
        used up), so it cannot be used to find out which codes exist. A person redeems once."""
        invalid = SemulaError(404, "signup_code_invalid", "That code is not valid any more.")
        secret = (secret or "").strip()
        if not secret:
            raise invalid
        db = self.db.for_workspace(None)
        who = db.one(sa.select(PE.c.name, PE.c.email).where(PE.c.id == person_id))
        if who is None:
            raise invalid
        label = (who["name"] or who["email"].split("@")[0]).strip()[:60]
        workspace_id = "w-" + secrets.token_hex(5)
        try:
            with self.db.begin() as conn:
                # A write first: SQLite fails at once when a transaction that has read tries to
                # write behind another writer, but a write that starts the transaction waits.
                claimed = db.execute(
                    sa.update(SC)
                    .where(
                        SC.c.token_hash == tok.digest(secret),
                        SC.c.uses < SC.c.max_uses,
                        SC.c.revoked_at.is_(None),
                        SC.c.expires_at > iso(self._now()),
                    )
                    .values(uses=SC.c.uses + 1),
                    conn,
                )
                if claimed != 1:  # unknown, expired, revoked, or the last use went to someone else
                    raise invalid
                row = db.one(sa.select(SC.c.id).where(SC.c.token_hash == tok.digest(secret)), conn)
                if row is None or db.one(
                    sa.select(SR.c.person_id).where(SR.c.person_id == person_id), conn
                ):
                    raise SemulaError(  # rolls the use back: this person had their turn already
                        409, "already_signed_up", "You already have a workspace from a code."
                    )
                self._create_workspace(conn, workspace_id, f"{label}'s workspace")
                db.execute(
                    sa.insert(MB).values(
                        workspace_id=workspace_id, person_id=person_id, role="admin"
                    ),
                    conn,
                )
                db.execute(
                    sa.insert(SR).values(
                        person_id=person_id, code_id=row["id"], granted_workspace=workspace_id
                    ),
                    conn,
                )
                acting = Principal("person", person_id, workspace_id, role="admin", name=label)
                self.for_scope(Scope(workspace_id, acting, self.request_id, self.client))._audit(
                    "signup.redeem", row["id"], {"person": person_id}, conn
                )
        except sa.exc.IntegrityError as exc:  # the same person, redeeming twice at once
            raise SemulaError(
                409, "already_signed_up", "You already have a workspace from a code."
            ) from exc
        return {"workspace_id": workspace_id, "workspace": f"{label}'s workspace"}

    # --- open signup (SEM-123) -----------------------------------------------------------------
    def signup_open(self, person_id: str, address: str | None) -> dict[str, Any]:
        """With ``SEMULA_SIGNUP=open``, give a signed-in person a workspace of their own, as its
        admin, with no code. Their email was verified by the provider to sign in at all. Each
        person does this once, one network may do it ``signup_per_address`` times a day and the
        server ``signup_per_day`` times; counted in the database, so a restart resets nothing."""
        from .ratelimit import address_key

        self._operator_only()
        if self.settings.signup != "open":
            raise SemulaError(
                403, "signup_closed", "Signing up needs an invite code.",
                err_type="authentication_error",
            )  # fmt: skip
        db = self.db.for_workspace(None)
        who = db.one(sa.select(PE.c.name, PE.c.email).where(PE.c.id == person_id))
        if who is None:
            raise SemulaError(404, "person_not_found", "No such person.")
        if self.suspended_workspaces_of(person_id):
            raise SemulaError(  # a suspended workspace is not a reason to start over
                403, "workspace_suspended",
                "A workspace of yours is suspended, so a new one cannot be made. "
                "Contact the operator.",
                err_type="authentication_error",
            )  # fmt: skip
        label = (who["name"] or who["email"].split("@")[0]).strip()[:60]
        workspace_id = "w-" + secrets.token_hex(5)
        where = address_key(address) if address else "unknown"
        now = self._now()
        since = iso(now - timedelta(days=1))

        def made(*conditions: Any, conn: Connection) -> int:
            row = db.one(sa.select(sa.func.count()).select_from(SO).where(*conditions), conn)
            return int(next(iter(row.values()))) if row else 0

        try:
            with self.db.begin() as conn:
                # a write first, so two sign-ups at once cannot both slip under a limit on SQLite
                db.execute(
                    sa.insert(SO).values(
                        person_id=person_id,
                        address=where,
                        granted_workspace=workspace_id,
                        created_at=iso(now),
                    ),
                    conn,
                )
                cap = self.settings.signup_per_address
                if (
                    cap is not None
                    and made(SO.c.address == where, SO.c.created_at > since, conn=conn) > cap
                ):
                    raise SemulaError(
                        429, "signup_limit",
                        "Too many workspaces were made from your network today. "
                        "Try again tomorrow.",
                    )  # fmt: skip
                cap = self.settings.signup_per_day
                if cap is not None and made(SO.c.created_at > since, conn=conn) > cap:
                    raise SemulaError(
                        429, "signup_limit",
                        "New workspaces are paused for today because so many were made. "
                        "Try again tomorrow.",
                    )  # fmt: skip
                self._create_workspace(conn, workspace_id, f"{label}'s workspace")
                db.execute(
                    sa.insert(MB).values(
                        workspace_id=workspace_id, person_id=person_id, role="admin"
                    ),
                    conn,
                )
                acting = Principal("person", person_id, workspace_id, role="admin", name=label)
                self.for_scope(Scope(workspace_id, acting, self.request_id, self.client))._audit(
                    "signup.open", workspace_id, {"person": person_id}, conn
                )
        except sa.exc.IntegrityError as exc:  # the same person, twice
            raise SemulaError(
                409, "already_signed_up", "You already have a workspace of your own."
            ) from exc
        return {"workspace_id": workspace_id, "workspace": f"{label}'s workspace"}

    # --- signing the CLI in by approval in a browser (SEM-118) ---------------------------------
    def device_start(
        self, scope: str = "record", project: str | None = None, name: str = "semula CLI"
    ) -> dict[str, Any]:
        """A CLI asks to be signed in. It gets a secret ``device_code`` to poll with and a short
        ``user_code`` for the person to check; nothing is granted until a signed-in person
        approves it. The most it can earn is ``scope`` (cut down to that person's role)."""
        self._operator_only()
        if scope not in tok.SCOPES:
            raise SemulaError(
                422, "invalid_scope", f"scope must be one of {list(tok.SCOPES)}.", param="scope"
            )
        if project is not None and not SLUG.fullmatch(project):
            raise SemulaError(
                422, "invalid_project", "That is not a project name.", param="project"
            )
        label = (name or "").strip()
        if not label or len(label) > 80:
            raise SemulaError(422, "invalid_name", "A name is 1 to 80 characters.", param="name")
        db = self.db.for_workspace(None)
        now = self._now()
        db.execute(sa.delete(DL).where(DL.c.expires_at <= iso(now)))  # nobody can use these now
        waiting = db.one(sa.select(sa.func.count()).select_from(DL))
        if waiting is not None and int(next(iter(waiting.values()))) >= DEVICE_LOGINS_WAITING:
            raise SemulaError(
                429, "too_many_logins", "Too many sign-ins are waiting. Try again in a few minutes."
            )
        device_code = secrets.token_urlsafe(32)
        for _ in range(5):
            user_code = _user_code()
            try:
                db.execute(
                    sa.insert(DL).values(
                        id=new_ulid(),
                        user_code=user_code,
                        device_hash=tok.digest(device_code),
                        scope=scope,
                        project=project,
                        name=label,
                        expires_at=iso(now + timedelta(seconds=DEVICE_LOGIN_SECONDS)),
                    )
                )
                break
            except IntegrityError:  # the same short code twice: draw another
                continue
        else:
            raise SemulaError(503, "try_again", "Could not make a code. Try again.")
        return {
            "device_code": device_code,
            "user_code": user_code,
            "expires_in": DEVICE_LOGIN_SECONDS,
            "interval": DEVICE_POLL_SECONDS,
        }

    def _open_device_login(self, user_code: str, conn: Connection | None = None) -> Any:
        row = self.db.for_workspace(None).one(
            sa.select(DL).where(
                DL.c.user_code == _normal_code(user_code),
                DL.c.decided_at.is_(None),
                DL.c.expires_at > iso(self._now()),
            ),
            conn,
        )
        if row is None:
            raise SemulaError(404, "device_code_invalid", "That code is not valid any more.")
        return row

    def device_preview(self, user_code: str) -> dict[str, Any]:
        """What a code is asking for, for the page a person approves it on."""
        row = self._open_device_login(user_code)
        return {
            "user_code": row["user_code"],
            "scope": row["scope"],
            "project": row["project"],
            "name": row["name"],
        }

    def device_decide(
        self, user_code: str, person_id: str, workspace_id: str, approve: bool
    ) -> dict[str, Any]:
        """A signed-in person approves or denies a code, for the workspace they are in. Each code
        is decided once. The token is never more than the person may do themselves."""
        row = self._open_device_login(user_code)
        role = self.membership_of(person_id, workspace_id)
        if role is None:
            raise SemulaError(
                403, "not_a_member", "You do not belong to a workspace to sign in to.",
                err_type="authentication_error",
            )  # fmt: skip
        granted = min(row["scope"], DEVICE_SCOPE_FOR[role], key=lambda s: tok.LEVEL[s])
        if approve and row["project"] is not None:
            self.for_scope(Scope(workspace_id)).require_project(row["project"])
        claimed = self.db.for_workspace(None).execute(
            sa.update(DL)
            .where(
                DL.c.id == row["id"],
                DL.c.decided_at.is_(None),
                DL.c.expires_at > iso(self._now()),
            )
            .values(
                decided_at=now_iso(),
                approved=approve,
                person_id=person_id,
                workspace_id=workspace_id,
                granted_scope=granted,
            )
        )
        if claimed != 1:  # someone else decided it first
            raise SemulaError(404, "device_code_invalid", "That code is not valid any more.")
        return {"approved": approve, "scope": granted, "workspace_id": workspace_id}

    def device_poll(self, device_code: str) -> dict[str, Any]:
        """The CLI asks whether it was approved. Approved, it gets its token here, once: the
        secret is made now and never stored. A code that is unknown, expired or collected is
        refused in one way."""
        invalid = SemulaError(400, "device_code_invalid", "That sign-in is not valid any more.")
        if not device_code:
            raise invalid
        db = self.db.for_workspace(None)
        row = db.one(
            sa.select(DL).where(
                DL.c.device_hash == tok.digest(device_code),
                DL.c.expires_at > iso(self._now()),
                DL.c.collected_at.is_(None),
            )
        )
        if row is None:
            raise invalid
        if row["decided_at"] is None:
            return {"status": "pending"}
        if not row["approved"]:
            return {"status": "denied"}
        taken = db.execute(  # a write first, so two polls cannot both collect the token
            sa.update(DL)
            .where(DL.c.id == row["id"], DL.c.collected_at.is_(None))
            .values(collected_at=now_iso())
        )
        role = self.membership_of(row["person_id"], row["workspace_id"])
        if taken != 1 or role is None:
            raise invalid
        who = db.one(sa.select(PE.c.name, PE.c.email).where(PE.c.id == row["person_id"]))
        acting = Principal(
            "person", row["person_id"], row["workspace_id"], role=role,
            name=(who["name"] or who["email"]) if who else "",
        )  # fmt: skip
        mine = self.for_scope(Scope(row["workspace_id"], acting, self.request_id, self.client))
        made = mine._mint_token(
            row["name"],
            row["granted_scope"],
            project=row["project"],
            expires_at=iso(self._now() + timedelta(days=DEVICE_TOKEN_DAYS)),
            created_by=row["person_id"],
        )
        return {
            "status": "approved",
            "token": made["token"],
            "token_id": made["id"],
            "workspace_id": row["workspace_id"],
            "scope": made["scope"],
            "project": made["project"],
            "expires_at": made["expires_at"],
        }

    def whoami(self) -> dict[str, Any]:
        """What the credential making this call is: a token's name, scope and project."""
        if self.acting_as_token and self.principal is not None:
            row = self._token_row(self.principal.id)
            return {**self._token_view(row), "kind": "token", "workspace_id": self.workspace_id}
        kind = self.principal.kind if self.principal is not None else "local"
        return {"kind": kind, "workspace_id": self.workspace_id}

    def logout(self) -> dict[str, Any]:
        """A token ends itself (``semula logout``)."""
        if not self.acting_as_token or self.principal is None:
            raise SemulaError(400, "not_a_token", "Only an API token can log itself out.")
        token_id = self.principal.id
        with self.db.begin() as conn:
            ended = self.db.execute(
                sa.update(T)
                .where(*self._pk(T, token_id), T.c.revoked_at.is_(None))
                .values(revoked_at=now_iso()),
                conn,
            )
            if ended != 1:
                raise SemulaError(
                    401, "invalid_api_key", "That token is not valid any more.",
                    err_type="authentication_error",
                )  # fmt: skip
            self._audit("token.revoke", token_id, {"by": "itself"}, conn)
        self._forget_token(token_id)
        return {"revoked": token_id}

    # --- members and invitations (ADR-0010 section 3) ----------------------------------------
    @needs("admin")
    def list_members(self) -> list[dict[str, Any]]:
        self._not_a_token()
        rows = self.db.for_workspace(None).rows(
            sa.select(MB, PE.c.email, PE.c.name)
            .select_from(MB.join(PE, PE.c.id == MB.c.person_id))
            .where(MB.c.workspace_id == self.workspace_id)
            .order_by(MB.c.created_at, MB.c.person_id)
        )
        return [
            {
                "person_id": r["person_id"],
                "email": r["email"],
                "name": r["name"],
                "role": r["role"],
                "since": r["created_at"],
            }
            for r in rows
        ]

    def _admins(self, conn: Connection | None = None) -> set[str]:
        rows = self.db.for_workspace(None).rows(
            sa.select(MB.c.person_id).where(
                MB.c.workspace_id == self.workspace_id, MB.c.role == "admin"
            ),
            conn,
        )
        return {r["person_id"] for r in rows}

    @needs("admin")
    def set_member_role(self, person_id: str, role: str) -> dict[str, Any]:
        """Change someone's role. The last admin cannot be demoted."""
        self._not_a_token()
        if role not in ROLE_LEVEL:
            raise SemulaError(
                422, "invalid_role", f"role must be one of {list(ROLE_LEVEL)}.", param="role"
            )
        db = self.db.for_workspace(None)
        with db.begin() as conn:
            current = db.one(
                sa.select(MB.c.role).where(
                    MB.c.workspace_id == self.workspace_id, MB.c.person_id == person_id
                ),
                conn,
            )
            if current is None:
                raise SemulaError(404, "member_not_found", f"No member {person_id}.")
            if current["role"] == "admin" and role != "admin" and self._admins(conn) == {person_id}:
                raise SemulaError(
                    409,
                    "last_admin",
                    "The last admin cannot be demoted. Make someone else an admin first.",
                )
            db.execute(
                sa.update(MB)
                .where(MB.c.workspace_id == self.workspace_id, MB.c.person_id == person_id)
                .values(role=role),
                conn,
            )
            self._audit("member.role", person_id, {"role": role, "was": current["role"]}, conn)
        return {"person_id": person_id, "role": role}

    @needs("admin")
    def remove_member(self, person_id: str) -> None:
        """Take someone out of the workspace and end the sessions they have here. The last admin
        cannot leave."""
        self._not_a_token()
        db = self.db.for_workspace(None)
        with db.begin() as conn:
            current = db.one(
                sa.select(MB.c.role).where(
                    MB.c.workspace_id == self.workspace_id, MB.c.person_id == person_id
                ),
                conn,
            )
            if current is None:
                raise SemulaError(404, "member_not_found", f"No member {person_id}.")
            if current["role"] == "admin" and self._admins(conn) == {person_id}:
                raise SemulaError(
                    409,
                    "last_admin",
                    "The last admin cannot leave. Make someone else an admin first.",
                )
            db.execute(
                sa.delete(MB).where(
                    MB.c.workspace_id == self.workspace_id, MB.c.person_id == person_id
                ),
                conn,
            )
            db.execute(
                sa.update(SE)
                .where(SE.c.person_id == person_id, SE.c.active_workspace == self.workspace_id)
                .values(active_workspace=None),
                conn,
            )
            self._audit("member.remove", person_id, {"was": current["role"]}, conn)

    @needs("admin")
    def create_invitation(self, email: str, role: str) -> dict[str, Any]:
        """Invite someone by email. The link's token is in the result once. It works once, for
        seven days, for a signed-in person whose verified email is this one."""
        self._not_a_token()
        address = email.strip().lower()
        if "@" not in address or len(address) > 254:
            raise SemulaError(422, "invalid_email", "That is not an email address.", param="email")
        if role not in ROLE_LEVEL:
            raise SemulaError(
                422, "invalid_role", f"role must be one of {list(ROLE_LEVEL)}.", param="role"
            )
        cap = self.settings.quotas.members
        if cap is not None:
            held = len(self.list_members()) + sum(
                1 for i in self.list_invitations() if i["status"] == "open"
            )
            if held >= cap:
                raise self._over("members", cap, held)
        secret = "smla_inv_" + secrets.token_urlsafe(24)
        invitation_id = new_ulid()
        by = self.principal.id if self.principal and self.principal.kind == "person" else None
        with self.db.for_workspace(None).begin() as conn:
            self.db.for_workspace(None).execute(
                sa.insert(IV).values(
                    workspace_id=self.workspace_id,
                    id=invitation_id,
                    email=address,
                    role=role,
                    token_hash=tok.digest(secret),
                    invited_by=by,
                    expires_at=iso(self._now() + timedelta(days=INVITATION_DAYS)),
                ),
                conn,
            )
            self._audit("invitation.create", invitation_id, {"role": role}, conn)
        row = self._invitation_row(invitation_id)
        return {**self._invitation_view(row), "token": secret}

    @needs("admin")
    def list_invitations(self) -> list[dict[str, Any]]:
        self._not_a_token()
        rows = self.db.for_workspace(None).rows(
            sa.select(IV)
            .where(IV.c.workspace_id == self.workspace_id)
            .order_by(IV.c.created_at.desc(), IV.c.id)
        )
        return [self._invitation_view(r) for r in rows]

    @needs("admin")
    def revoke_invitation(self, invitation_id: str) -> dict[str, Any]:
        self._not_a_token()
        row = self._invitation_row(invitation_id)
        with self.db.for_workspace(None).begin() as conn:
            self.db.for_workspace(None).execute(
                sa.update(IV)
                .where(
                    IV.c.workspace_id == self.workspace_id,
                    IV.c.id == invitation_id,
                    IV.c.accepted_at.is_(None),
                    IV.c.revoked_at.is_(None),
                )
                .values(revoked_at=now_iso()),
                conn,
            )
            self._audit("invitation.revoke", invitation_id, {"role": row["role"]}, conn)
        return self._invitation_view(self._invitation_row(invitation_id))

    def _invitation_row(self, invitation_id: str) -> Any:
        row = self.db.for_workspace(None).one(
            sa.select(IV).where(IV.c.workspace_id == self.workspace_id, IV.c.id == invitation_id)
        )
        if not row:
            raise SemulaError(404, "invitation_not_found", f"No invitation {invitation_id}.")
        return row

    def _invitation_view(self, row: Any) -> dict[str, Any]:
        if row["accepted_at"]:
            status = "accepted"
        elif row["revoked_at"]:
            status = "revoked"
        elif row["expires_at"] <= iso(self._now()):
            status = "expired"
        else:
            status = "open"
        return {
            "id": row["id"],
            "email": row["email"],
            "role": row["role"],
            "status": status,
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "accepted_at": row["accepted_at"],
        }

    def _open_invitation(self, secret: str) -> Any:
        """The open invitation a token belongs to, or a 404 that says nothing about why (unknown,
        used, revoked, expired and in a deleted workspace all look the same)."""
        row = self.db.for_workspace(None).one(
            sa.select(IV, WS.c.name.label("workspace_name"), WS.c.deleted_at, WS.c.suspended_at)
            .select_from(IV.join(WS, WS.c.id == IV.c.workspace_id))
            .where(IV.c.token_hash == tok.digest(secret))
        )
        if (
            row is None
            or row["accepted_at"]
            or row["revoked_at"]
            or row["expires_at"] <= iso(self._now())
            or row["deleted_at"]
            or row["suspended_at"]
        ):
            raise SemulaError(404, "invitation_invalid", "This invitation is not valid any more.")
        return row

    def invitation_preview(self, secret: str) -> dict[str, Any]:
        """What the accept page says before anyone accepts: which workspace, which role."""
        row = self._open_invitation(secret)
        return {
            "workspace_id": row["workspace_id"],
            "workspace": row["workspace_name"],
            "email": row["email"],
            "role": row["role"],
        }

    def accept_invitation(self, secret: str, person_id: str) -> dict[str, Any]:
        """Join a workspace by invitation. The person must be signed in with a **verified** email
        that is the one invited; the invitation is then spent. It is never a way to sign in."""
        row = self._open_invitation(secret)
        db = self.db.for_workspace(None)
        emails = {
            r["email"].lower()
            for r in db.rows(sa.select(ID.c.email).where(ID.c.person_id == person_id))
        }
        if row["email"] not in emails:
            raise SemulaError(
                403,
                "invitation_email_mismatch",
                "This invitation is for a different email address than the one you signed in with.",
            )
        ws = self.for_scope(Scope(row["workspace_id"], None, self.request_id, self.client))
        with db.begin() as conn:
            spent = db.execute(
                sa.update(IV)
                .where(
                    IV.c.workspace_id == row["workspace_id"],
                    IV.c.id == row["id"],
                    IV.c.accepted_at.is_(None),
                )
                .values(accepted_at=now_iso(), accepted_by=person_id),
                conn,
            )
            if spent != 1:  # someone used it between our read and this write
                raise SemulaError(
                    404, "invitation_invalid", "This invitation is not valid any more."
                )
            existing = db.one(
                sa.select(MB.c.role).where(
                    MB.c.workspace_id == row["workspace_id"], MB.c.person_id == person_id
                ),
                conn,
            )
            if existing is None:
                db.execute(
                    sa.insert(MB).values(
                        workspace_id=row["workspace_id"],
                        person_id=person_id,
                        role=row["role"],
                        invited_by=row["invited_by"],
                    ),
                    conn,
                )
            elif ROLE_LEVEL[row["role"]] > ROLE_LEVEL[existing["role"]]:
                db.execute(
                    sa.update(MB)
                    .where(MB.c.workspace_id == row["workspace_id"], MB.c.person_id == person_id)
                    .values(role=row["role"]),
                    conn,
                )
            ws._audit(
                "invitation.accept",
                row["id"],
                {"role": row["role"], "person": person_id},
                conn,
            )
        return {"workspace_id": row["workspace_id"], "role": row["role"]}

    def membership_of(self, person_id: str, workspace_id: str) -> str | None:
        row = self.db.for_workspace(None).one(
            sa.select(MB.c.role)
            .select_from(MB.join(WS, WS.c.id == MB.c.workspace_id))
            .where(
                MB.c.workspace_id == workspace_id,
                MB.c.person_id == person_id,
                WS.c.deleted_at.is_(None),
                WS.c.suspended_at.is_(None),
            )
        )
        return str(row["role"]) if row else None

    def workspaces_of(self, person_id: str) -> list[dict[str, Any]]:
        """The workspaces a person belongs to (not deleted ones), oldest membership first."""
        rows = self.db.for_workspace(None).rows(
            sa.select(MB.c.workspace_id, MB.c.role, WS.c.name)
            .select_from(MB.join(WS, WS.c.id == MB.c.workspace_id))
            .where(
                MB.c.person_id == person_id,
                WS.c.deleted_at.is_(None),
                WS.c.suspended_at.is_(None),
            )
            .order_by(MB.c.created_at, MB.c.workspace_id)
        )
        return [
            {"workspace_id": r["workspace_id"], "name": r["name"], "role": r["role"]} for r in rows
        ]

    def suspended_workspaces_of(self, person_id: str) -> list[dict[str, Any]]:
        """The workspaces a person belongs to that the operator has suspended, so the dashboard
        can say why they cannot get in."""
        rows = self.db.for_workspace(None).rows(
            sa.select(MB.c.workspace_id, WS.c.name)
            .select_from(MB.join(WS, WS.c.id == MB.c.workspace_id))
            .where(
                MB.c.person_id == person_id,
                WS.c.deleted_at.is_(None),
                WS.c.suspended_at.is_not(None),
            )
            .order_by(MB.c.created_at, MB.c.workspace_id)
        )
        return [{"workspace_id": r["workspace_id"], "name": r["name"]} for r in rows]

    def principal_for_session(self, session: dict[str, Any]) -> Principal | None:
        """Who a signed-in person is in the workspace their session is working in: that
        workspace if they still belong to it, else their first one, else nobody (a person who
        belongs nowhere yet can do nothing)."""
        person = session["person_id"]
        chosen = session.get("active_workspace")
        role = self.membership_of(person, chosen) if chosen else None
        if role is None:
            first = self.workspaces_of(person)
            if not first:
                return None
            chosen, role = first[0]["workspace_id"], first[0]["role"]
        return Principal(
            kind="person",
            id=person,
            workspace_id=str(chosen),
            role=role,
            name=session.get("name", ""),
        )

    def switch_workspace(self, secret: str, workspace_id: str) -> bool:
        """Work in another workspace the person belongs to. False if they do not."""
        session = self.authenticate_session(secret)
        return session is not None and self.switch_session(session["session_id"], workspace_id)

    def switch_session(self, session_id: str, workspace_id: str) -> bool:
        """The same, for a session named by the id ``authenticate_session`` reports (the
        dashboard never holds the cookie's secret). False if there is no such session or the
        person does not belong to that workspace."""
        row = self.db.for_workspace(None).one(
            sa.select(SE.c.person_id).where(SE.c.id == session_id)
        )
        if row is None or self.membership_of(row["person_id"], workspace_id) is None:
            return False
        self.db.for_workspace(None).execute(
            sa.update(SE).where(SE.c.id == session_id).values(active_workspace=workspace_id)
        )
        return True

    # --- people and their sessions (ADR-0010 section 1) -------------------------------------
    def _now(self) -> datetime:
        """The clock for sessions (a seam, so a test can move it)."""
        return datetime.now(UTC)

    def sign_in_identity(self, who: Identity) -> dict[str, Any]:
        """The person a provider identity is, made on first sight. Only a **verified** email
        counts, and a person is (issuer, subject): two providers never merge by email."""
        if not who.verified or not who.email:
            raise SemulaError(
                403,
                "email_not_verified",
                "The provider has not verified your email address, so you cannot sign in with it.",
            )
        db = self.db.for_workspace(None)
        now = now_iso()
        with db.begin() as conn:
            found = db.one(
                sa.select(ID.c.person_id).where(
                    ID.c.issuer == who.issuer, ID.c.subject == who.subject
                ),
                conn,
            )
            created = found is None
            if found is None:
                person_id = new_ulid()
                db.execute(
                    sa.insert(PE).values(
                        id=person_id, email=who.email, name=who.name, last_login_at=now
                    ),
                    conn,
                )
                db.execute(
                    sa.insert(ID).values(
                        issuer=who.issuer, subject=who.subject, person_id=person_id, email=who.email
                    ),
                    conn,
                )
            else:
                person_id = found["person_id"]
                db.execute(
                    sa.update(ID)
                    .where(ID.c.issuer == who.issuer, ID.c.subject == who.subject)
                    .values(email=who.email),
                    conn,
                )
                db.execute(
                    sa.update(PE).where(PE.c.id == person_id).values(last_login_at=now), conn
                )
            person = db.one(sa.select(PE).where(PE.c.id == person_id), conn)
        if person is None:  # pragma: no cover - the row was just written
            raise RuntimeError("the person just written is gone")
        return {
            "id": person["id"],
            "email": person["email"],
            "name": person["name"],
            "created": created,
        }

    def create_session(
        self, person_id: str, *, client: str | None = None, replacing: str | None = None
    ) -> tuple[str, dict[str, Any]]:
        """A new sign-in for ``person_id``. The secret goes in the cookie; only its hash is kept.
        A session being replaced is ended (a new id at every sign-in, so one cannot be fixed)."""
        if replacing:
            self.end_session(replacing)
        secret = secrets.token_urlsafe(32)
        now = self._now()
        row = {
            "id": tok.digest(secret),
            "person_id": person_id,
            "csrf": secrets.token_urlsafe(24),
            "last_seen_at": iso(now),
            "expires_at": iso(now + timedelta(seconds=SESSION_SECONDS)),
            "client": tok.coarse_address(client),
        }
        self.db.for_workspace(None).execute(sa.insert(SE).values(**row))
        return secret, {k: v for k, v in row.items() if k != "id"}

    def authenticate_session(self, secret: str) -> dict[str, Any] | None:
        """Who a session cookie is, or None if it is unknown, idle too long or past seven days
        (an ended one is removed)."""
        if not secret:
            return None
        db = self.db.for_workspace(None)
        sid = tok.digest(secret)
        row = db.one(
            sa.select(SE, PE.c.email, PE.c.name)
            .select_from(SE.join(PE, PE.c.id == SE.c.person_id))
            .where(SE.c.id == sid)
        )
        if row is None:
            return None
        now = self._now()
        seen = datetime.fromisoformat(row["last_seen_at"].replace("Z", "+00:00"))
        if row["expires_at"] <= iso(now) or (now - seen).total_seconds() > IDLE_SESSION_SECONDS:
            db.execute(sa.delete(SE).where(SE.c.id == sid))
            return None
        if (now - seen).total_seconds() >= SESSION_TOUCH_EVERY:
            db.execute(sa.update(SE).where(SE.c.id == sid).values(last_seen_at=iso(now)))
        return {
            "person_id": row["person_id"],
            "email": row["email"],
            "name": row["name"],
            "active_workspace": row["active_workspace"],
            "csrf": row["csrf"],
            "session_id": sid,
        }

    def end_session(self, secret: str) -> None:
        if secret:
            self.end_session_id(tok.digest(secret))

    def end_session_id(self, session_id: str) -> None:
        """End a session by the id ``authenticate_session`` reports (never the cookie secret)."""
        self.db.for_workspace(None).execute(sa.delete(SE).where(SE.c.id == session_id))

    def end_sessions_of(self, person_id: str) -> int:
        """End every sign-in a person has, on every device."""
        return self.db.for_workspace(None).execute(sa.delete(SE).where(SE.c.person_id == person_id))

    # --- replicas (ADR-0011 section 8) -----------------------------------------------------
    def start_cluster(self, url: str, channel: str = "semula_events") -> None:
        """Share events and held-call wake-ups with the other replicas on this Postgres."""
        from .cluster import PgBridge

        bridge = PgBridge(url, self.events, channel)
        self.events.on_remote.append(self._remote_event)
        self._bridge = bridge
        bridge.start()
        self.events.forward = bridge.forward

    def stop_cluster(self) -> None:
        bridge = self._bridge
        self.events.forward = None
        if bridge is not None:
            bridge.stop()

    def _remote_event(self, event: dict[str, Any]) -> None:
        """Another replica answered a call that may be held here: wake it."""
        if event.get("type") == "answered" and event.get("pending"):
            self._release(str(event["pending"]))

    # --- deleting a workspace (ADR-0011 section 5) ------------------------------------------
    @needs("viewer")
    def workspace_status(self) -> dict[str, Any]:
        """Whether this workspace is deleted (and when it will be purged for good) or suspended."""
        row = self.db.one(
            sa.select(WS.c.deleted_at, WS.c.suspended_at, WS.c.suspended_reason).where(
                WS.c.id == self.workspace_id
            )
        )
        deleted = row["deleted_at"] if row else None
        purge_after = (
            iso(
                datetime.fromisoformat(deleted.replace("Z", "+00:00"))
                + timedelta(days=WORKSPACE_GRACE_DAYS)
            )
            if deleted
            else None
        )
        return {
            "id": self.workspace_id,
            "deleted_at": deleted,
            "purge_after": purge_after,
            "suspended_at": row["suspended_at"] if row else None,
            "suspended_reason": row["suspended_reason"] if row else None,
        }

    # --- suspending a workspace (SEM-122) ------------------------------------------------------
    @staticmethod
    def _suspended() -> SemulaError:
        return SemulaError(
            403,
            "workspace_suspended",
            "This workspace is suspended. Its data is kept; ask the operator (see /terms for the "
            "abuse contact) to resume it.",
            err_type="authentication_error",
        )

    @needs("admin")
    def suspend_workspace(self, reason: str = "") -> dict[str, Any]:
        """Stop this workspace's tokens and sign-ins without touching its data. Only the
        operator does this (a workspace's own admin cannot suspend or resume it)."""
        self._operator_only()
        reason = (reason or "").strip()
        if len(reason) > 200:
            raise SemulaError(
                422, "invalid_reason", "A reason is at most 200 characters.", param="reason"
            )
        if self.workspace_id == DEFAULT_WORKSPACE:
            raise SemulaError(
                409, "default_workspace", "The default workspace cannot be suspended."
            )
        with self.db.begin() as conn:
            # a write first, so two operators cannot both succeed
            changed = self.db.execute(
                sa.update(WS)
                .where(
                    WS.c.id == self.workspace_id,
                    WS.c.suspended_at.is_(None),
                    WS.c.deleted_at.is_(None),
                )
                .values(suspended_at=now_iso(), suspended_reason=reason or None),
                conn,
            )
            if changed != 1:
                raise SemulaError(
                    409, "workspace_suspended", "This workspace is already suspended or deleted."
                )
            self._audit("workspace.suspend", self.workspace_id, {"reason": reason}, conn)
        self._forget_workspace_tokens()
        return self.workspace_status()

    @needs("admin")
    def resume_workspace(self) -> dict[str, Any]:
        """Give a suspended workspace back its tokens and sign-ins, nothing lost."""
        self._operator_only()
        with self.db.begin() as conn:
            changed = self.db.execute(
                sa.update(WS)
                .where(WS.c.id == self.workspace_id, WS.c.suspended_at.is_not(None))
                .values(suspended_at=None, suspended_reason=None),
                conn,
            )
            if changed != 1:
                raise SemulaError(
                    409, "workspace_not_suspended", "This workspace is not suspended."
                )
            self._audit("workspace.resume", self.workspace_id, conn=conn)
        return self.workspace_status()

    @needs("admin")
    def delete_workspace(self, confirm: str) -> dict[str, Any]:
        """Delete this workspace: its tokens stop working at once and it is purged after
        ``WORKSPACE_GRACE_DAYS``, until when it can still be exported or restored. The workspace
        id must be typed back, and only a person or the operator may do it, never a token."""
        self._not_a_token()
        if self.workspace_id == DEFAULT_WORKSPACE:
            raise SemulaError(409, "default_workspace", "The default workspace cannot be deleted.")
        if confirm != self.workspace_id:
            raise SemulaError(
                422,
                "confirmation_mismatch",
                f"Type the workspace id, '{self.workspace_id}', to confirm.",
                param="confirm",
            )
        with self.db.begin() as conn:
            self.db.execute(
                sa.update(WS)
                .where(WS.c.id == self.workspace_id, WS.c.deleted_at.is_(None))
                .values(deleted_at=now_iso()),
                conn,
            )
            self._audit("workspace.delete", self.workspace_id, conn=conn)
        self._forget_workspace_tokens()
        return self.workspace_status()

    @needs("admin")
    def restore_workspace(self) -> dict[str, Any]:
        """Bring a deleted workspace back during its grace period, tokens and all."""
        self._not_a_token()
        if self.workspace_status()["deleted_at"] is None:
            raise SemulaError(409, "workspace_not_deleted", "This workspace is not deleted.")
        with self.db.begin() as conn:
            self.db.execute(
                sa.update(WS).where(WS.c.id == self.workspace_id).values(deleted_at=None), conn
            )
            self._audit("workspace.restore", self.workspace_id, conn=conn)
        return self.workspace_status()

    def purge_workspaces(self) -> list[str]:
        """Hard-delete every workspace whose grace period is over, in dependency order, and say
        which. The operator's job (run it from a schedule); the audit log keeps the fact."""
        cutoff = iso(datetime.now(UTC) - timedelta(days=WORKSPACE_GRACE_DAYS))
        rows = self.db.rows(
            sa.select(WS.c.id).where(WS.c.deleted_at.is_not(None), WS.c.deleted_at < cutoff)
        )
        purged = []
        for row in rows:
            self.for_scope(Scope(row["id"], self.principal, self.request_id, self.client))._purge()
            purged.append(row["id"])
        return purged

    def _purge(self) -> None:
        ws = self.workspace_id
        with self.db.begin() as conn:
            self._audit("workspace.purge", ws, conn=conn)  # the one thing left behind, no content
            self.db.execute(sa.delete(L).where(L.c.workspace_id == ws), conn)
            self.lexical.delete_workspace(ws, conn)
            # projects, entries and everything under them, and tokens, go with the workspace row
            self.db.execute(sa.delete(U).where(U.c.workspace_id == ws), conn)
            self.db.execute(sa.delete(WS).where(WS.c.id == ws), conn)
        self._forget_workspace_tokens()

    def _forget_workspace_tokens(self) -> None:
        with self._tokens.lock:
            for digest, (_, principal, _) in list(self._tokens.cache.items()):
                if principal.workspace_id == self.workspace_id:
                    del self._tokens.cache[digest]

    @needs("viewer")
    def mode_of(self, project: str) -> str:
        """What a call to ``project`` does when nothing answers it: the project's own mode,
        else the server's default."""
        return self.project_settings(project).mode or self.default_mode

    @needs("editor")
    def set_mode(self, mode: str, project: str | None = None) -> dict[str, Any]:
        """Switch between replay and record.

        For a ``project`` the choice is saved with it (``persisted``) and survives restarts.
        Without one it moves the server's default, which projects that have not chosen follow;
        that lives in memory only, so a restart returns it to ``SEMULA_MODE``.
        """
        if mode not in ("replay", "record"):
            raise SemulaError(
                422, "invalid_mode", "mode must be 'replay' or 'record'.", param="mode"
            )
        if project is None and (self.project_limit is not None or self.settings.hosted):
            raise SemulaError(
                403,
                "forbidden",
                "The default mode belongs to the operator; set a project's own mode.",
                err_type="authentication_error",
            )
        if project is not None:
            self._update_project(project, settings={"mode": mode})  # announces the change
            return {"mode": self.mode_of(project), "persisted": True, "project": project}
        self.default_mode = mode
        self._publish({"type": "mode", "project": None, "mode": mode})
        return {"mode": mode, "persisted": False, "project": None}

    # --- projects -----------------------------------------------------------------
    @needs("admin")
    def create_project(self, slug: str, name: str | None = None) -> dict[str, Any]:
        if self.project_limit is not None:
            raise SemulaError(
                403,
                "forbidden",
                "A token bound to a project cannot create projects. Use an unbound token, "
                "or sign in as an admin.",
            )
        if not SLUG.fullmatch(slug):
            raise SemulaError(
                422,
                "invalid_project_id",
                "A project id is 1-63 characters: lowercase letters, digits and hyphens, "
                "starting with a letter or digit.",
                param="id",
            )
        if self.db.one(sa.select(P.c.id).where(*self._pk(P, slug))):
            raise SemulaError(409, "project_exists", f"Project '{slug}' already exists.")
        with self.db.begin() as conn:
            self.db.execute(
                sa.insert(P).values(workspace_id=self.workspace_id, id=slug, name=name or slug),
                conn,
            )
            self._reserve(conn, projects=1)
            self._audit("project.create", slug, conn=conn)
        self._publish({"type": "projects"})
        return self.get_project(slug)

    @needs("viewer")
    def list_projects(self) -> list[dict[str, Any]]:
        entries = (
            sa.select(sa.func.count())
            .select_from(E)
            .where(E.c.workspace_id == P.c.workspace_id, E.c.project_id == P.c.id)
            .scalar_subquery()
        )
        parked = (
            sa.select(sa.func.count())
            .select_from(Q)
            .where(
                Q.c.workspace_id == P.c.workspace_id,
                Q.c.project_id == P.c.id,
                Q.c.status == "pending",
            )
            .scalar_subquery()
        )
        rows = self.db.rows(
            sa.select(
                P.c.id,
                P.c.name,
                P.c.created_at,
                entries.label("entries"),
                parked.label("pending"),
            )
            .where(
                P.c.workspace_id == self.workspace_id,
                *([P.c.id == self.project_limit] if self.project_limit else []),
            )
            .order_by(P.c.id)
        )
        return [{**r, "mode": self.mode_of(r["id"])} for r in map(dict, rows)]

    @needs("viewer")
    def get_project(self, slug: str) -> dict[str, Any]:
        for project in self.list_projects():
            if project["id"] == slug:
                project["settings"] = self.project_settings(slug).model_dump()
                return project
        raise SemulaError(404, "project_not_found", f"No project '{slug}'.", param="project")

    @needs("viewer")
    def require_project(self, slug: str) -> str:
        self.project_settings(slug)
        return slug

    @needs("viewer")
    def project_settings(self, slug: str) -> ProjectSettings:
        """A project's settings. Read on every call, so cached for ``SETTINGS_TTL`` seconds;
        a change made here is visible at once, one made by another replica within the TTL."""
        self._allowed(slug)
        cached = self._settings_cache.get((self.workspace_id, slug))
        if cached and time.monotonic() - cached[0] < SETTINGS_TTL:
            return cached[1]
        row = self.db.one(sa.select(P.c.settings).where(*self._pk(P, slug)))
        if not row:
            self._settings_cache.pop((self.workspace_id, slug), None)
            raise SemulaError(404, "project_not_found", f"No project '{slug}'.", param="project")
        settings = ProjectSettings.model_validate(json.loads(row["settings"]))
        self._settings_cache[(self.workspace_id, slug)] = (time.monotonic(), settings)
        return settings

    @needs("admin")
    def update_project(
        self, slug: str, name: str | None = None, settings: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Rename and/or patch settings. A ``null`` value resets that setting to its default."""
        return self._update_project(slug, name, settings)

    def _update_project(
        self, slug: str, name: str | None = None, settings: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        before = self.project_settings(slug)
        self._settings_cache.pop((self.workspace_id, slug), None)
        if name:
            with self.db.begin() as conn:
                self.db.execute(sa.update(P).where(*self._pk(P, slug)).values(name=name), conn)
                self._audit("project.rename", slug, {"name": name}, conn)
        if settings:
            merged = before.model_dump(exclude_defaults=True)
            settings = {k: v for k, v in settings.items() if k != "misses_since"}
            if "max_misses" in settings and settings["max_misses"] != before.max_misses:
                settings["misses_since"] = now_iso()  # a new ceiling is a new run
            for key, value in settings.items():
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value
            try:
                after = ProjectSettings.model_validate(merged)
            except ValidationError as exc:
                first = exc.errors()[0]
                where = ".".join(["settings", *(str(p) for p in first["loc"])])
                raise SemulaError(
                    422,
                    "invalid_settings",
                    str(first["msg"]).removeprefix("Value error, "),
                    param=where,
                ) from exc
            if after.record_through and not before.record_through:
                if not self.upstream.configured:
                    raise SemulaError(
                        422,
                        "upstream_not_configured",
                        "This server has no upstream key (SEMULA_UPSTREAM_KEY), so a project "
                        "cannot forward misses.",
                        param="settings.record_through",
                    )
                if self.settings.hosted and not self.settings.upstream_tenants:
                    raise SemulaError(
                        403,
                        "forbidden",
                        "Forwarding to an upstream provider is off on this server.",
                        err_type="authentication_error",
                        param="settings.record_through",
                    )
            if after.answerer and not before.answerer:
                if self.settings.hosted:
                    raise SemulaError(
                        403,
                        "forbidden",
                        "The answerer hook runs the operator's command, so it is not available "
                        "to a hosted workspace (ADR-0014).",
                        err_type="authentication_error",
                        param="settings.answerer",
                    )
                if not self.settings.answerer_configured:
                    raise SemulaError(
                        422,
                        "answerer_not_configured",
                        "This server has no answerer (SEMULA_ANSWERER_COMMAND or "
                        "SEMULA_ANSWERER_URL), so a project cannot use one.",
                        param="settings.answerer",
                    )
            longest = self.settings.quotas.record_timeout_max
            if longest is not None and after.record_timeout and after.record_timeout > longest:
                raise SemulaError(
                    422,
                    "invalid_settings",
                    f"record_timeout can be at most {longest:g} seconds on this server.",
                    param="settings.record_timeout",
                )
            with self.db.begin() as conn:
                self.db.execute(
                    sa.update(P)
                    .where(*self._pk(P, slug))
                    .values(settings=after.model_dump_json(exclude_defaults=True)),
                    conn,
                )
                if any(getattr(before, f) != getattr(after, f) for f in FINGERPRINT_FIELDS):
                    self._rekey(slug, after, conn)
                changed = sorted(
                    k
                    for k in settings
                    if k != "mode" and getattr(before, k, None) != getattr(after, k, None)
                )
                if changed:
                    self._audit("project.settings", slug, {"changed": changed}, conn)
                if "mode" in settings and settings["mode"] != before.mode:
                    self._audit("project.mode", slug, {"mode": after.mode}, conn)
                if after.answerer != before.answerer:
                    self._audit("project.answerer", slug, {"enabled": after.answerer}, conn)
        self._settings_cache.pop((self.workspace_id, slug), None)
        if settings and "mode" in settings and settings["mode"] != before.mode:
            self._publish({"type": "mode", "project": slug, "mode": self.mode_of(slug)})
        return self.get_project(slug)

    def _rekey(self, slug: str, settings: ProjectSettings, conn: Connection) -> None:
        """Recompute fingerprints after a matching setting changed, from stored requests."""
        config = settings.fingerprint_config()
        for table in (E, Q, A, C):
            rows = self.db.rows(
                sa.select(table.c.id, table.c.canonical_request).where(
                    table.c.workspace_id == self.workspace_id, table.c.project_id == slug
                ),
                conn,
            )
            for row in rows:
                req = redact_request(CanonicalRequest.from_json(row["canonical_request"]), config)
                values = {
                    "fingerprint": normalised_fingerprint(req, config),
                    # a stricter redaction list also cleans what was stored before it
                    "canonical_request": req.to_json(),
                }
                if "exact_fingerprint" in table.c:  # a candidate has no exact fingerprint
                    values["exact_fingerprint"] = exact_fingerprint(req, config)
                self.db.execute(
                    sa.update(table).where(*self._pk(table, row["id"])).values(**values), conn
                )
                if table is E:  # scrubbers and tail_n shape the indexed words too
                    self._index(row["id"], slug, req, config, conn)
        self._reredact_log(slug, config, conn)

    def _reredact_log(self, slug: str, config: FingerprintConfig, conn: Connection) -> None:
        """Apply the redaction list to the call-log previews already stored. A secret the 120
        character cut had already sliced in half cannot be recognised again: it is the one thing
        a later pattern cannot clean."""
        rows = self.db.rows(
            sa.select(L.c.id, L.c.preview).where(
                L.c.workspace_id == self.workspace_id,
                L.c.project_id == slug,
                L.c.preview.is_not(None),
            ),
            conn,
        )
        for row in rows:
            clean = canonical.redact_text(row["preview"], config.redactions)
            if clean != row["preview"]:
                self.db.execute(sa.update(L).where(L.c.id == row["id"]).values(preview=clean), conn)

    @needs("admin")
    def delete_project(self, slug: str) -> None:
        self.require_project(slug)
        self._settings_cache.pop((self.workspace_id, slug), None)
        if slug == DEFAULT_PROJECT:
            raise SemulaError(409, "default_project", "The default project cannot be deleted.")
        parked = self.db.rows(
            sa.select(Q.c.id).where(Q.c.workspace_id == self.workspace_id, Q.c.project_id == slug)
        )
        with self.db.begin() as conn:
            gone = self.db.one(
                sa.select(
                    sa.func.count().label("n"),
                    sa.func.coalesce(
                        sa.func.sum(
                            sa.func.length(E.c.canonical_request) + sa.func.length(E.c.responses)
                        ),
                        0,
                    ).label("size"),
                ).where(E.c.workspace_id == self.workspace_id, E.c.project_id == slug),
                conn,
            )
            if gone:
                self._reserve(conn, projects=-1, entries=-int(gone["n"]), size=-int(gone["size"]))
            # entries, pending rows, candidates and aliases go with the project (ON DELETE CASCADE);
            # call_log has no FK
            self.db.execute(
                sa.delete(L).where(L.c.workspace_id == self.workspace_id, L.c.project_id == slug),
                conn,
            )
            self.db.execute(sa.delete(P).where(*self._pk(P, slug)), conn)
            self.lexical.delete_project(self.workspace_id, slug, conn)
            self._audit("project.delete", slug, conn=conn)
        for row in parked:
            self._release(row["id"])  # held calls find no answer and time out cleanly
        self._publish({"type": "projects"})

    # --- what live views hear besides calls -------------------------------------------
    def _queues_changed(self, project: str) -> None:
        """Tell live views that the pending or review queue of ``project`` moved. They count
        again; the event carries no numbers, so it cannot go stale."""
        self._publish({"type": "queues", "project": project})

    def _publish(self, event: dict[str, Any]) -> None:
        """Announce ``event`` to live views, tagged with the workspace it happened in."""
        self.events.publish({**event, "workspace": self.workspace_id})

    def owns(self, event: dict[str, Any]) -> bool:
        """Is ``event`` about this service's workspace? Live views and streams skip the rest."""
        return bool(event.get("workspace", DEFAULT_WORKSPACE) == self.workspace_id)

    def _entries_changed(self, project: str) -> None:
        """Tell live views that an entry of ``project`` was added, changed or removed."""
        self._publish({"type": "entries", "project": project})

    @needs("viewer")
    def queue_counts(self, project: str | None = None) -> dict[str, int]:
        """How many requests are parked and how many near-matches wait for review, for one
        project or all of them."""
        project = self._narrow(project)
        mine_q = [Q.c.workspace_id == self.workspace_id, Q.c.status == "pending"]
        mine_c = [C.c.workspace_id == self.workspace_id, C.c.status == "open"]
        if project:
            self.require_project(project)
            mine_q.append(Q.c.project_id == project)
            mine_c.append(C.c.project_id == project)
        pending = self.db.one(sa.select(sa.func.count().label("n")).select_from(Q).where(*mine_q))
        review = self.db.one(sa.select(sa.func.count().label("n")).select_from(C).where(*mine_c))
        return {
            "pending": int(pending["n"]) if pending else 0,
            "review": int(review["n"]) if review else 0,
        }

    # --- models -----------------------------------------------------------------
    @needs("viewer")
    def list_models(self, project: str = DEFAULT_PROJECT) -> list[str]:
        """Model ids for /v1/models: the project ``models`` setting, else the env default."""
        configured = self.project_settings(project).models
        return list(configured) if configured else list(self.settings.models)

    @needs("viewer")
    def record_timeout(self, project: str) -> float:
        return self.project_settings(project).record_timeout or self.settings.record_timeout

    # --- matching -------------------------------------------------------------
    def find(self, req: CanonicalRequest, project: str = DEFAULT_PROJECT) -> Match | None:
        return self.lookup(req, project).match

    def lookup(
        self, req: CanonicalRequest, project: str = DEFAULT_PROJECT, trace: Trace | None = None
    ) -> MatchResult:
        """Run the tiers: exact, normalised, approved alias, then lexical (ADR-0003). Pure: it
        serves nothing and writes nothing, so ``test_match`` can share it. Pass a ``trace`` to
        have each tier that ran say what it saw; the serving path passes none and pays nothing."""
        settings = self.project_settings(project)
        config = settings.fingerprint_config()
        match = self._find_exact(req, project, config, trace)
        if match:
            return MatchResult(match, [])
        found = self._find_lexical(req, project, settings, config, trace)
        if found.match or not self.vectors:
            return found
        return self._add_semantic(self.vectors, found, req, project, settings, config, trace)

    def _find_exact(
        self,
        req: CanonicalRequest,
        project: str,
        config: FingerprintConfig,
        trace: Trace | None = None,
    ) -> Match | None:
        fp = normalised_fingerprint(req, config)
        for tier, column, value in (
            ("exact", E.c.exact_fingerprint, exact_fingerprint(req, config)),
            ("normalised", E.c.fingerprint, fp),
        ):
            row = self.db.one(
                _entry_for_serving()
                .where(
                    E.c.workspace_id == self.workspace_id,
                    E.c.project_id == project,
                    column == value,
                )
                .order_by(E.c.created_at, E.c.id)
                .limit(1)
            )
            if row:
                if trace is not None:
                    trace[tier] = (
                        "match",
                        1.0,
                        "same prompt" if tier == "exact" else "same once cleaned",
                    )
                return _match(row, tier)
            if trace is not None:
                trace[tier] = ("no", None, "")
        approved = self.db.one(
            _entry_for_serving()
            .join(A, sa.and_(A.c.workspace_id == E.c.workspace_id, A.c.entry_id == E.c.id))
            .where(
                A.c.workspace_id == self.workspace_id,
                A.c.project_id == project,
                A.c.fingerprint == fp,
            )
            .order_by(A.c.created_at, A.c.id)
            .limit(1)
        )
        if trace is not None:
            trace["alias"] = ("match", 1.0, "approved") if approved else ("no", None, "")
        return _match(approved, "alias") if approved else None

    def _find_lexical(
        self,
        req: CanonicalRequest,
        project: str,
        settings: ProjectSettings,
        config: FingerprintConfig,
        trace: Trace | None = None,
    ) -> MatchResult:
        """Score the index's proposals by word overlap. Serve one only if it clears the
        project's high bar *and* has the same conversation shape; keep the rest as candidates."""
        words = lexical_tokens(req, config)
        hits = self.lexical.search(self.workspace_id, project, words, config, LEXICAL_POOL)
        if not hits:
            if trace is not None:
                trace["words"] = ("no", None, "no similar entry")
            return MatchResult(None, [])
        rejected = {
            r["entry_id"]
            for r in self.db.rows(
                sa.select(C.c.entry_id).where(
                    C.c.workspace_id == self.workspace_id,
                    C.c.project_id == project,
                    C.c.fingerprint == normalised_fingerprint(req, config),
                    C.c.status == "rejected",
                )
            )
        }
        scored = sorted(
            (
                (similarity(words, hit.tokens), hit.entry_id)
                for hit in hits
                if hit.entry_id not in rejected
            ),
            key=lambda t: -t[0],  # stable: ties keep the index's own order
        )
        scored = [(score, entry_id) for score, entry_id in scored if score > 0]
        if not scored:
            if trace is not None:
                trace["words"] = ("no", None, "no shared words")
            return MatchResult(None, [])
        my_shape = shape(req, config)
        for score, entry_id in scored:
            if score < settings.bm25_serve_threshold:
                break
            row = self.db.one(
                _entry_for_serving(E.c.canonical_request).where(*self._pk(E, entry_id))
            )
            if (
                row
                and shape(CanonicalRequest.from_json(row["canonical_request"]), config) == my_shape
            ):
                if trace is not None:
                    trace["words"] = ("match", round(score, 4), "same words")
                return MatchResult(_match(row, "bm25", score), [])
        best_score, best_id = scored[0]
        best = self.db.one(sa.select(E.c.canonical_request).where(*self._pk(E, best_id)))
        last = ""
        if best:
            messages = CanonicalRequest.from_json(best["canonical_request"]).messages
            last = messages[-1]["content"][:200] if messages else ""
        weak = self._same_turns(
            [(s, i) for s, i in scored if s >= settings.bm25_review_threshold], req, config
        )
        if trace is not None:
            if weak:
                trace["words"] = ("candidate", round(weak[0][0], 4), "in review")
            elif best_score >= settings.bm25_review_threshold:
                trace["words"] = ("no", round(best_score, 4), "other turns")
            else:
                trace["words"] = ("no", round(best_score, 4), "too different")
        return MatchResult(
            None,
            [Candidate(entry_id, round(score, 4)) for score, entry_id in weak[:MAX_CANDIDATES]],
            {"entry_id": best_id, "score": round(best_score, 3), "last_message": last},
        )

    def _add_semantic(
        self,
        vectors: VectorStore,
        found: MatchResult,
        req: CanonicalRequest,
        project: str,
        settings: ProjectSettings,
        config: FingerprintConfig,
        trace: Trace | None = None,
    ) -> MatchResult:
        """The embedding tier (ADR-0003). It runs only after every cheaper tier missed, since
        embedding the request is the slowest step. Its matches go to review; they are served only
        if the project opted in with ``embedding_serve_threshold``."""
        text = embedding_text(req, config)
        if not text:
            if trace is not None:
                trace["meaning"] = ("no", None, "no text")
            return found
        try:
            query = vectors.embedder.embed([text])[0]
            neighbours = vectors.search(self.workspace_id, project, query, LEXICAL_POOL)
        except Exception:  # an optional extra must never break a call that works without it
            log.warning("The embedding tier failed; continuing without it.", exc_info=True)
            if trace is not None:
                trace["meaning"] = ("no", None, "model failed")
            return found
        rejected = self._rejected(project, req, config)
        near = [
            (n.score, n.entry_id)
            for n in neighbours
            if n.entry_id not in rejected and n.score >= settings.embedding_review_threshold
        ]
        if not near:
            if trace is not None:
                best = max((n.score for n in neighbours), default=None)
                trace["meaning"] = (
                    "no",
                    None if best is None else round(best, 4),
                    "too different" if best is not None else "no similar entry",
                )
            return found
        serve_at = settings.embedding_serve_threshold
        if serve_at is not None:
            my_shape = shape(req, config)
            for score, entry_id in near:
                if score < serve_at:
                    break
                row = self.db.one(
                    _entry_for_serving(E.c.canonical_request).where(*self._pk(E, entry_id))
                )
                other = CanonicalRequest.from_json(row["canonical_request"]) if row else None
                if row and other and shape(other, config) == my_shape:
                    if trace is not None:
                        trace["meaning"] = ("match", round(score, 4), "same meaning")
                    return MatchResult(_match(row, "embedding", score), [])
        merged = {c.entry_id: c for c in found.candidates}  # the word match explains itself better
        same = self._same_turns(near, req, config)
        for score, entry_id in same:
            merged.setdefault(entry_id, Candidate(entry_id, round(score, 4), "embedding"))
        if trace is not None:
            trace["meaning"] = (
                ("candidate", round(same[0][0], 4), "in review")
                if same
                else ("no", round(near[0][0], 4), "other turns")
            )
        ranked = sorted(merged.values(), key=lambda c: -c.score)[:MAX_CANDIDATES]
        return MatchResult(None, ranked, found.nearest)

    def _rejected(self, project: str, req: CanonicalRequest, config: FingerprintConfig) -> set[str]:
        return {
            r["entry_id"]
            for r in self.db.rows(
                sa.select(C.c.entry_id).where(
                    C.c.workspace_id == self.workspace_id,
                    C.c.project_id == project,
                    C.c.fingerprint == normalised_fingerprint(req, config),
                    C.c.status == "rejected",
                )
            )
        }

    # --- embeddings -----------------------------------------------------------------
    def _texts_to_embed(self, ids: list[str]) -> list[tuple[str, str, str, str]]:
        rows = self.db.rows(
            sa.select(E.c.id, E.c.workspace_id, E.c.project_id, E.c.canonical_request).where(
                E.c.workspace_id == self.workspace_id, E.c.id.in_(ids)
            )
        )
        configs: dict[str, FingerprintConfig] = {}
        out: list[tuple[str, str, str, str]] = []
        for row in rows:
            project = row["project_id"]
            if project not in configs:
                configs[project] = self.project_settings(project).fingerprint_config()
            text = embedding_text(
                CanonicalRequest.from_json(row["canonical_request"]), configs[project]
            )
            if text:
                out.append((row["id"], row["workspace_id"], project, text))
        return out

    def sync_embeddings(self) -> None:
        """Queue every entry that has no vector yet (a fresh start, a new model, old data)."""
        if not self.vectors or not self.indexer:
            return
        have = self.vectors.indexed(self.workspace_id)
        for row in self.db.rows(sa.select(E.c.id).where(E.c.workspace_id == self.workspace_id)):
            if row["id"] not in have:
                self.indexer.schedule(row["id"])

    @needs("viewer")
    def embeddings_status(self) -> dict[str, Any]:
        if not self.vectors or not self.indexer:
            return {"enabled": False}
        if self.project_limit is not None:  # counts span every project: not for a bound token
            return {"enabled": True, "model": self.vectors.embedder.model_id}
        entries = self.db.one(
            sa.select(sa.func.count().label("n"))
            .select_from(E)
            .where(E.c.workspace_id == self.workspace_id)
        )
        return {
            "enabled": True,
            "model": self.vectors.embedder.model_id,
            "entries": entries["n"] if entries else 0,
            "indexed": self.vectors.count(self.workspace_id),
            "backlog": self.indexer.backlog,
        }

    def _same_turns(
        self, weak: list[tuple[float, str]], req: CanonicalRequest, config: FingerprintConfig
    ) -> list[tuple[float, str]]:
        """Keep review candidates whose conversation has the same speakers in the same order."""
        if not weak:
            return weak
        rows = self.db.rows(
            sa.select(E.c.id, E.c.canonical_request).where(
                E.c.workspace_id == self.workspace_id, E.c.id.in_([i for _, i in weak])
            )
        )
        mine = roles_of(req, config)
        same = {
            r["id"]
            for r in rows
            if roles_of(CanonicalRequest.from_json(r["canonical_request"]), config) == mine
        }
        return [(s, i) for s, i in weak if i in same]

    # --- entries ------------------------------------------------------------------
    @needs("viewer")
    def list_entries(
        self,
        project: str,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
        *,
        pinned: bool | None = None,
        has_alias: bool | None = None,
        tool_calls: bool | None = None,
        never_hit: bool | None = None,
        sort: str | None = None,
        order: str | None = None,
    ) -> dict[str, Any]:
        """A lean projection: no request or response bodies, cheap for agents to scan.

        Filters combine with AND; a flag left out does not filter, ``false`` selects the
        opposite. Without ``sort`` rows come in creation order (ids are ULIDs); a named sort
        defaults to most-first (``order`` ``desc``). Ties fall back to the id so pages stay
        stable."""
        self.require_project(project)
        if sort not in (None, *ENTRY_SORTS):
            raise SemulaError(
                422, "invalid_param", f"sort must be one of {', '.join(ENTRY_SORTS)}.", param="sort"
            )
        if order not in (None, "asc", "desc"):
            raise SemulaError(422, "invalid_param", "order must be 'asc' or 'desc'.", param="order")
        conditions = [E.c.workspace_id == self.workspace_id, E.c.project_id == project]
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append(E.c.canonical_request.ilike(f"%{escaped}%", escape="\\"))
        if pinned is not None:
            conditions.append(E.c.pinned.is_(pinned))
        if never_hit is not None:
            conditions.append(E.c.hit_count == 0 if never_hit else E.c.hit_count > 0)
        if has_alias is not None:
            exists = sa.exists().where(A.c.workspace_id == E.c.workspace_id, A.c.entry_id == E.c.id)
            conditions.append(exists if has_alias else ~exists)
        if tool_calls is not None:
            calls = E.c.responses.like(TOOL_CALLS_LIKE)
            conditions.append(calls if tool_calls else ~calls)
        total = self.db.one(sa.select(sa.func.count().label("n")).select_from(E).where(*conditions))
        alias_count = (
            sa.select(sa.func.count())
            .where(A.c.workspace_id == E.c.workspace_id, A.c.entry_id == E.c.id)
            .correlate(E)
            .scalar_subquery()
            .label("alias_count")
        )
        column = E.c.id if sort is None else getattr(E.c, ENTRY_SORTS[sort])
        descending = (order or ("asc" if sort is None else "desc")) == "desc"
        ordering = [column.desc() if descending else column.asc()]
        if sort is not None:
            ordering.append(E.c.id.desc() if descending else E.c.id.asc())
        rows = self.db.rows(
            sa.select(E, alias_count)
            .where(*conditions)
            .order_by(*ordering)
            .limit(max(1, min(limit, 500)))
            .offset(max(0, offset))
        )
        return {
            "total": int(total["n"]) if total else 0,
            "entries": [_entry_view(r, full=False) for r in rows],
        }

    @needs("editor")
    def upsert_entry(
        self,
        project: str,
        request_body: dict[str, Any],
        response: Any,
        *,
        version: int | None = None,
        actor: str = "agent",
        force: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Author an entry without waiting for a miss. Returns (entry, created).

        If an entry already matches this request, the caller must pass its current
        ``version``; the response then replaces the entry's responses.
        """
        self.require_project(project)
        if not isinstance(request_body.get("messages"), list):
            raise SemulaError(
                422, "invalid_request", "The request needs a 'messages' list.", param="request"
            )
        req = CanonicalRequest.from_json(canonical.from_openai(request_body).to_json())
        config = self.project_settings(project).fingerprint_config()
        fp = normalised_fingerprint(req, config)
        existing = self.db.one(
            sa.select(E.c.id)
            .where(
                E.c.workspace_id == self.workspace_id,
                E.c.project_id == project,
                E.c.fingerprint == fp,
            )
            .order_by(E.c.created_at, E.c.id)
            .limit(1)
        )
        if existing:
            if version is None:
                raise SemulaError(
                    409,
                    "entry_exists",
                    f"An entry already matches this request ({existing['id']}). "
                    "Pass its current 'version' to replace its response.",
                    param="version",
                    extra={"current": self.get_entry(existing["id"])},
                )
            entry = self.update_entry(
                existing["id"], version, {"response": response}, actor=actor, force=force
            )
            return entry, False
        entry_id = self._insert_entry(project, req, config, fp, response, actor, "created")
        return self.get_entry(entry_id), True

    def _insert_entry(
        self,
        project: str,
        req: CanonicalRequest,
        config: FingerprintConfig,
        fp: str,
        response: Any,
        actor: str,
        summary: str,
    ) -> str:
        """Validate ``response`` and save it as a new entry for ``req``; return the entry id."""
        stored = parse_answer(response)
        validate_tool_calls(stored, req.tools)
        entry_id = new_ulid()
        stored_request = redact_request(req, config).to_json()
        with self.db.begin() as conn:
            self._reserve(
                conn, entries=1, size=self._entry_size(stored_request, json.dumps([stored]))
            )
            self.db.execute(
                sa.insert(E).values(
                    id=entry_id,
                    workspace_id=self.workspace_id,
                    project_id=project,
                    fingerprint=fp,
                    exact_fingerprint=exact_fingerprint(req, config),
                    canonical_request=stored_request,
                    responses=json.dumps([stored]),
                ),
                conn,
            )
            self._index(entry_id, project, req, config, conn)
            superseded = self._supersede(conn, project, fp)
            self._revise(conn, entry_id, 1, actor, summary, [stored], "first", False)
        if superseded:
            self._queues_changed(project)
        self._entries_changed(project)
        return entry_id

    @needs("viewer")
    def get_entry(self, entry_id: str) -> dict[str, Any]:
        return _entry_view(self._entry_row(entry_id), full=True)

    def _entry_row(self, entry_id: str) -> Any:
        row = self.db.one(sa.select(E).where(*self._pk(E, entry_id)))
        if not row:
            raise SemulaError(404, "entry_not_found", f"No entry {entry_id}.")
        self._own(row["project_id"], "entry_not_found", f"No entry {entry_id}.")
        return row

    def _guard_write(
        self, row: Any, version: int | None, actor: str, force: bool, action: str
    ) -> bool:
        """Optimistic concurrency and pin protection. Returns True when a pin was forced."""
        if force:
            self._require_role("admin")  # passing a pin is for admins (ADR-0010 section 3)
        if not isinstance(version, int) or isinstance(version, bool):
            raise SemulaError(
                400,
                "version_required",
                f"Say which version you are {action}: pass the entry's current 'version'.",
                param="version",
            )
        view = _entry_view(row, full=True)
        if version != row["version"]:
            raise SemulaError(
                409,
                "version_conflict",
                f"Entry {row['id']} is at version {row['version']}, not {version}. "
                "Re-read it and apply your change to the current version.",
                param="version",
                extra={"current": view},
            )
        if row["pinned"] and actor != "human":
            if not force:
                raise SemulaError(
                    409,
                    "entry_pinned",
                    f"Entry {row['id']} is pinned by a human. Agents cannot change it unless "
                    "forced; ask a human, or pass force=true if you were told to.",
                    extra={"current": view},
                )
            return True
        return False

    @needs("editor")
    def update_entry(
        self,
        entry_id: str,
        version: int | None,
        changes: dict[str, Any],
        *,
        actor: str = "agent",
        force: bool = False,
    ) -> dict[str, Any]:
        """Edit an entry. ``changes`` may hold response/responses/add_response/selection/pinned."""
        row = self._entry_row(entry_id)
        forced = self._guard_write(row, version, actor, force, "editing")
        tools = CanonicalRequest.from_json(row["canonical_request"]).tools
        responses = json.loads(row["responses"])

        def checked(payload: Any) -> dict[str, Any]:
            stored = parse_answer(payload)
            validate_tool_calls(stored, tools)
            return stored

        known = {"response", "responses", "add_response", "selection", "pinned"}
        unknown = set(changes) - known
        if unknown or not changes:
            raise SemulaError(
                400,
                "nothing_to_update" if not changes else "unknown_field",
                f"Send at least one of {sorted(known)}."
                if not changes
                else f"Unknown field(s): {sorted(unknown)}.",
            )
        if "response" in changes:
            responses = [checked(changes["response"])]
        if "responses" in changes:
            if not isinstance(changes["responses"], list) or not changes["responses"]:
                raise SemulaError(
                    422,
                    "invalid_answer",
                    "'responses' must be a non-empty list.",
                    param="responses",
                )
            responses = [checked(r) for r in changes["responses"]]
        if "add_response" in changes:
            responses.append(checked(changes["add_response"]))
        selection = changes.get("selection", row["selection"])
        if selection not in SELECTIONS:
            raise SemulaError(
                422,
                "invalid_selection",
                f"selection must be one of {list(SELECTIONS)}.",
                param="selection",
            )
        pinned = bool(row["pinned"])
        if "pinned" in changes:
            if not isinstance(changes["pinned"], bool):
                raise SemulaError(
                    422, "invalid_pinned", "pinned must be true or false.", param="pinned"
                )
            pinned = changes["pinned"]
        with self.db.begin() as conn:
            self._reserve(conn, size=len(json.dumps(responses)) - len(row["responses"]))
            changed = self.db.execute(
                sa.update(E)
                .where(*self._pk(E, entry_id), E.c.version == version)
                .values(
                    responses=json.dumps(responses),
                    selection=selection,
                    pinned=pinned,
                    version=E.c.version + 1,
                    updated_at=now_iso(),
                ),
                conn,
            )
            if changed != 1:  # lost a race between the check and the write
                raise SemulaError(409, "version_conflict", "The entry changed; re-read it.")
            summary = _change_summary(row, changes, responses, selection, pinned)
            self._revise(
                conn,
                entry_id,
                row["version"] + 1,  # the guard and the WHERE above made this the version we hold
                actor,
                summary,
                responses,
                selection,
                pinned,
                forced,
            )
            if forced:
                self._log_forced(row, "forced_write", conn)
                self._audit("entry.forced_write", entry_id, {"project": row["project_id"]}, conn)
        self._entries_changed(row["project_id"])
        return self.get_entry(entry_id)

    # --- history ------------------------------------------------------------------
    def _revise(
        self,
        conn: Connection,
        entry_id: str,
        version: int,
        actor: str,
        summary: str,
        responses: list[Any],
        selection: str,
        pinned: bool,
        forced: bool = False,
    ) -> None:
        """Snapshot an entry as a write leaves it, in that write's transaction, and drop the
        oldest snapshots beyond ``MAX_REVISIONS``."""
        self.db.execute(
            sa.insert(R).values(
                entry_id=entry_id,
                workspace_id=self.workspace_id,
                version=version,
                actor=actor if actor == "human" else "agent",
                summary=summary[:120],
                forced=forced,
                snapshot=json.dumps(
                    {"responses": responses, "selection": selection, "pinned": pinned}
                ),
            ),
            conn,
        )
        edge = self.db.one(
            sa.select(R.c.version)
            .where(*self._rk(entry_id))
            .order_by(R.c.version.desc())
            .offset(MAX_REVISIONS - 1)
            .limit(1),
            conn,
        )
        if edge:
            self.db.execute(
                sa.delete(R).where(*self._rk(entry_id), R.c.version < edge["version"]), conn
            )

    @needs("viewer")
    def entry_history(self, entry_id: str, version: int | None = None) -> dict[str, Any]:
        """The entry's revisions, newest first and without their snapshots; or, with ``version``,
        that one revision with its snapshot (the entry's responses, selection and pin then)."""
        entry = self._entry_row(entry_id)
        base = {"entry_id": entry_id, "version": entry["version"]}
        if version is not None:
            row = self.db.one(sa.select(R).where(*self._rk(entry_id), R.c.version == version))
            if not row:
                raise SemulaError(
                    404,
                    "revision_not_found",
                    f"Entry {entry_id} has no version {version} in its history "
                    f"(the latest {MAX_REVISIONS} are kept).",
                    param="version",
                )
            return {
                **base,
                "revision": {**_revision_view(row), "snapshot": json.loads(row["snapshot"])},
            }
        rows = self.db.rows(sa.select(R).where(*self._rk(entry_id)).order_by(R.c.version.desc()))
        return {**base, "revisions": [_revision_view(r) for r in rows]}

    @needs("admin")
    def delete_entry(
        self, entry_id: str, version: int | None, *, actor: str = "agent", force: bool = False
    ) -> None:
        row = self._entry_row(entry_id)
        forced = self._guard_write(row, version, actor, force, "deleting")
        with self.db.begin() as conn:
            deleted = self.db.execute(
                sa.delete(E).where(*self._pk(E, entry_id), E.c.version == version), conn
            )
            if deleted != 1:
                raise SemulaError(409, "version_conflict", "The entry changed; re-read it.")
            self._reserve(
                conn,
                entries=-1,
                size=-self._entry_size(row["canonical_request"], row["responses"]),
            )
            self.lexical.delete(entry_id, self.workspace_id, conn)  # candidates, aliases cascade
            if forced:
                self._log_forced(row, "forced_delete", conn)
                self._audit("entry.forced_delete", entry_id, {"project": row["project_id"]}, conn)
            else:
                self._audit("entry.delete", entry_id, {"project": row["project_id"]}, conn)
        self._queues_changed(row["project_id"])  # candidates of the entry went with it
        self._entries_changed(row["project_id"])

    def _log_forced(self, row: Any, outcome: str, conn: Connection) -> None:
        self.db.execute(
            sa.insert(L).values(
                workspace_id=row["workspace_id"],
                project_id=row["project_id"],
                mode=self.mode_of(row["project_id"]),
                outcome=outcome,
                entry_id=row["id"],
            ),
            conn,
        )

    @needs("editor")
    def test_match(self, req: CanonicalRequest, project: str) -> dict[str, Any]:
        """What would happen to this request right now, without serving, logging or counting."""
        self.require_project(project)
        trace: Trace = {}
        found = self.lookup(req, project, trace)
        match = found.match
        config = self.project_settings(project).fingerprint_config()
        out: dict[str, Any] = {
            "project": project,
            "mode": self.mode_of(project),
            "matched": match is not None,
            "tier": match.tier if match else None,
            "entry_id": match.entry_id if match else None,
            "score": match.score if match else None,
            "fingerprint": normalised_fingerprint(req, config),
            "candidates": [
                {"entry_id": c.entry_id, "score": c.score, "tier": c.tier} for c in found.candidates
            ],
            "nearest": None if match else found.nearest,
            "tiers": self._tier_verdicts(trace),
        }
        if match:
            out["would"] = "serve"
            content = match.stored["message"].get("content") or ""
            out["response_preview"] = content[:200]
        else:
            out["would"] = "park" if self.mode_of(project) == "record" else "no_match_error"
        return out

    def _tier_verdicts(self, trace: Trace) -> list[dict[str, Any]]:
        """One entry per tier, in cascade order. A tier the trace holds ran; one it lacks was
        either never reached (an earlier tier answered) or, for meaning, switched off."""
        out: list[dict[str, Any]] = []
        for tier in TIERS:
            if tier in trace:
                verdict, score, reason = trace[tier]
            elif tier == "meaning" and not self.vectors:
                verdict, score, reason = "off", None, ""
            else:
                verdict, score, reason = "skipped", None, "already answered"
            row: dict[str, Any] = {"tier": tier, "verdict": verdict}
            if score is not None:
                row["score"] = score
            if reason:
                row["reason"] = reason
            out.append(row)
        return out

    # --- lexical index ------------------------------------------------------------
    def _index(
        self,
        entry_id: str,
        project: str,
        req: CanonicalRequest,
        config: FingerprintConfig,
        conn: Connection,
    ) -> None:
        self.lexical.upsert(entry_id, self.workspace_id, project, lexical_tokens(req, config), conn)
        if self.indexer:
            self.indexer.schedule(entry_id)  # vectors are made off the write path

    def sync_index(self) -> None:
        """Make the lexical index match the entries of every workspace: add the missing, drop the
        stale. Cheap when nothing is out of step. Run at startup, which also fills a freshly
        migrated index."""
        for row in self.db.rows(sa.select(WS.c.id)):
            self.for_scope(Scope(row["id"]))._sync_workspace_index()

    def _sync_workspace_index(self) -> None:
        indexed = self.lexical.indexed_ids(self.workspace_id)
        if indexed is None:
            return
        rows = self.db.rows(
            sa.select(E.c.id, E.c.project_id, E.c.canonical_request).where(
                E.c.workspace_id == self.workspace_id
            )
        )
        known = {r["id"] for r in rows}
        configs: dict[str, FingerprintConfig] = {}
        with self.db.begin() as conn:
            for row in rows:
                if row["id"] in indexed:
                    continue
                project = row["project_id"]
                if project not in configs:
                    configs[project] = self.project_settings(project).fingerprint_config()
                req = CanonicalRequest.from_json(row["canonical_request"])
                self._index(row["id"], project, req, configs[project], conn)
            for stale in indexed - known:
                self.lexical.delete(stale, self.workspace_id, conn)

    # --- export and import ----------------------------------------------------
    @needs("admin")
    def export_project(self, slug: str, conversation: str | None = None) -> dict[str, Any]:
        """Everything authored in a project as a ``semula/1`` bundle: entries (ULIDs kept) and
        approved aliases. Runtime state (hit counts, pending, the call log, the review queue)
        is left out so an unchanged project exports unchanged and diffs stay quiet.

        With ``conversation`` (the id of any call in it, as ``list_conversations`` shows) only the
        answers of that conversation's calls are exported, in turn order: an entry's id is made
        when it is answered, and a loop answers each turn before it sends the next."""
        project = self.get_project(slug)
        mine: tuple[Any, ...] = (E.c.workspace_id == self.workspace_id, E.c.project_id == slug)
        keep = self._conversation_entries(slug, conversation) if conversation else None
        if keep is not None:
            mine = (*mine, E.c.id.in_(keep))
        entries = [
            {
                "id": r["id"],
                "request": json.loads(r["canonical_request"]),
                "responses": json.loads(r["responses"]),
                "selection": r["selection"],
                "pinned": bool(r["pinned"]),
                "version": r["version"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in self.db.rows(sa.select(E).where(*mine).order_by(E.c.id))
        ]
        kept = {e["id"] for e in entries}
        aliases = [
            {
                "id": r["id"],
                "entry_id": r["entry_id"],
                "request": json.loads(r["canonical_request"]),
                "created_at": r["created_at"],
            }
            for r in self.db.rows(
                sa.select(A)
                .where(A.c.workspace_id == self.workspace_id, A.c.project_id == slug)
                .order_by(A.c.id)
            )
            if keep is None or r["entry_id"] in kept
        ]
        return {
            "format": FORMAT,
            "project": {
                "id": slug,
                "name": project["name"],
                "settings": self.project_settings(slug).model_dump(
                    exclude_defaults=True, exclude=set(OPERATOR_FIELDS)
                ),
            },
            "entries": entries,
            "aliases": aliases,
        }

    @needs("admin")
    def import_project(
        self,
        bundle: Any,
        project: str | None = None,
        *,
        force: bool = False,
        actor: str = "agent",
    ) -> dict[str, Any]:
        """Apply a bundle, all or nothing. Entries are matched by ULID: new ones are added,
        changed ones updated (a pinned entry is left alone unless ``force``), identical ones
        skipped, so importing twice changes nothing. Nothing is ever deleted. A project that
        does not exist is created with the bundle's settings; an existing one keeps its own."""
        manifest, entries, aliases = _parse_bundle(bundle)
        slug = self._allowed(project or str(manifest["project"]["id"]))
        if not SLUG.fullmatch(slug):
            raise SemulaError(
                422, "invalid_project_id", f"'{slug}' is not a valid project id.", param="project"
            )
        report: dict[str, Any] = {
            "project": slug,
            "created_project": False,
            "entries": {"created": 0, "updated": 0, "unchanged": 0, "skipped_pinned": []},
            "aliases": {"created": 0, "updated": 0, "unchanged": 0},
        }
        with self.db.begin() as conn:
            if not self.db.one(sa.select(P.c.id).where(*self._pk(P, slug)), conn):
                settings = _bundle_settings(manifest["project"].get("settings"))
                self.db.execute(
                    sa.insert(P).values(
                        workspace_id=self.workspace_id,
                        id=slug,
                        name=manifest["project"].get("name") or slug,
                        settings=settings.model_dump_json(exclude_defaults=True),
                    ),
                    conn,
                )
                report["created_project"] = True
            config = self._config_in(slug, conn)
            for item in entries:
                self._import_entry(item, slug, config, force, report["entries"], conn, actor)
            known = {
                r["id"]
                for r in self.db.rows(
                    sa.select(E.c.id).where(
                        E.c.workspace_id == self.workspace_id, E.c.project_id == slug
                    ),
                    conn,
                )
            }
            for item in aliases:
                if item["entry_id"] not in known:
                    raise SemulaError(
                        422,
                        "invalid_bundle",
                        f"Alias {item['id']} points at entry {item['entry_id']}, which is in "
                        "neither the bundle nor the project.",
                        param="aliases",
                    )
                self._import_alias(item, slug, config, report["aliases"], conn)
            self._audit(
                "project.import",
                slug,
                {"entries": report["entries"], "aliases": report["aliases"]},
                conn,
            )
        if report["created_project"]:
            self._publish({"type": "projects"})
        self._queues_changed(slug)
        self._entries_changed(slug)
        return report

    def _config_in(self, slug: str, conn: Connection) -> FingerprintConfig:
        row = self.db.one(sa.select(P.c.settings).where(*self._pk(P, slug)), conn)
        raw = json.loads(row["settings"]) if row else {}
        return ProjectSettings.model_validate(raw).fingerprint_config()

    def _import_entry(
        self,
        item: dict[str, Any],
        slug: str,
        config: FingerprintConfig,
        force: bool,
        tally: dict[str, Any],
        conn: Connection,
        actor: str = "agent",
    ) -> None:
        req = CanonicalRequest.from_json(json.dumps(item["request"]))
        responses = []
        for number, raw in enumerate(item["responses"]):
            try:
                stored = parse_answer(raw)
                validate_tool_calls(stored, req.tools)
            except SemulaError as exc:
                raise SemulaError(
                    422,
                    "invalid_bundle",
                    f"Entry {item['id']}, response {number}: {exc.message}",
                    param="entries",
                ) from exc
            responses.append(stored)
        selection = item.get("selection", "first")
        if selection not in SELECTIONS:
            raise SemulaError(
                422,
                "invalid_bundle",
                f"Entry {item['id']}: selection must be one of {list(SELECTIONS)}.",
                param="entries",
            )
        stored_req = redact_request(req, config)
        values: dict[str, Any] = {
            "fingerprint": normalised_fingerprint(req, config),
            "exact_fingerprint": exact_fingerprint(req, config),
            "canonical_request": stored_req.to_json(),
            "responses": json.dumps(responses),
            "selection": selection,
            "pinned": bool(item.get("pinned", False)),
        }
        row = self.db.one(sa.select(E).where(*self._pk(E, item["id"])), conn)
        if row and (row["workspace_id"], row["project_id"]) != (self.workspace_id, slug):
            raise SemulaError(
                409,
                "entry_in_other_project",
                f"Entry {item['id']} already exists in project '{row['project_id']}'.",
                param="entries",
            )
        if row is None:
            extra = {k: item[k] for k in ("version", "created_at", "updated_at") if k in item}
            self._reserve(
                conn,
                entries=1,
                size=self._entry_size(values["canonical_request"], values["responses"]),
            )
            self.db.execute(
                sa.insert(E).values(
                    id=item["id"],
                    workspace_id=self.workspace_id,
                    project_id=slug,
                    **values,
                    **extra,
                ),
                conn,
            )
            tally["created"] += 1
            self._revise(
                conn,
                item["id"],
                extra.get("version", 1),
                actor,
                "imported",
                responses,
                selection,
                values["pinned"],
            )
        elif all(
            row[k] == v for k, v in values.items() if k not in ("fingerprint", "exact_fingerprint")
        ):
            tally["unchanged"] += 1
            return
        elif row["pinned"] and not force:
            tally["skipped_pinned"].append(item["id"])
            return
        else:
            self._reserve(
                conn,
                size=self._entry_size(values["canonical_request"], values["responses"])
                - self._entry_size(row["canonical_request"], row["responses"]),
            )
            self.db.execute(
                sa.update(E)
                .where(*self._pk(E, item["id"]))
                .values(**values, version=E.c.version + 1, updated_at=now_iso()),
                conn,
            )
            tally["updated"] += 1
            what = _change_summary(
                row,
                {"responses": responses} if row["responses"] != values["responses"] else {},
                responses,
                selection,
                values["pinned"],
            )
            self._revise(
                conn,
                item["id"],
                row["version"] + 1,
                actor,
                "imported" if what == "no change" else f"imported, {what}",
                responses,
                selection,
                values["pinned"],
                forced=bool(row["pinned"]),
            )
        self._index(item["id"], slug, req, config, conn)
        self._supersede(conn, slug, values["fingerprint"])

    def _import_alias(
        self,
        item: dict[str, Any],
        slug: str,
        config: FingerprintConfig,
        tally: dict[str, int],
        conn: Connection,
    ) -> None:
        req = CanonicalRequest.from_json(json.dumps(item["request"]))
        values = {
            "entry_id": item["entry_id"],
            "fingerprint": normalised_fingerprint(req, config),
            "exact_fingerprint": exact_fingerprint(req, config),
            "canonical_request": redact_request(req, config).to_json(),
        }
        row = self.db.one(sa.select(A).where(*self._pk(A, item["id"])), conn)
        if row and (row["workspace_id"], row["project_id"]) != (self.workspace_id, slug):
            raise SemulaError(
                409,
                "alias_in_other_project",
                f"Alias {item['id']} already exists in project '{row['project_id']}'.",
                param="aliases",
            )
        if row is None:
            extra = {"created_at": item["created_at"]} if "created_at" in item else {}
            self.db.execute(
                sa.insert(A).values(
                    id=item["id"],
                    workspace_id=self.workspace_id,
                    project_id=slug,
                    **values,
                    **extra,
                ),
                conn,
            )
            tally["created"] += 1
        elif all(row[k] == v for k, v in values.items()):
            tally["unchanged"] += 1
        else:
            self.db.execute(sa.update(A).where(*self._pk(A, item["id"])).values(**values), conn)
            tally["updated"] += 1
        self._supersede(conn, slug, values["fingerprint"])

    # --- review queue ---------------------------------------------------------------
    def record_candidates(
        self, req: CanonicalRequest, project: str, candidates: list[Candidate]
    ) -> None:
        """Queue weak lexical matches for a human. The call itself is still a miss. A pairing
        already queued or decided is not queued again, so a rejection is permanent."""
        if not candidates:
            return
        config = self.project_settings(project).fingerprint_config()
        fp = normalised_fingerprint(req, config)
        known = {
            r["entry_id"]
            for r in self.db.rows(
                sa.select(C.c.entry_id).where(
                    C.c.workspace_id == self.workspace_id,
                    C.c.project_id == project,
                    C.c.fingerprint == fp,
                )
            )
        }
        queued = False
        for found in candidates:
            if found.entry_id in known:
                continue
            queued = True
            self.db.execute(
                sa.insert(C).values(
                    id=new_ulid(),
                    workspace_id=self.workspace_id,
                    project_id=project,
                    entry_id=found.entry_id,
                    fingerprint=fp,
                    canonical_request=redact_request(req, config).to_json(),
                    score=found.score,
                    tier=found.tier,
                    status="open",
                )
            )
        if queued:
            self._queues_changed(project)

    @needs("viewer")
    def list_candidates(
        self, project: str | None = None, status: str | None = "open"
    ) -> list[dict[str, Any]]:
        project = self._narrow(project)
        conditions = [C.c.workspace_id == self.workspace_id]
        if project:
            self.require_project(project)
            conditions.append(C.c.project_id == project)
        if status:
            conditions.append(C.c.status == status)
        rows = self.db.rows(
            sa.select(C, E.c.canonical_request.label("entry_request"))
            .select_from(
                C.join(E, sa.and_(E.c.workspace_id == C.c.workspace_id, E.c.id == C.c.entry_id))
            )
            .where(*conditions)
            .order_by(C.c.score.desc(), C.c.id)
        )
        return [_candidate_view(r, full=False) for r in rows]

    @needs("viewer")
    def get_candidate(self, candidate_id: str) -> dict[str, Any]:
        row = self._candidate_row(candidate_id)
        view = _candidate_view(row, full=True)
        view["entry"] = self.get_entry(row["entry_id"])
        return view

    def _candidate_row(self, candidate_id: str) -> Any:
        row = self.db.one(
            sa.select(C, E.c.canonical_request.label("entry_request"))
            .select_from(
                C.join(E, sa.and_(E.c.workspace_id == C.c.workspace_id, E.c.id == C.c.entry_id))
            )
            .where(*self._pk(C, candidate_id))
        )
        if not row:
            raise SemulaError(404, "candidate_not_found", f"No review candidate {candidate_id}.")
        self._own(row["project_id"], "candidate_not_found", f"No review candidate {candidate_id}.")
        return row

    @needs("editor")
    def approve_candidate(self, candidate_id: str) -> dict[str, Any]:
        """Say the request and the entry mean the same: the request now serves that entry."""
        row = self._candidate_row(candidate_id)
        config = self.project_settings(row["project_id"]).fingerprint_config()
        req = CanonicalRequest.from_json(row["canonical_request"])
        with self.db.begin() as conn:
            self._decide(candidate_id, "approved", conn)
            self.db.execute(
                sa.insert(A).values(
                    id=new_ulid(),
                    workspace_id=row["workspace_id"],
                    project_id=row["project_id"],
                    entry_id=row["entry_id"],
                    fingerprint=row["fingerprint"],
                    exact_fingerprint=exact_fingerprint(req, config),
                    canonical_request=row["canonical_request"],
                ),
                conn,
            )
            self._supersede(conn, row["project_id"], row["fingerprint"])  # others are moot now
            self._audit("candidate.approve", candidate_id, {"project": row["project_id"]}, conn)
        self._queues_changed(row["project_id"])
        return self.get_candidate(candidate_id)

    @needs("editor")
    def reject_candidate(self, candidate_id: str) -> dict[str, Any]:
        """Say they differ. The pairing is remembered and never queued or served again."""
        row = self._candidate_row(candidate_id)
        with self.db.begin() as conn:
            self._decide(candidate_id, "rejected", conn)
            self._audit("candidate.reject", candidate_id, {"project": row["project_id"]}, conn)
        self._queues_changed(row["project_id"])
        return self.get_candidate(candidate_id)

    def _decide(self, candidate_id: str, status: str, conn: Connection) -> None:
        changed = self.db.execute(
            sa.update(C)
            .where(*self._pk(C, candidate_id), C.c.status == "open")
            .values(status=status, decided_at=now_iso()),
            conn,
        )
        if changed != 1:
            current = self.db.one(sa.select(C.c.status).where(*self._pk(C, candidate_id)), conn)
            raise SemulaError(
                409,
                "candidate_decided",
                f"Candidate {candidate_id} is already {current['status'] if current else 'gone'}.",
            )

    def _supersede(self, conn: Connection, project: str, fingerprint: str) -> int:
        """Close open candidates for a request that now has an answer of its own."""
        return self.db.execute(
            sa.update(C)
            .where(
                C.c.workspace_id == self.workspace_id,
                C.c.project_id == project,
                C.c.fingerprint == fingerprint,
                C.c.status == "open",
            )
            .values(status="superseded", decided_at=now_iso()),
            conn,
        )

    # --- pending queue ----------------------------------------------------------
    def _check_parked(self, project: str) -> None:
        """Refuse to park one more call past the limits (this runs on a miss, never a hit)."""
        q = self.settings.quotas
        if q.parked_per_project is None and q.parked_per_workspace is None:
            return
        counts = self.db.rows(
            sa.select(Q.c.project_id, sa.func.count().label("n"))
            .where(Q.c.workspace_id == self.workspace_id, Q.c.status == "pending")
            .group_by(Q.c.project_id)
        )
        here = sum(int(r["n"]) for r in counts if r["project_id"] == project)
        total = sum(int(r["n"]) for r in counts)
        if q.parked_per_project is not None and here >= q.parked_per_project:
            raise self._over("parked_per_project", q.parked_per_project, here, 429)
        if q.parked_per_workspace is not None and total >= q.parked_per_workspace:
            raise self._over("parked_per_workspace", q.parked_per_workspace, total, 429)

    def _check_miss_ceiling(self, project: str) -> None:
        """Refuse a new miss once the run has used ``max_misses`` (miss path only, never a hit)."""
        settings = self.project_settings(project)
        if settings.max_misses is None:
            return
        conditions = [Q.c.workspace_id == self.workspace_id, Q.c.project_id == project]
        if settings.misses_since:
            conditions.append(Q.c.created_at >= settings.misses_since)
        used = self.db.one(sa.select(sa.func.count().label("n")).where(*conditions))
        used_n = int(used["n"]) if used else 0
        if used_n >= settings.max_misses:
            raise SemulaError(
                429,
                "semula_miss_ceiling",
                f"Project {project!r} has taken its {settings.max_misses} misses for this run "
                f"(max_misses; {used_n} used), so this call was not parked. Answer or fix what "
                "keeps missing, then set max_misses again to start a new run.",
                err_type="semula_error",
                extra={"misses": {"used": used_n, "max_misses": settings.max_misses}},
            )

    def open_pending(
        self,
        req: CanonicalRequest,
        project: str = DEFAULT_PROJECT,
        images: Sequence[canonical.ImagePart] = (),
    ) -> str:
        """Park a miss. A second identical miss joins the first instead of duplicating.
        ``images`` are the request's ``data:`` images (ADR-0015); the bytes go to the blob store
        and the parked call keeps only their hashes."""
        config = self.project_settings(project).fingerprint_config()
        fp = normalised_fingerprint(req, config)
        open_request = sa.select(Q.c.id).where(
            Q.c.workspace_id == self.workspace_id,
            Q.c.project_id == project,
            Q.c.fingerprint == fp,
            Q.c.status == "pending",
        )
        row = self.db.one(open_request)
        if row:
            return str(row["id"])
        self._check_parked(project)
        self._check_miss_ceiling(project)
        pid = new_ulid()
        refs = self._keep_images(project, images)
        try:
            self.db.execute(
                sa.insert(Q).values(
                    id=pid,
                    workspace_id=self.workspace_id,
                    project_id=project,
                    fingerprint=fp,
                    exact_fingerprint=exact_fingerprint(req, config),
                    canonical_request=redact_request(req, config).to_json(),
                    images=refs,
                )
            )
        except IntegrityError:  # another miss parked the same request first: join it
            row = self.db.one(open_request)
            if row is None:
                raise
            return str(row["id"])
        self._queues_changed(project)
        return pid

    def _keep_images(self, project: str, images: Sequence[canonical.ImagePart]) -> str | None:
        """Store each image once (per workspace and hash) unless storing is off, and return the
        JSON list a parked call keeps in place of the bytes."""
        if not images:
            return None
        keep = self.settings.images and self.project_settings(project).store_images
        if keep:
            now = now_iso()
            for image in {i.sha256: i for i in images}.values():
                where = (IB.c.workspace_id == self.workspace_id, IB.c.sha256 == image.sha256)
                if self.db.execute(sa.update(IB).where(*where).values(last_used_at=now)):
                    continue
                with contextlib.suppress(IntegrityError):  # another miss stored it first
                    self.db.execute(
                        sa.insert(IB).values(
                            workspace_id=self.workspace_id,
                            sha256=image.sha256,
                            media_type=image.media_type,
                            size=len(image.data),
                            data=image.data,
                            created_at=now,
                            last_used_at=now,
                        )
                    )
        return json.dumps(
            [
                {
                    "sha256": i.sha256,
                    "media_type": i.media_type,
                    "size": len(i.data),
                    "message": i.message,
                    "part": i.part,
                    "stored": keep,
                }
                for i in images
            ]
        )

    @needs("viewer")
    def get_image(self, sha256: str) -> dict[str, Any] | None:
        """A stored image of this workspace: ``{media_type, size, data}``, or None when it was
        never kept, was swept, or belongs to another workspace. Reading it keeps it a while."""
        if not _SHA256.fullmatch(sha256):
            return None
        if self.project_limit is not None:  # a bound token reads only what its project parked
            seen = self.db.one(
                sa.select(Q.c.id).where(
                    Q.c.workspace_id == self.workspace_id,
                    Q.c.project_id == self.project_limit,
                    Q.c.images.like(f'%"{sha256}"%'),
                )
            )
            if seen is None:
                return None
        row = self.db.one(
            sa.select(IB.c.media_type, IB.c.size, IB.c.data).where(
                IB.c.workspace_id == self.workspace_id, IB.c.sha256 == sha256
            )
        )
        if row is None:
            return None
        self.db.execute(
            sa.update(IB)
            .where(IB.c.workspace_id == self.workspace_id, IB.c.sha256 == sha256)
            .values(last_used_at=now_iso())
        )
        return {"media_type": row["media_type"], "size": row["size"], "data": bytes(row["data"])}

    def prune_images(self) -> int:
        """Drop images not used for ``image_retention_days``."""
        cutoff = iso(datetime.now(UTC) - timedelta(days=self.settings.image_retention_days))
        return self.db.execute(
            sa.delete(IB).where(IB.c.workspace_id == self.workspace_id, IB.c.last_used_at < cutoff)
        )

    async def wait_for_answer(self, pending_id: str, timeout: float) -> dict[str, Any] | None:
        """Wait for an answer. Returns the stored response, or None on timeout.

        The database reads run in a worker thread so a slow query never stalls the event loop.
        """
        event = asyncio.Event()
        with self._waiters_lock:
            self._waiters.setdefault(pending_id, []).append((asyncio.get_running_loop(), event))
        try:
            # Answered before we registered? Then nobody will wake us, so look first.
            stored = await run_in_threadpool(self._answer_for, pending_id)
            deadline = time.monotonic() + timeout
            while stored is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                # Replicas tell each other by notification; looking again each second is what
                # makes a lost one harmless. On one process nothing else can answer.
                slice_ = min(left, 1.0) if self.events.networked else left
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(event.wait(), slice_)
                stored = await run_in_threadpool(self._answer_for, pending_id)
            return stored
        finally:
            with self._waiters_lock:
                waiting = self._waiters.get(pending_id, [])
                waiting[:] = [w for w in waiting if w[1] is not event]
                if not waiting:
                    self._waiters.pop(pending_id, None)

    def _answer_for(self, pending_id: str) -> dict[str, Any] | None:
        row = self.db.one(
            sa.select(Q.c.entry_id).where(
                Q.c.id == pending_id, Q.c.workspace_id == self.workspace_id
            )
        )
        if not row or not row["entry_id"]:
            return None
        entry = self.db.one(
            sa.select(E.c.responses).where(
                E.c.id == row["entry_id"], E.c.workspace_id == self.workspace_id
            )
        )
        return json.loads(entry["responses"])[0] if entry else None

    def _release(self, pending_id: str) -> None:
        """Wake every call held on this request. Safe to call from any thread."""
        with self._waiters_lock:
            waiting = list(self._waiters.get(pending_id, []))
        for loop, event in waiting:
            loop.call_soon_threadsafe(event.set)

    @needs("viewer")
    def list_pending(
        self, status: str | None = "pending", project: str | None = None
    ) -> list[dict[str, Any]]:
        project = self._narrow(project)
        conditions = [Q.c.workspace_id == self.workspace_id]
        if status:
            conditions.append(Q.c.status == status)
        if project:
            self.require_project(project)
            conditions.append(Q.c.project_id == project)
        rows = self.db.rows(sa.select(Q).where(*conditions).order_by(Q.c.id))
        views = [_pending_view(r, full=False) for r in rows]
        placed = {p: self._pending_thread(p) for p in {v["project"] for v in views}}
        for view in views:
            view["conversation"] = _conversation_ref(placed[view["project"]], view["id"])
        return views

    @needs("editor")
    def claim_pending(self, pending_id: str, lease_seconds: float, worker: str) -> bool:
        """Hold one named parked call under the same guard as ``claim_next``. False if it is
        gone, answered or already held. Used by the answerer hook (ADR-0014)."""
        row = self.db.one(sa.select(Q.c.project_id).where(*self._pk(Q, pending_id)))
        if row is None:
            return False
        self._own(row["project_id"], "pending_not_found", f"No pending request {pending_id}.")
        now = now_iso()
        won = self.db.execute(
            sa.update(Q)
            .where(
                *self._pk(Q, pending_id),
                Q.c.status == "pending",
                sa.or_(Q.c.claim_expires_at.is_(None), Q.c.claim_expires_at <= now),
            )
            .values(
                claimed_by=worker[:100],
                claim_expires_at=iso(datetime.now(UTC) + timedelta(seconds=lease_seconds)),
            )
        )
        return won == 1

    @needs("editor")
    def release_claim(self, pending_id: str, worker: str) -> None:
        """Give a call back before its lease ends, if ``worker`` still holds it."""
        row = self.db.one(sa.select(Q.c.project_id).where(*self._pk(Q, pending_id)))
        if row is None:
            return
        self._own(row["project_id"], "pending_not_found", f"No pending request {pending_id}.")
        self.db.execute(
            sa.update(Q)
            .where(*self._pk(Q, pending_id), Q.c.claimed_by == worker[:100])
            .values(claimed_by=None, claim_expires_at=None)
        )

    def _pending_thread(self, project: str) -> dict[str, Any]:
        """Where each of a project's recent parked calls (any status) sits in its conversation.
        Looks at the newest ``CONVERSATION_WINDOW``; a call older than that has no parent."""
        rows = self.db.rows(
            sa.select(Q.c.id, Q.c.canonical_request)
            .where(Q.c.workspace_id == self.workspace_id, Q.c.project_id == project)
            .order_by(Q.c.id.desc())
            .limit(CONVERSATION_WINDOW)
        )
        calls = []
        for r in rows:
            req = CanonicalRequest.from_json(r["canonical_request"])
            calls.append((r["id"], req.messages, req.tools))
        return thread(calls)

    @needs("viewer")
    def list_conversations(
        self,
        project: str | None = None,
        source: str = "pending",
        min_size: int = 1,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Calls grouped by conversation: each call whose messages extend an earlier call's joins
        that call's group, and shows the messages it added. ``source`` is ``pending`` (parked
        calls of any status) or ``log`` (logged calls whose request is known: the ones that parked,
        and exact hits). Newest conversation first; calls oldest first."""
        if source not in ("pending", "log"):
            raise SemulaError(
                422, "invalid_request", "'source' must be 'pending' or 'log'.", param="source"
            )
        project = self._narrow(project)
        if project:
            self.require_project(project)
        projects = [project] if project else [p["id"] for p in self.list_projects()]
        nodes: list[dict[str, Any]] = []
        for slug in projects:
            nodes += self._pending_nodes(slug) if source == "pending" else self._log_nodes(slug)
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for node in nodes:
            groups.setdefault((node["project"], node["root"]), []).append(node)
        out: list[dict[str, Any]] = []
        for (slug, root), members in groups.items():
            if len(members) < max(1, min_size):
                continue
            members.sort(key=lambda n: n["id"])
            out.append({"id": root, "project": slug, "size": len(members), "calls": members})
        out.sort(key=lambda g: g["calls"][-1]["id"], reverse=True)
        return out[: max(1, min(limit, 200))]

    def _conversation_entries(self, project: str, call_id: str) -> list[str]:
        """The entries answering the calls of the conversation ``call_id`` belongs to."""
        for group in self.list_conversations(project, "pending", 1, 200):
            if any(call["id"] == call_id for call in group["calls"]):
                return [c["entry_id"] for c in group["calls"] if c.get("entry_id")]
        raise SemulaError(
            404,
            "conversation_not_found",
            f"No conversation with a call {call_id}.",
            param="conversation",
        )

    def _pending_nodes(self, project: str) -> list[dict[str, Any]]:
        rows = self.db.rows(
            sa.select(Q.c.id, Q.c.status, Q.c.created_at, Q.c.canonical_request, Q.c.entry_id)
            .where(Q.c.workspace_id == self.workspace_id, Q.c.project_id == project)
            .order_by(Q.c.id.desc())
            .limit(CONVERSATION_WINDOW)
        )
        calls = []
        info = {}
        for r in rows:
            req = CanonicalRequest.from_json(r["canonical_request"])
            calls.append((r["id"], req.messages, req.tools))
            info[r["id"]] = {
                "kind": "pending",
                "status": r["status"],
                "ts": r["created_at"],
                "message_count": len(req.messages),
                "entry_id": r["entry_id"],
            }
        placed = thread(calls)
        return [{"id": i, "project": project, **info[i], **placed[i]} for i in placed]

    def _log_nodes(self, project: str) -> list[dict[str, Any]]:
        """Logged calls as conversation nodes. The log keeps only a preview of each call, so a
        call is placed by the request it points at: the parked call, or the entry an exact hit
        served. Other calls (near matches, misses that failed fast) cannot be placed and are
        left out."""
        rows = self.db.rows(
            sa.select(L.c.ts, L.c.outcome, L.c.tier, L.c.pending_id, L.c.entry_id, L.c.preview)
            .where(L.c.workspace_id == self.workspace_id, L.c.project_id == project)
            .order_by(L.c.id.desc())
            .limit(CONVERSATION_WINDOW)
        )
        pending_ids = {r["pending_id"] for r in rows if r["pending_id"]}
        entry_ids = {r["entry_id"] for r in rows if r["entry_id"] and r["tier"] == "exact"}
        requests: dict[str, str] = {}
        if pending_ids:
            for r in self.db.rows(
                sa.select(Q.c.id, Q.c.canonical_request).where(
                    Q.c.workspace_id == self.workspace_id, Q.c.id.in_(pending_ids)
                )
            ):
                requests[f"p:{r['id']}"] = r["canonical_request"]
        if entry_ids:
            for r in self.db.rows(
                sa.select(E.c.id, E.c.canonical_request).where(
                    E.c.workspace_id == self.workspace_id, E.c.id.in_(entry_ids)
                )
            ):
                requests[f"e:{r['id']}"] = r["canonical_request"]
        seen: dict[str, dict[str, Any]] = {}
        for r in rows:
            key = (
                f"p:{r['pending_id']}"
                if r["pending_id"]
                else (f"e:{r['entry_id']}" if r["entry_id"] and r["tier"] == "exact" else None)
            )
            if key is None or key not in requests:
                continue
            node = seen.setdefault(
                key,
                {"kind": "log", "ts": r["ts"], "calls": 0, "outcomes": {}, "first_ts": r["ts"]},
            )
            node["calls"] += 1
            node["outcomes"][r["outcome"]] = node["outcomes"].get(r["outcome"], 0) + 1
            node["first_ts"] = min(node["first_ts"], r["ts"])
        calls = []
        for key in seen:
            req = CanonicalRequest.from_json(requests[key])
            calls.append((key, req.messages, req.tools))
            seen[key]["message_count"] = len(req.messages)
        placed = thread(calls)
        return [{"id": i, "project": project, **seen[i], **placed[i]} for i in placed]

    @needs("editor")
    def claim_next(
        self,
        project: str | None = None,
        lease_seconds: float = 300.0,
        worker: str | None = None,
    ) -> dict[str, Any] | None:
        """Hold the oldest unclaimed parked call for ``lease_seconds`` and return it in full (the
        view ``get_pending`` gives, plus the claim), or None when nothing is claimable.

        One guarded UPDATE decides each claim, so two workers never get the same call, on SQLite
        or Postgres, from one process or several. A lease that has run out frees the call again.
        The lease is advisory: it only keeps other ``claim_next`` calls away, and anyone may still
        answer the call (an answer ends the claim, since the call is no longer pending).
        """
        if not 0 < lease_seconds <= MAX_LEASE:
            raise SemulaError(
                422,
                "invalid_request",
                f"'lease_seconds' must be above 0 and at most {MAX_LEASE:g}.",
                param="lease_seconds",
            )
        project = self._narrow(project)
        if project:
            self.require_project(project)
        holder = (worker or "worker")[:100]
        while True:
            now = now_iso()
            conditions = [
                Q.c.workspace_id == self.workspace_id,
                Q.c.status == "pending",
                sa.or_(Q.c.claim_expires_at.is_(None), Q.c.claim_expires_at <= now),
            ]
            if project:
                conditions.append(Q.c.project_id == project)
            oldest = self.db.one(sa.select(Q.c.id).where(*conditions).order_by(Q.c.id).limit(1))
            if oldest is None:
                return None
            expires = iso(datetime.now(UTC) + timedelta(seconds=lease_seconds))
            won = self.db.execute(
                sa.update(Q)
                .where(*self._pk(Q, oldest["id"]), *conditions[1:3])
                .values(claimed_by=holder, claim_expires_at=expires)
            )
            if won == 1:  # otherwise another worker took it first: look for the next oldest
                view = self.get_pending(oldest["id"])
                view["claim"] = {
                    "worker": holder,
                    "expires_at": expires,
                    "lease_seconds": lease_seconds,
                }
                return view

    @needs("viewer")
    async def wait_for_pending(
        self, project: str | None = None, timeout: float = 30.0
    ) -> list[dict[str, Any]]:
        """The parked requests, waiting up to ``timeout`` seconds for one if none is parked.

        Subscribes before the first look, so a call parked in between is not missed. Every
        database read runs in a worker thread and none is open while waiting.
        """
        project = self._narrow(project)
        deadline = time.monotonic() + timeout
        with self.events.subscribe() as sub:
            while True:
                found = await run_in_threadpool(self.list_pending, "pending", project)
                remaining = deadline - time.monotonic()
                if found or remaining <= 0:
                    return found
                try:
                    async with asyncio.timeout(
                        min(remaining, 1.0) if self.events.networked else remaining
                    ):
                        while True:  # sleep until the queue of this project moves
                            event = await sub.get()
                            if (
                                event["type"] == "queues"
                                and self.owns(event)
                                and project in (None, event["project"])
                            ):
                                break
                except TimeoutError:
                    if deadline - time.monotonic() > 0.01:
                        continue  # a one-second look-again between replicas, not the end
                    return await run_in_threadpool(self.list_pending, "pending", project)

    @needs("viewer")
    def get_pending(self, pending_id: str) -> dict[str, Any]:
        row = self.db.one(
            sa.select(Q).where(Q.c.id == pending_id, Q.c.workspace_id == self.workspace_id)
        )
        if not row:
            raise SemulaError(404, "pending_not_found", f"No pending request {pending_id}.")
        self._own(row["project_id"], "pending_not_found", f"No pending request {pending_id}.")
        view = _pending_view(row, full=True)
        placed = self._pending_thread(row["project_id"])
        view["conversation"] = _conversation_ref(placed, pending_id, with_added=True)
        return view

    @needs("editor")
    def answer_pending(self, pending_id: str, payload: Any, *, actor: str = "agent") -> str:
        """Validate an answer, save it as an entry, and release any held calls."""
        row = self.db.one(
            sa.select(Q).where(Q.c.id == pending_id, Q.c.workspace_id == self.workspace_id)
        )
        if not row:
            raise SemulaError(404, "pending_not_found", f"No pending request {pending_id}.")
        self._own(row["project_id"], "pending_not_found", f"No pending request {pending_id}.")
        if row["status"] != "pending":
            raise SemulaError(409, "already_answered", f"{pending_id} was already answered.")
        stored = parse_answer(payload)
        validate_tool_calls(stored, CanonicalRequest.from_json(row["canonical_request"]).tools)
        entry_id = new_ulid()
        with self.db.begin() as conn:  # the entry and the pending row change together or not at all
            claimed = self.db.execute(
                sa.update(Q)
                .where(*self._pk(Q, pending_id), Q.c.status == "pending")
                .values(status="answered", entry_id=entry_id, answered_at=now_iso()),
                conn,
            )
            if claimed != 1:  # someone answered between our read and this write
                raise SemulaError(409, "already_answered", f"{pending_id} was already answered.")
            self._reserve(
                conn,
                entries=1,
                size=self._entry_size(row["canonical_request"], json.dumps([stored])),
            )
            self.db.execute(
                sa.insert(E).values(
                    id=entry_id,
                    workspace_id=row["workspace_id"],
                    project_id=row["project_id"],
                    fingerprint=row["fingerprint"],
                    exact_fingerprint=row["exact_fingerprint"],
                    canonical_request=row["canonical_request"],
                    responses=json.dumps([stored]),
                ),
                conn,
            )
            req = CanonicalRequest.from_json(row["canonical_request"])
            config = self.project_settings(row["project_id"]).fingerprint_config()
            self._index(entry_id, row["project_id"], req, config, conn)
            self._supersede(conn, row["project_id"], row["fingerprint"])
            self._revise(conn, entry_id, 1, actor, "recorded", [stored], "first", False)
        self._release(pending_id)
        self._publish({"type": "answered", "pending": pending_id, "project": row["project_id"]})
        self._queues_changed(row["project_id"])
        self._entries_changed(row["project_id"])
        return entry_id

    # --- record-through (ADR-0013) ------------------------------------------------------
    @needs("viewer")
    def through_enabled(self, project: str) -> bool:
        """Does a miss in ``project`` go to the upstream provider? Only in record mode, only when
        the project opted in, and only when the server holds a key. Replay never forwards."""
        settings = self.project_settings(project)
        return (
            settings.record_through
            and self.upstream.configured
            and (settings.mode or self.default_mode) == "record"
        )

    @needs("viewer")
    def upstream_usage_of(self, project: str) -> dict[str, Any]:
        """What ``project`` has spent forwarding upstream, against its cap."""
        self.require_project(project)
        row = self.db.one(sa.select(UU).where(*self._upstream_key(project)))
        settings = self.project_settings(project)
        return {
            "project": project,
            "calls": int(row["calls"]) if row else 0,
            "max_calls": settings.upstream_max_calls,
            "prompt_tokens": int(row["prompt_tokens"]) if row else 0,
            "completion_tokens": int(row["completion_tokens"]) if row else 0,
            "max_tokens": settings.upstream_max_tokens,
            "dry_run": settings.upstream_dry_run,
        }

    @needs("viewer")
    def upstream_dry_run_misses(self, project: str, limit: int = 100) -> list[dict[str, Any]]:
        """What a dry run would have forwarded: each distinct missed prompt (as the log shows
        it) with how often it was asked and when last, most recent first."""
        self.require_project(project)
        rows = self.db.rows(
            sa.select(L.c.ts, L.c.preview)
            .where(
                L.c.workspace_id == self.workspace_id,
                L.c.project_id == project,
                L.c.outcome == "dry_run",
            )
            .order_by(L.c.id.desc())
            .limit(1000)
        )
        found: dict[str, dict[str, Any]] = {}
        for row in rows:
            prompt = row["preview"] or ""
            if prompt in found:
                found[prompt]["count"] += 1
            else:
                found[prompt] = {"prompt": prompt, "count": 1, "last_ts": row["ts"]}
        return list(found.values())[: max(1, min(limit, 500))]

    @needs("admin")
    def reset_upstream_usage(self, project: str) -> dict[str, Any]:
        """Start a project's upstream count again from zero (after raising a cap, say)."""
        self.require_project(project)
        with self.db.begin() as conn:
            self.db.execute(
                sa.update(UU)
                .where(*self._upstream_key(project))
                .values(calls=0, prompt_tokens=0, completion_tokens=0),
                conn,
            )
            self._audit("project.upstream_reset", project, conn=conn)
        return self.upstream_usage_of(project)

    def _upstream_key(self, project: str) -> tuple[Any, Any]:
        return (UU.c.workspace_id == self.workspace_id, UU.c.project_id == project)

    def _reserve_upstream(self, project: str, cap: int, token_cap: int | None = None) -> None:
        """Count a call before it is made. One guarded UPDATE, so concurrent misses cannot both
        pass the cap; refused with 429 once it is spent."""
        if self.db.dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt: Any = (
                pg_insert(UU)
                .values(workspace_id=self.workspace_id, project_id=project)
                .on_conflict_do_nothing()
            )
        else:
            from sqlalchemy.dialects.sqlite import insert as lite_insert

            stmt = (
                lite_insert(UU)
                .values(workspace_id=self.workspace_id, project_id=project)
                .on_conflict_do_nothing()
            )
        guards = [UU.c.calls < cap]
        if token_cap is not None:
            guards.append(UU.c.prompt_tokens + UU.c.completion_tokens < token_cap)
        with self.db.begin() as conn:
            self.db.execute(stmt, conn)
            done = self.db.execute(
                sa.update(UU)
                .where(*self._upstream_key(project), *guards)
                .values(calls=UU.c.calls + 1),
                conn,
            )
        if not done:
            used = self.upstream_usage_of(project)
            spent = used["prompt_tokens"] + used["completion_tokens"]
            what = (
                f"its {cap} upstream calls (upstream_max_calls)"
                if used["calls"] >= cap
                else f"its {token_cap} upstream tokens (upstream_max_tokens; {spent} spent)"
            )
            raise SemulaError(
                429,
                "semula_upstream_budget",
                f"Project {project!r} has used {what}. Raise the cap or reset the count "
                "(semula project upstream --reset) to forward more.",
                err_type="semula_error",
                extra={"upstream": used},
            )

    def _settle_upstream(self, project: str, calls: int, stored: dict[str, Any] | None) -> None:
        """Take back a call that never cost anything, or add the tokens an answer used."""
        usage = (stored or {}).get("usage") or {}
        values: dict[str, Any] = {}
        if calls:
            values["calls"] = sa.case((UU.c.calls + calls < 0, 0), else_=UU.c.calls + calls)
        for column in ("prompt_tokens", "completion_tokens"):
            if isinstance(usage.get(column), int):
                values[column] = UU.c[column] + usage[column]
        if values:
            self.db.execute(sa.update(UU).where(*self._upstream_key(project)).values(**values))

    async def forward_miss(
        self, req: CanonicalRequest, body: dict[str, Any], project: str
    ) -> tuple[dict[str, Any], str, bool]:
        """Answer a miss from the upstream provider: (stored answer, entry id, whether a call was
        made). Identical misses at once make one call; the rest share its answer."""
        settings = self.project_settings(project)
        config = settings.fingerprint_config()
        fp = normalised_fingerprint(req, config)
        if settings.upstream_dry_run:
            raise SemulaError(
                424,
                "semula_upstream_dry_run",
                "Dry run: this miss would be forwarded to the upstream provider "
                f"(model {settings.upstream_model or body.get('model') or 'unset'}). "
                "Nothing was called. Turn upstream_dry_run off to forward.",
                err_type="semula_error",
            )

        async def work() -> tuple[dict[str, Any], str, bool]:
            again = await run_in_threadpool(self.lookup, req, project)
            if again.match:  # an identical miss finished just before us
                return again.match.stored, again.match.entry_id, False
            settings = await run_in_threadpool(self.project_settings, project)
            await run_in_threadpool(
                self._reserve_upstream,
                project,
                settings.upstream_max_calls,
                settings.upstream_max_tokens,
            )
            try:
                payload = await self.upstream.complete(body, settings.upstream_model)
                stored = parse_answer(payload)
                validate_tool_calls(stored, req.tools)
            except BaseException:
                await run_in_threadpool(self._settle_upstream, project, -1, None)
                raise
            await run_in_threadpool(self._settle_upstream, project, 0, stored)
            entry_id = await run_in_threadpool(
                self._insert_entry,
                project,
                req,
                config,
                fp,
                stored,
                "agent",
                "recorded from upstream",
            )
            return stored, entry_id, True

        return await self.upstream.once((self.workspace_id, project, fp), work)

    # --- call log -----------------------------------------------------------------
    def log_call(
        self,
        outcome: str,
        started: float,
        *,
        tier: str | None = None,
        score: float | None = None,
        entry_id: str | None = None,
        pending_id: str | None = None,
        project: str = DEFAULT_PROJECT,
        count_hit: bool = False,
        req: CanonicalRequest | None = None,
        nearest: dict[str, Any] | None = None,
    ) -> None:
        """Log one call, tell live subscribers, and now and then enforce retention. With
        ``count_hit`` the entry's hit count moves in the same transaction (one commit, not two).
        ``req`` is the request already in hand: its redacted preview goes on the row, with no
        extra query (project settings are cached)."""
        preview = (
            preview_text(req, self.project_settings(project).fingerprint_config()) if req else None
        )
        values = {
            "workspace_id": self.workspace_id,
            "project_id": project,
            "ts": now_iso(),
            "mode": self.mode_of(project),
            "outcome": outcome,
            "tier": tier,
            "score": score,
            "latency_ms": (time.perf_counter() - started) * 1000,
            "entry_id": entry_id,
            "pending_id": pending_id,
            "preview": preview or None,
            "nearest_entry_id": nearest["entry_id"] if nearest else None,
            "nearest_score": nearest["score"] if nearest else None,
        }
        with self.db.begin() as conn:
            if count_hit and entry_id:
                self.db.execute(
                    sa.update(E).where(*self._pk(E, entry_id)).values(hit_count=E.c.hit_count + 1),
                    conn,
                )
            key = conn.execute(sa.insert(L).values(**values)).inserted_primary_key
        self._publish({"type": "call", "id": key[0] if key else None, **_log_view(values)})
        self._logged += 1
        if self._logged % PRUNE_EVERY == 0:
            self.prune_log()
            self.prune_images()

    @needs("viewer")
    def list_calls(
        self,
        project: str | None = None,
        outcome: str | None = None,
        limit: int = 50,
        before_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Recent calls, newest first. ``before_id`` pages backwards."""
        project = self._narrow(project)
        conditions = [L.c.workspace_id == self.workspace_id]
        if project:
            self.require_project(project)
            conditions.append(L.c.project_id == project)
        if outcome:
            conditions.append(L.c.outcome == outcome)
        if before_id is not None:
            conditions.append(L.c.id < before_id)
        rows = self.db.rows(
            sa.select(L).where(*conditions).order_by(L.c.id.desc()).limit(max(1, min(limit, 500)))
        )
        return [{"id": r["id"], **_log_view(r)} for r in rows]

    @needs("viewer")
    def check(self, project: str | None = None, since: str | None = None) -> dict[str, Any]:
        """The miss report for a run: every call with no recorded answer, with the nearest
        entry. The run starts at ``since`` (an ISO time), else where ``max_misses`` last began,
        else the start of the log. ``ok`` is false when anything missed."""
        project = self._narrow(project) or DEFAULT_PROJECT
        self.require_project(project)
        since = since or self.project_settings(project).misses_since
        conditions = [L.c.workspace_id == self.workspace_id, L.c.project_id == project]
        if since:
            conditions.append(L.c.ts >= since)
        rows = self.db.rows(sa.select(L).where(*conditions).order_by(L.c.id))
        missed = [
            {
                "ts": r["ts"],
                "outcome": r["outcome"],
                "preview": r["preview"],
                "nearest": (
                    {"entry_id": r["nearest_entry_id"], "score": r["nearest_score"]}
                    if r["nearest_entry_id"]
                    else None
                ),
            }
            for r in rows
            if r["outcome"] in MISS_OUTCOMES
        ]
        hits = sum(1 for r in rows if r["outcome"] == "hit")
        return {
            "project": project,
            "since": since,
            "calls": len(rows),
            "hits": hits,
            "misses": len(missed),
            "ok": not missed,
            "missed": missed,
        }

    @needs("viewer")
    def log_stats(
        self, project: str | None = None, window: str = "30m", *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Per-minute call counts for the last ``window`` (``30m``, ``2h``, ``1d``; one minute to
        24 hours), the hit rate, the median replay latency and how many calls are parked now.

        The buckets are the last N whole minutes, the current one included, so a window always
        has N of them (empty minutes are zero). Counting is a ``GROUP BY`` on the ISO timestamp's
        minute prefix and the median is taken in Python, so it behaves the same on SQLite and
        Postgres. ``hit_rate`` is hits over every call. ``median_latency_ms`` covers hits and
        misses only: a recorded or timed-out call waited for an agent, which is not replay speed.
        ``parked`` is the open pending requests now, whatever the window."""
        project = self._narrow(project)
        match = _WINDOW.fullmatch(window)
        minutes = int(match[1]) * {"m": 1, "h": 60, "d": 1440}[match[2]] if match else 0
        if not 1 <= minutes <= MAX_WINDOW_MINUTES:
            raise SemulaError(
                422,
                "invalid_param",
                "window must be a number of minutes, hours or days from 1m to 24h, like 30m.",
                param="window",
            )
        conditions = [L.c.workspace_id == self.workspace_id]
        pending = [Q.c.workspace_id == self.workspace_id, Q.c.status == "pending"]
        if project:
            self.require_project(project)
            conditions.append(L.c.project_id == project)
            pending.append(Q.c.project_id == project)
        now = (now or datetime.now(UTC)).astimezone(UTC)
        this_minute = now.replace(second=0, microsecond=0)
        slots = [this_minute - timedelta(minutes=minutes - 1 - i) for i in range(minutes)]
        window_start, window_end = iso(slots[0]), iso(this_minute + timedelta(minutes=1))
        conditions += [L.c.ts >= window_start, L.c.ts < window_end]
        minute = sa.func.substr(L.c.ts, 1, 16)  # 2026-10-21T10:30
        counted = self.db.rows(
            sa.select(minute.label("minute"), L.c.outcome, sa.func.count().label("n"))
            .where(*conditions)
            .group_by(minute, L.c.outcome)
        )
        buckets = {
            iso(slot)[:16]: {"ts": iso(slot)} | dict.fromkeys(STATS_OUTCOMES.values(), 0)
            for slot in slots
        }
        for row in counted:
            key = STATS_OUTCOMES.get(row["outcome"])
            if key and row["minute"] in buckets:
                buckets[row["minute"]][key] += row["n"]
        totals = {
            key: sum(int(b[key]) for b in buckets.values()) for key in STATS_OUTCOMES.values()
        }
        calls = sum(totals.values())
        latencies = [
            float(r["latency_ms"])
            for r in self.db.rows(
                sa.select(L.c.latency_ms).where(
                    *conditions, L.c.outcome.in_(("hit", "miss")), L.c.latency_ms.is_not(None)
                )
            )
        ]
        parked = self.db.one(sa.select(sa.func.count().label("n")).select_from(Q).where(*pending))
        return {
            "project": project,
            "window": window,
            "since": window_start,
            "until": iso(now),
            "buckets": list(buckets.values()),
            "totals": {"calls": calls, **totals},
            "hit_rate": round(totals["hits"] / calls, 4) if calls else None,
            "median_latency_ms": round(statistics.median(latencies), 3) if latencies else None,
            "parked": int(parked["n"]) if parked else 0,
            "upstream": self._upstream_totals(project),
        }

    def _upstream_totals(self, project: str | None) -> dict[str, int]:
        """What forwarding has cost so far (not per window), for one project or all of them."""
        conditions = [UU.c.workspace_id == self.workspace_id]
        if project:
            conditions.append(UU.c.project_id == project)
        row = self.db.one(
            sa.select(
                sa.func.coalesce(sa.func.sum(UU.c.calls), 0).label("calls"),
                sa.func.coalesce(sa.func.sum(UU.c.prompt_tokens), 0).label("prompt"),
                sa.func.coalesce(sa.func.sum(UU.c.completion_tokens), 0).label("completion"),
            ).where(*conditions)
        )
        return {
            "calls": int(row["calls"]) if row else 0,
            "prompt_tokens": int(row["prompt"]) if row else 0,
            "completion_tokens": int(row["completion"]) if row else 0,
        }

    def prune_log(self) -> int:
        """Drop calls older than the retention window, then the oldest beyond the row cap."""
        cutoff = iso(datetime.now(UTC) - timedelta(days=self.settings.log_retention_days))
        mine = L.c.workspace_id == self.workspace_id
        with self.db.begin() as conn:
            deleted = self.db.execute(sa.delete(L).where(mine, L.c.ts < cutoff), conn)
            edge = self.db.one(
                sa.select(L.c.id)
                .where(mine)
                .order_by(L.c.id.desc())
                .offset(max(1, self.settings.log_max_rows) - 1)
                .limit(1),
                conn,
            )
            if edge:
                deleted += self.db.execute(sa.delete(L).where(mine, L.c.id < edge["id"]), conn)
        return deleted


def _revision_view(row: Any) -> dict[str, Any]:
    return {
        "version": row["version"],
        "ts": row["ts"],
        "actor": row["actor"],
        "summary": row["summary"],
        "forced": bool(row["forced"]),
    }


def _change_summary(
    before: Any, changes: dict[str, Any], responses: list[Any], selection: str, pinned: bool
) -> str:
    """A few words on what a write changed, for the history list."""
    parts: list[str] = []
    if "response" in changes or "responses" in changes:
        parts.append("answer replaced" if "response" in changes else "answers replaced")
    if "add_response" in changes:
        parts.append(f"answer added ({len(responses)} in all)")
    if selection != before["selection"]:
        parts.append(f"selection {before['selection']} to {selection}")
    if pinned != bool(before["pinned"]):
        parts.append("pinned" if pinned else "unpinned")
    return ", ".join(parts) or "no change"


def _log_view(row: Any) -> dict[str, Any]:
    keys = ("ts", "project_id", "mode", "outcome", "tier", "score", "latency_ms", "entry_id")
    view = {k: row[k] for k in keys}
    view["project"] = view.pop("project_id")
    view["pending_id"] = row["pending_id"]
    view["preview"] = row["preview"]
    return view


def _bundle_settings(raw: Any) -> ProjectSettings:
    """Settings from a bundle. A bundle never sets the mode: whether a project records is a
    decision about this server, and importing a file must not switch it."""
    try:
        return ProjectSettings.model_validate(raw or {}).model_copy(
            update={f: ProjectSettings.model_fields[f].get_default() for f in OPERATOR_FIELDS}
        )
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(["project", "settings", *(str(p) for p in first["loc"])])
        raise SemulaError(
            422, "invalid_bundle", str(first["msg"]).removeprefix("Value error, "), param=where
        ) from exc


def _parse_bundle(bundle: Any) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Check a bundle's shape before anything is written; raise ``invalid_bundle`` if wrong."""

    def bad(message: str, param: str | None = None) -> SemulaError:
        return SemulaError(422, "invalid_bundle", message, param=param)

    if not isinstance(bundle, dict):
        raise bad("The bundle must be a JSON object.")
    if bundle.get("format") != FORMAT:
        raise bad(
            f"Unsupported format {bundle.get('format')!r}; this semula reads '{FORMAT}'.", "format"
        )
    project = bundle.get("project")
    if not isinstance(project, dict) or not isinstance(project.get("id"), str):
        raise bad("'project' needs an 'id'.", "project")
    lists: list[list[dict[str, Any]]] = []
    for kind, required in (
        ("entries", ("id", "request", "responses")),
        ("aliases", ("id", "entry_id", "request")),
    ):
        items = bundle.get(kind, [])
        if not isinstance(items, list):
            raise bad(f"'{kind}' must be a list.", kind)
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict) or any(k not in item for k in required):
                raise bad(f"Every item in '{kind}' needs {list(required)}.", kind)
            request = item["request"]
            if not isinstance(request, dict) or not isinstance(request.get("messages"), list):
                raise bad(f"{kind[:-1].capitalize()} {item['id']} has no request messages.", kind)
            if kind == "entries" and (
                not isinstance(item["responses"], list) or not item["responses"]
            ):
                raise bad(f"Entry {item['id']} needs a non-empty 'responses' list.", kind)
            if item["id"] in seen:
                raise bad(f"Duplicate id {item['id']} in '{kind}'.", kind)
            seen.add(item["id"])
        lists.append(items)
    return {"project": project}, lists[0], lists[1]


def _entry_for_serving(*extra: Any) -> sa.Select[Any]:
    return sa.select(E.c.id, E.c.responses, E.c.selection, E.c.hit_count, *extra)


def _match(row: Any, tier: str, score: float = 1.0) -> Match:
    responses = json.loads(row["responses"])
    chosen = responses[_pick(row["selection"], row["hit_count"], len(responses))]
    return Match(row["id"], tier, chosen, score)


def _pick(selection: str, served: int, count: int) -> int:
    if selection == "sequence":
        return min(served, count - 1)
    if selection == "cycle":
        return served % count
    return 0


def _entry_view(row: Any, *, full: bool) -> dict[str, Any]:
    req = CanonicalRequest.from_json(row["canonical_request"])
    responses = json.loads(row["responses"])
    view: dict[str, Any] = {
        "id": row["id"],
        "project": row["project_id"],
        "version": row["version"],
        "pinned": bool(row["pinned"]),
        "selection": row["selection"],
        "hit_count": row["hit_count"],
        "responses": len(responses),
        "last_message": (req.messages[-1]["content"][:200] if req.messages else ""),
        "fingerprint": row["fingerprint"],
        "updated_at": row["updated_at"],
        "has_tools": any((r.get("message") or {}).get("tool_calls") for r in responses),
    }
    if "alias_count" in row:
        view["alias_count"] = row["alias_count"]
    if full:
        view["request"] = {"messages": req.messages, "tools": req.tools}
        view["responses"] = responses
        view["created_at"] = row["created_at"]
    return view


def _candidate_view(row: Any, *, full: bool) -> dict[str, Any]:
    req = CanonicalRequest.from_json(row["canonical_request"])
    other = CanonicalRequest.from_json(row["entry_request"])
    view: dict[str, Any] = {
        "id": row["id"],
        "project": row["project_id"],
        "status": row["status"],
        "tier": row["tier"],
        "score": row["score"],
        "entry_id": row["entry_id"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
        "last_message": (req.messages[-1]["content"][:200] if req.messages else ""),
        "entry_last_message": (other.messages[-1]["content"][:200] if other.messages else ""),
    }
    if full:
        view["request"] = {"messages": req.messages, "tools": req.tools}
    return view


def _conversation_ref(
    placed: dict[str, Any], pending_id: str, *, with_added: bool = False
) -> dict[str, Any]:
    """What a parked call says about its conversation: the group (named by its first call), how
    deep it is, how many calls the group holds, the call it continues, and, when asked, the
    messages it added to that call."""
    node = placed.get(pending_id)
    if node is None:  # older than the window looked at
        return {"id": pending_id, "depth": 1, "size": 1, "parent": None}
    ref = {
        "id": node["root"],
        "depth": node["depth"],
        "size": sum(1 for n in placed.values() if n["root"] == node["root"]),
        "parent": node["parent"],
    }
    if with_added:
        ref["added"] = node["added"] if node["parent"] else []
    return ref


_SHA256 = re.compile(r"[0-9a-f]{64}")


def image_refs(raw: str | None) -> list[dict[str, Any]]:
    """The images a parked call carried, as the views show them: where each sat, its type and
    size, whether the bytes were kept, and the REST path that serves them."""
    found: list[dict[str, Any]] = json.loads(raw) if raw else []
    return [{**ref, "url": f"/api/v1/images/{ref['sha256']}"} for ref in found]


def _pending_view(row: Any, *, full: bool) -> dict[str, Any]:
    req = CanonicalRequest.from_json(row["canonical_request"])
    held = row["status"] == "pending" and (row["claim_expires_at"] or "") > now_iso()
    view: dict[str, Any] = {
        "claimed_by": row["claimed_by"] if held else None,
        "claimed_until": row["claim_expires_at"] if held else None,
        "id": row["id"],
        "project": row["project_id"],
        "status": row["status"],
        "created_at": row["created_at"],
        "entry_id": row["entry_id"],
        "last_message": (req.messages[-1]["content"][:200] if req.messages else ""),
        "images": image_refs(row["images"]),
    }
    if full:
        view["request"] = {"messages": req.messages, "tools": req.tools}
        view["shape"] = answer_shape(req.tools, req.params)
    return view
