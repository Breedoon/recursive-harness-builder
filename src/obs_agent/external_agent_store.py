"""Durable identities and turn journal for external-agent providers.

This store is independent of OBS's native inbox. A queued job is not proof
that a provider received it, and an ambiguous send is never retried here.
"""
from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import json
import os
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from obs_agent.external_agents import AgentBinding, AgentMessage, ProviderIdentity


class ExternalAgentError(Exception):
    pass


class IdentityConflict(ExternalAgentError):
    pass


class IdempotencyConflict(ExternalAgentError):
    pass


class ChannelBusy(ExternalAgentError):
    pass


class StateConflict(ExternalAgentError):
    pass


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


ANY_TEAM = "*"  # a grant to every sender team (one shared Dot serves the whole fleet)

ACTIVE_CHANNEL: contextvars.ContextVar[tuple[int, str] | None] = contextvars.ContextVar("external_agent_channel", default=None)
ACTIVE_GRANT_FENCE: contextvars.ContextVar[tuple[int, str] | None] = contextvars.ContextVar("external_agent_grant_fence", default=None)


class ChannelLease:
    def __init__(self, identity: ProviderIdentity, handle, path: Path):
        self.identity = identity
        self.handle = handle
        self.path = path
        self.active = True


def _grant(db: sqlite3.Connection, provider: str, external_id: str, team: str, agent: str, sender_team: str):
    """The sender team's own grant, else the projection's every-team grant."""
    for candidate in (sender_team, ANY_TEAM):
        row = db.execute("""SELECT * FROM external_team_grants WHERE provider=? AND external_id=?
            AND team=? AND agent=? AND sender_team=?""", (provider, external_id, team, agent, candidate)).fetchone()
        if row is not None and row["active"]:
            return row
    return None


class ExternalAgentStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS providers (
                provider TEXT PRIMARY KEY,
                singleton INTEGER NOT NULL CHECK(singleton IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS agents (
                provider TEXT NOT NULL REFERENCES providers(provider),
                external_id TEXT NOT NULL,
                team TEXT NOT NULL,
                agent TEXT NOT NULL,
                session_id TEXT,
                requested_model TEXT,
                requested_effort TEXT,
                attached INTEGER NOT NULL DEFAULT 1 CHECK(attached IN (0,1)),
                PRIMARY KEY(provider, external_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS external_provider_session
                ON agents(provider, session_id) WHERE session_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS jobs (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL,
                external_id TEXT NOT NULL,
                sender_team TEXT NOT NULL,
                sender_agent TEXT NOT NULL,
                recipient_team TEXT NOT NULL,
                recipient_agent TEXT NOT NULL,
                idempotency_key TEXT,
                request_hash TEXT NOT NULL,
                correlation_id TEXT NOT NULL,
                continuation_of TEXT,
                content TEXT NOT NULL,
                state TEXT NOT NULL,
                result TEXT,
                provider_ack_state TEXT NOT NULL DEFAULT 'none',
                provider_ack_token TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                FOREIGN KEY(provider, external_id) REFERENCES agents(provider, external_id),
                UNIQUE(sender_team, sender_agent, idempotency_key)
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                delivery_id TEXT PRIMARY KEY,
                message_id TEXT NOT NULL REFERENCES jobs(message_id),
                correlation_id TEXT NOT NULL,
                from_team TEXT NOT NULL,
                from_agent TEXT NOT NULL,
                to_team TEXT NOT NULL,
                to_agent TEXT NOT NULL,
                content TEXT NOT NULL,
                state TEXT NOT NULL,
                wake_state TEXT NOT NULL DEFAULT 'unknown',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                message_id TEXT NOT NULL REFERENCES jobs(message_id),
                correlation_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS permission_responses (
                event_id TEXT PRIMARY KEY REFERENCES events(event_id),
                option_id TEXT NOT NULL,
                state TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS repairs (
                event_id TEXT PRIMARY KEY REFERENCES events(event_id),
                provider TEXT NOT NULL,
                external_id TEXT NOT NULL,
                message_id TEXT NOT NULL REFERENCES jobs(message_id),
                state TEXT NOT NULL,
                assigned_agent TEXT,
                updated_at REAL NOT NULL,
                UNIQUE(provider, external_id, message_id)
            );
        """)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        with self._transaction() as db:
            agent_columns = {row["name"] for row in db.execute("PRAGMA table_info(agents)")}
            if "requested_model" not in agent_columns:
                db.execute("ALTER TABLE agents ADD COLUMN requested_model TEXT")
            if "requested_effort" not in agent_columns:
                db.execute("ALTER TABLE agents ADD COLUMN requested_effort TEXT")
            if "route_generation" not in agent_columns:
                db.execute("ALTER TABLE agents ADD COLUMN route_generation INTEGER NOT NULL DEFAULT 1")
            projections_exist = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_projections'").fetchone()
            if not projections_exist:
                db.execute("""CREATE TABLE agent_projections (
                    provider TEXT NOT NULL, external_id TEXT NOT NULL, team TEXT NOT NULL, agent TEXT NOT NULL,
                    route_generation INTEGER NOT NULL, attached INTEGER NOT NULL CHECK(attached IN (0,1)),
                    PRIMARY KEY(provider,external_id,team,agent),
                    FOREIGN KEY(provider,external_id) REFERENCES agents(provider,external_id))""")
                db.execute("CREATE UNIQUE INDEX external_projection_route ON agent_projections(team,agent) WHERE attached=1")
                db.execute("""INSERT INTO agent_projections(provider,external_id,team,agent,route_generation,attached)
                    SELECT provider,external_id,team,agent,route_generation,attached FROM agents""")
                db.execute("DROP INDEX IF EXISTS external_attached_route")
            db.execute("""CREATE TABLE IF NOT EXISTS external_team_grants (
                provider TEXT NOT NULL, external_id TEXT NOT NULL, team TEXT NOT NULL, agent TEXT NOT NULL,
                sender_team TEXT NOT NULL, route_generation INTEGER NOT NULL, grant_generation INTEGER NOT NULL,
                active INTEGER NOT NULL CHECK(active IN (0,1)),
                PRIMARY KEY(provider,external_id,team,agent,sender_team),
                FOREIGN KEY(provider,external_id,team,agent) REFERENCES agent_projections(provider,external_id,team,agent))""")
            job_columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            if "grant_generation" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN grant_generation INTEGER")
            if "route_generation" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN route_generation INTEGER")
            if "recipient_team" not in job_columns or "recipient_agent" not in job_columns:
                if db.execute("SELECT 1 FROM jobs LIMIT 1").fetchone():
                    raise StateConflict("older journal has jobs without an original recipient; migration requires reconciliation")
                if "recipient_team" not in job_columns:
                    db.execute("ALTER TABLE jobs ADD COLUMN recipient_team TEXT")
                if "recipient_agent" not in job_columns:
                    db.execute("ALTER TABLE jobs ADD COLUMN recipient_agent TEXT")
            if "provider_ack_state" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN provider_ack_state TEXT NOT NULL DEFAULT 'none'")
            if "provider_ack_token" not in job_columns:
                db.execute("ALTER TABLE jobs ADD COLUMN provider_ack_token TEXT")
            delivery_columns = {row["name"] for row in db.execute("PRAGMA table_info(deliveries)")}
            if "wake_state" not in delivery_columns:
                db.execute("ALTER TABLE deliveries ADD COLUMN wake_state TEXT NOT NULL DEFAULT 'unknown'")

    def close(self) -> None:
        self.db.close()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    def register_provider(self, provider: str, *, singleton: bool) -> None:
        if not provider:
            raise ValueError("provider is required")
        with self._transaction() as db:
            row = db.execute("SELECT singleton FROM providers WHERE provider=?", (provider,)).fetchone()
            if row is not None and bool(row["singleton"]) != singleton:
                raise IdentityConflict("provider singleton policy cannot change implicitly")
            db.execute("INSERT OR IGNORE INTO providers(provider,singleton) VALUES(?,?)", (provider, int(singleton)))

    @contextlib.contextmanager
    def grant_fence(self, binding: AgentBinding, *, exclusive: bool = False) -> Iterator[None]:
        key = {"provider": binding.identity.provider, "external_id": binding.identity.external_id,
               "team": binding.team, "agent": binding.agent}
        root = self.path.parent / "external-agent-grant-fences"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / (_hash(_json(key)) + ".lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        token = None
        try:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ChannelBusy("projection has an in-flight authorized action") from exc
            if not exclusive:
                token = ACTIVE_GRANT_FENCE.set((fd, str(path)))
            yield
        finally:
            if token is not None:
                ACTIVE_GRANT_FENCE.reset(token)
            os.close(fd)

    def attach(self, binding: AgentBinding) -> None:
        identity = binding.identity
        if not all((identity.provider, identity.external_id, binding.team, binding.agent)):
            raise ValueError("provider, identity, team and agent are required")
        with self.grant_fence(binding, exclusive=True), self._transaction() as db:
            policy = db.execute("SELECT singleton FROM providers WHERE provider=?", (identity.provider,)).fetchone()
            if policy is None:
                raise IdentityConflict("provider is not registered")
            existing = db.execute("SELECT * FROM agents WHERE provider=? AND external_id=?", (identity.provider, identity.external_id)).fetchone()
            if policy["singleton"]:
                other = db.execute("SELECT external_id FROM agents WHERE provider=? AND external_id<>?", (identity.provider, identity.external_id)).fetchone()
                if other is not None:
                    raise IdentityConflict("singleton provider already has an identity")
            if existing is not None and (existing["session_id"], existing["requested_model"], existing["requested_effort"]) != (binding.session_id, binding.requested_model, binding.requested_effort):
                raise IdentityConflict("provider session, requested model or effort cannot be changed by attachment")
            try:
                db.execute("""INSERT INTO agents(provider,external_id,team,agent,session_id,requested_model,requested_effort,attached)
                    VALUES(?,?,?,?,?,?,?,1) ON CONFLICT(provider,external_id) DO NOTHING""",
                    (identity.provider, identity.external_id, binding.team, binding.agent, binding.session_id, binding.requested_model, binding.requested_effort))
                db.execute("""INSERT INTO agent_projections(provider,external_id,team,agent,route_generation,attached)
                    VALUES(?,?,?,?,1,1) ON CONFLICT(provider,external_id,team,agent) DO UPDATE SET attached=1""",
                    (identity.provider, identity.external_id, binding.team, binding.agent))
            except sqlite3.IntegrityError as exc:
                raise IdentityConflict("route is already attached") from exc

    def detach(self, identity: ProviderIdentity, *, team: str | None = None, agent: str | None = None) -> None:
        implicit = team is None and agent is None
        if implicit:
            rows = self.db.execute("SELECT team,agent FROM agent_projections WHERE provider=? AND external_id=? AND attached=1",
                                   (identity.provider, identity.external_id)).fetchall()
            if len(rows) == 1:
                team, agent = rows[0]["team"], rows[0]["agent"]
        if not team or not agent:
            raise IdentityConflict("an explicit attached route is required")
        binding = AgentBinding(identity, team, agent)
        with self.grant_fence(binding, exclusive=True), self._transaction() as db:
            if implicit and db.execute("""SELECT COUNT(*) FROM agent_projections WHERE provider=? AND external_id=? AND attached=1""",
                                       (identity.provider, identity.external_id)).fetchone()[0] != 1:
                raise IdentityConflict("an explicit attached route is required")
            result = db.execute("""UPDATE agent_projections SET attached=0,route_generation=route_generation+1
                WHERE provider=? AND external_id=? AND team=? AND agent=? AND attached=1""",
                (identity.provider, identity.external_id, team, agent))
            if result.rowcount != 1:
                raise IdentityConflict("route is not attached")

    def binding(self, identity: ProviderIdentity) -> AgentBinding | None:
        row = self.db.execute("""SELECT p.team,p.agent,p.route_generation,a.session_id,a.requested_model,a.requested_effort
            FROM agent_projections p JOIN agents a USING(provider,external_id)
            WHERE p.provider=? AND p.external_id=? AND p.attached=1 ORDER BY p.team,p.agent LIMIT 1""",
            (identity.provider, identity.external_id)).fetchone()
        return AgentBinding(identity, row["team"], row["agent"], row["session_id"], row["requested_model"], row["route_generation"], row["requested_effort"]) if row else None

    def physical_binding(self, identity: ProviderIdentity) -> AgentBinding | None:
        row = self.db.execute("SELECT * FROM agents WHERE provider=? AND external_id=?", (identity.provider, identity.external_id)).fetchone()
        return AgentBinding(identity, row["team"], row["agent"], row["session_id"], row["requested_model"], row["route_generation"], row["requested_effort"]) if row else None

    def route(self, team: str, agent: str) -> AgentBinding | None:
        row = self.db.execute("""SELECT p.*,a.session_id,a.requested_model,a.requested_effort FROM agent_projections p
            JOIN agents a USING(provider,external_id) WHERE p.team=? AND p.agent=? AND p.attached=1""", (team, agent)).fetchone()
        if row is None:
            return None
        return AgentBinding(ProviderIdentity(row["provider"], row["external_id"]), row["team"], row["agent"], row["session_id"], row["requested_model"], row["route_generation"], row["requested_effort"])

    def attached_bindings(self) -> list[AgentBinding]:
        rows = self.db.execute("""SELECT p.*,a.session_id,a.requested_model,a.requested_effort FROM agent_projections p
            JOIN agents a USING(provider,external_id) WHERE p.attached=1 ORDER BY p.provider,p.external_id,p.team,p.agent""").fetchall()
        return [AgentBinding(ProviderIdentity(row["provider"], row["external_id"]), row["team"], row["agent"],
                             row["session_id"], row["requested_model"], row["route_generation"], row["requested_effort"]) for row in rows]

    def runnable_identities(self) -> list[ProviderIdentity]:
        rows = self.db.execute("""SELECT a.provider,a.external_id FROM agents a WHERE EXISTS (
            SELECT 1 FROM agent_projections p WHERE p.provider=a.provider AND p.external_id=a.external_id AND p.attached=1) OR EXISTS (
            SELECT 1 FROM jobs j WHERE j.provider=a.provider AND j.external_id=a.external_id
            AND (j.state IN ('sending','accepted') OR j.provider_ack_state IN ('pending','unknown')))
            ORDER BY a.provider,a.external_id""").fetchall()
        return [ProviderIdentity(row["provider"], row["external_id"]) for row in rows]

    def set_team_grant(self, binding: AgentBinding, sender_team: str, *, active: bool) -> None:
        if not sender_team:
            raise ValueError("sender team is required")
        identity = binding.identity
        key = (identity.provider, identity.external_id, binding.team, binding.agent, sender_team)
        with self.grant_fence(binding, exclusive=True), self._transaction() as db:
            projection = db.execute("""SELECT attached,route_generation FROM agent_projections
                WHERE provider=? AND external_id=? AND team=? AND agent=?""", key[:4]).fetchone()
            if not projection or not projection["attached"] or projection["route_generation"] != binding.route_generation:
                raise IdentityConflict("grant target is not the current attached projection")
            previous = db.execute("""SELECT * FROM external_team_grants WHERE provider=? AND external_id=?
                AND team=? AND agent=? AND sender_team=?""", key).fetchone()
            if previous and bool(previous["active"]) == active and previous["route_generation"] == binding.route_generation:
                return
            if not previous and not active:
                raise IdentityConflict("team grant does not exist")
            generation = previous["grant_generation"] + 1 if previous else 1
            db.execute("""INSERT INTO external_team_grants(provider,external_id,team,agent,sender_team,route_generation,grant_generation,active)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(provider,external_id,team,agent,sender_team) DO UPDATE SET
                route_generation=excluded.route_generation,grant_generation=excluded.grant_generation,active=excluded.active""",
                (*key, binding.route_generation, generation, int(active)))

    def team_grant(self, binding: AgentBinding, sender_team: str) -> int | None:
        projection = self.db.execute("""SELECT attached,route_generation FROM agent_projections
            WHERE provider=? AND external_id=? AND team=? AND agent=?""",
            (binding.identity.provider, binding.identity.external_id, binding.team, binding.agent)).fetchone()
        if not projection or not projection["attached"] or projection["route_generation"] != binding.route_generation:
            return None
        row = _grant(self.db, binding.identity.provider, binding.identity.external_id, binding.team, binding.agent, sender_team)
        return row["grant_generation"] if row and row["route_generation"] == binding.route_generation else None

    def jobs(self, *, states: tuple[str, ...] | None = None, limit: int = 50) -> list[dict]:
        """Job rows without their content, newest first (for status and admin views)."""
        columns = ("seq,message_id,provider,external_id,sender_team,sender_agent,recipient_team,recipient_agent,"
                   "correlation_id,state,provider_ack_state,created_at,updated_at")
        if states:
            marks = ",".join("?" for _ in states)
            rows = self.db.execute(f"SELECT {columns} FROM jobs WHERE state IN ({marks}) ORDER BY seq DESC LIMIT ?",
                                   (*states, limit)).fetchall()
        else:
            rows = self.db.execute(f"SELECT {columns} FROM jobs ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def unknown_jobs(self, identity: ProviderIdentity) -> list[str]:
        rows = self.db.execute("SELECT message_id FROM jobs WHERE provider=? AND external_id=? AND state='send-unknown' ORDER BY seq",
                               (identity.provider, identity.external_id)).fetchall()
        return [row["message_id"] for row in rows]

    def enqueue(self, identity: ProviderIdentity, message: AgentMessage, *, idempotency_key: str | None = None,
                expected_binding: AgentBinding | None = None, expected_grant: int | None = None) -> tuple[str, bool]:
        if not all((message.message_id, message.correlation_id, message.sender_team, message.sender_agent, message.content)):
            raise ValueError("message identity, sender and content are required")
        if idempotency_key == "":
            raise ValueError("empty idempotency key")
        request = asdict(message)
        request.pop("message_id")
        request_hash = _hash(_json({"identity": asdict(identity), "request": request}))
        now = time.time()
        with self._transaction() as db:
            if expected_binding is not None:
                if expected_binding.identity != identity:
                    raise IdentityConflict("authorized identity changed before acceptance")
                attached = db.execute("""SELECT * FROM agent_projections WHERE provider=? AND external_id=?
                    AND team=? AND agent=? AND attached=1""",
                    (identity.provider, identity.external_id, expected_binding.team, expected_binding.agent)).fetchone()
            else:
                candidates = db.execute("""SELECT * FROM agent_projections WHERE provider=? AND external_id=? AND attached=1""",
                                        (identity.provider, identity.external_id)).fetchall()
                if len(candidates) != 1:
                    raise IdentityConflict("an explicit unique recipient is required")
                attached = candidates[0]
            if not attached or (expected_binding is not None and expected_binding.route_generation != attached["route_generation"]):
                raise IdentityConflict("authorized route changed before acceptance")
            recipient = (attached["team"], attached["agent"])
            grant = _grant(db, identity.provider, identity.external_id, *recipient, message.sender_team)
            if (not grant or grant["route_generation"] != attached["route_generation"]
                    or (expected_grant is not None and grant["grant_generation"] != expected_grant)):
                raise IdentityConflict("sender team has no current grant")
            if idempotency_key is not None:
                prior = db.execute("SELECT message_id,request_hash,recipient_team,recipient_agent,route_generation,grant_generation FROM jobs WHERE sender_team=? AND sender_agent=? AND idempotency_key=?", (message.sender_team, message.sender_agent, idempotency_key)).fetchone()
                if prior:
                    if (prior["request_hash"] != request_hash or (prior["recipient_team"], prior["recipient_agent"]) != recipient
                            or prior["route_generation"] != attached["route_generation"]
                            or prior["grant_generation"] != grant["grant_generation"]):
                        raise IdempotencyConflict("idempotency key is bound to another request or recipient")
                    return prior["message_id"], False
            if message.continuation_of:
                parent = db.execute("SELECT * FROM jobs WHERE message_id=?", (message.continuation_of,)).fetchone()
                if (parent is None or parent["state"] != "awaiting-input"
                        or (parent["provider"], parent["external_id"]) != (identity.provider, identity.external_id)
                        or (parent["sender_team"], parent["sender_agent"]) != (message.sender_team, message.sender_agent)
                        or (parent["recipient_team"], parent["recipient_agent"]) != recipient
                        or parent["route_generation"] != attached["route_generation"]
                        or parent["grant_generation"] != grant["grant_generation"]
                        or parent["correlation_id"] != message.correlation_id):
                    raise StateConflict("continuation does not match an awaiting job and its sender")
            try:
                db.execute("""INSERT INTO jobs(message_id,provider,external_id,sender_team,sender_agent,recipient_team,recipient_agent,
                    idempotency_key,request_hash,correlation_id,continuation_of,content,state,created_at,updated_at,route_generation,grant_generation)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (message.message_id, identity.provider, identity.external_id,
                    message.sender_team, message.sender_agent, attached["team"], attached["agent"], idempotency_key, request_hash,
                    message.correlation_id, message.continuation_of, message.content, "queued", now, now, attached["route_generation"], grant["grant_generation"]))
            except sqlite3.IntegrityError as exc:
                raise IdentityConflict("message id already exists") from exc
        return message.message_id, True

    def job(self, message_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM jobs WHERE message_id=?", (message_id,)).fetchone()
        return dict(row) if row else None

    def next_action(self, lease: ChannelLease) -> tuple[str, dict] | None:
        if not lease.active or lease.handle.closed:
            raise StateConflict("channel ownership is not active")
        identity = lease.identity
        ack = self.db.execute("""SELECT * FROM jobs WHERE provider=? AND external_id=?
            AND provider_ack_state IN ('pending','unknown') ORDER BY seq LIMIT 1""",
            (identity.provider, identity.external_id)).fetchone()
        if ack:
            return ("acknowledge", dict(ack)) if ack["provider_ack_state"] == "pending" else None
        active = self.db.execute("""SELECT * FROM jobs WHERE provider=? AND external_id=?
            AND state IN ('sending','send-unknown','accepted','awaiting-input') ORDER BY seq""",
            (identity.provider, identity.external_id)).fetchall()
        if any(row["state"] in ("sending", "send-unknown") for row in active):
            return None
        if len(active) > 1:
            raise StateConflict("multiple active turns on one provider channel")
        if active and active[0]["state"] == "accepted":
            return "collect", dict(active[0])
        if self.binding(identity) is None:
            return None
        if active:
            row = self.db.execute("""SELECT * FROM jobs WHERE provider=? AND external_id=? AND
                state='queued' AND continuation_of=? ORDER BY seq LIMIT 1""",
                (identity.provider, identity.external_id, active[0]["message_id"])).fetchone()
        else:
            row = self.db.execute("""SELECT * FROM jobs WHERE provider=? AND external_id=? AND
                state='queued' AND continuation_of IS NULL ORDER BY seq LIMIT 1""",
                (identity.provider, identity.external_id)).fetchone()
        return ("send", dict(row)) if row else None

    @contextlib.contextmanager
    def channel(self, identity: ProviderIdentity) -> Iterator[ChannelLease]:
        lock_name = _hash(_json(asdict(identity))) + ".lock"
        lock_root = self.path.parent / "external-agent-channels"
        lock_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = lock_root / lock_name
        handle = os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+")
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ChannelBusy("provider channel is owned by another worker") from exc
            lease = ChannelLease(identity, handle, path)
            context_token = ACTIVE_CHANNEL.set((handle.fileno(), str(path)))
            try:
                yield lease
            finally:
                ACTIVE_CHANNEL.reset(context_token)
                lease.active = False
        finally:
            handle.close()

    def _leased(self, lease: ChannelLease, message_id: str) -> sqlite3.Row:
        if not lease.active or lease.handle.closed:
            raise StateConflict("channel ownership is not active")
        row = self.db.execute("SELECT * FROM jobs WHERE message_id=?", (message_id,)).fetchone()
        if row is None or (row["provider"], row["external_id"]) != (lease.identity.provider, lease.identity.external_id):
            raise StateConflict("job belongs to another provider channel")
        return row

    def begin_send(self, lease: ChannelLease, message_id: str) -> None:
        with self._transaction() as db:
            row = self._leased(lease, message_id)
            if row["state"] != "queued":
                raise StateConflict("job is not queued")
            attached = db.execute("""SELECT attached,team,agent,route_generation FROM agent_projections
                WHERE provider=? AND external_id=? AND team=? AND agent=?""",
                (row["provider"], row["external_id"], row["recipient_team"], row["recipient_agent"])).fetchone()
            if not attached or not attached["attached"]:
                raise IdentityConflict("provider identity is detached or unknown")
            if ((attached["team"], attached["agent"]) != (row["recipient_team"], row["recipient_agent"])
                    or attached["route_generation"] != row["route_generation"]):
                raise IdentityConflict("job recipient attachment changed or requires reconciliation")
            grant = _grant(db, row["provider"], row["external_id"], row["recipient_team"], row["recipient_agent"], row["sender_team"])
            if (not grant or grant["route_generation"] != row["route_generation"]
                    or grant["grant_generation"] != row["grant_generation"]):
                raise IdentityConflict("job grant changed or requires reconciliation")
            ack = db.execute("""SELECT message_id FROM jobs WHERE provider=? AND external_id=?
                AND provider_ack_state IN ('pending','unknown') LIMIT 1""",
                (row["provider"], row["external_id"])).fetchone()
            if ack:
                raise ChannelBusy("previous provider result awaits acknowledgement")
            active = db.execute("""SELECT message_id,state FROM jobs WHERE provider=? AND external_id=? AND
                message_id<>? AND state IN ('sending','send-unknown','accepted','awaiting-input')""",
                (row["provider"], row["external_id"], message_id)).fetchall()
            if row["continuation_of"]:
                if len(active) != 1 or active[0]["message_id"] != row["continuation_of"] or active[0]["state"] != "awaiting-input":
                    raise ChannelBusy("original turn is not awaiting this continuation")
                first = db.execute("""SELECT message_id FROM jobs WHERE provider=? AND external_id=?
                    AND state='queued' AND continuation_of=? ORDER BY seq LIMIT 1""",
                    (row["provider"], row["external_id"], row["continuation_of"])).fetchone()
            else:
                if active:
                    raise ChannelBusy("another turn owns the provider conversation")
                first = db.execute("""SELECT message_id FROM jobs WHERE provider=? AND external_id=?
                    AND state='queued' AND continuation_of IS NULL ORDER BY seq LIMIT 1""",
                    (row["provider"], row["external_id"])).fetchone()
            if not first or first["message_id"] != message_id:
                raise StateConflict("job is not first in the provider queue")
            db.execute("UPDATE jobs SET state='sending',updated_at=? WHERE message_id=?", (time.time(), message_id))

    def cancel_queued(self, lease: ChannelLease, message_id: str) -> None:
        with self._transaction() as db:
            row = self._leased(lease, message_id)
            if row["state"] != "queued":
                raise StateConflict("only a queued job can be cancelled before send")
            now = time.time()
            self._queue_terminal(db, row, "cancelled-before-send", None, now)
            db.execute("UPDATE jobs SET state='cancelled-before-send',updated_at=? WHERE message_id=?", (now, message_id))

    def _queue_final(self, db: sqlite3.Connection, row: sqlite3.Row, result: str | None, now: float) -> str | None:
        try:
            value = json.loads(result or "")
        except (TypeError, ValueError) as exc:
            raise StateConflict("completed result is not valid JSON") from exc
        if not isinstance(value, dict) or not isinstance(value.get("text"), str) or not value["text"]:
            raise StateConflict("completed result must include a nonempty text reply")
        token = value.get("ack_token")
        if token is not None and (not isinstance(token, str) or not token):
            raise StateConflict("invalid provider acknowledgement token")
        db.execute("""INSERT INTO deliveries(delivery_id,message_id,correlation_id,from_team,from_agent,
            to_team,to_agent,content,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            ("reply:" + row["message_id"], row["message_id"], row["correlation_id"],
             row["recipient_team"], row["recipient_agent"], row["sender_team"], row["sender_agent"],
             value["text"], "queued", now, now))
        return token

    def _queue_terminal(self, db: sqlite3.Connection, row: sqlite3.Row, state: str, result: str | None, now: float) -> str | None:
        try:
            value = json.loads(result or "{}")
        except (TypeError, ValueError) as exc:
            raise StateConflict("terminal result is not valid JSON") from exc
        if not isinstance(value, dict):
            raise StateConflict("terminal result must be an object")
        token = value.get("ack_token")
        if token is not None and (not isinstance(token, str) or not token):
            raise StateConflict("invalid provider acknowledgement token")
        public = {key: value[key] for key in ("text", "reason", "stop_reason", "code", "error") if key in value}
        public["state"] = state
        db.execute("""INSERT INTO deliveries(delivery_id,message_id,correlation_id,from_team,from_agent,
            to_team,to_agent,content,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            ("terminal:" + row["message_id"], row["message_id"], row["correlation_id"],
             row["recipient_team"], row["recipient_agent"], row["sender_team"], row["sender_agent"],
             _json(public), "queued", now, now))
        return token

    def delivery(self, delivery_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
        return dict(row) if row else None

    def unknown_delivery_ids(self) -> list[str]:
        rows = self.db.execute("SELECT delivery_id FROM deliveries WHERE state='unknown' ORDER BY rowid").fetchall()
        return [row["delivery_id"] for row in rows]

    def begin_next_delivery(self) -> dict | None:
        with self._transaction() as db:
            row = db.execute("""SELECT q.* FROM deliveries q WHERE q.state='queued' AND NOT EXISTS (
                SELECT 1 FROM deliveries u WHERE u.state='unknown' AND u.to_team=q.to_team AND u.to_agent=q.to_agent
                AND u.rowid<q.rowid
                ) ORDER BY q.rowid LIMIT 1""").fetchone()
            if row is None:
                return None
            db.execute("UPDATE deliveries SET state='unknown',updated_at=? WHERE delivery_id=?", (time.time(), row["delivery_id"]))
            return dict(row)

    def finish_delivery(self, delivery_id: str, *, outcome: str, wake_state: str = "unknown") -> None:
        if outcome not in {"persisted", "failed-before-write"} or wake_state not in {"woken", "queued-for-active", "cold", "failed", "unknown"}:
            raise ValueError("unsupported delivery or wake outcome")
        with self._transaction() as db:
            row = db.execute("SELECT state FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
            if row is None or row["state"] != "unknown":
                raise StateConflict("delivery is not in progress")
            state = "persisted" if outcome == "persisted" else "queued"
            db.execute("UPDATE deliveries SET state=?,wake_state=?,updated_at=? WHERE delivery_id=?", (state, wake_state, time.time(), delivery_id))

    def transition(self, lease: ChannelLease, message_id: str, *, expected: str, target: str, result: str | None = None) -> None:
        allowed = {("sending", "accepted"), ("sending", "awaiting-input"), ("sending", "completed"),
                   ("sending", "interrupted"), ("sending", "failed"), ("sending", "send-unknown"), ("sending", "failed-before-send"),
                   # The provider proved nothing was typed and the refusal only meant "not now".
                   ("sending", "queued"),
                   ("accepted", "awaiting-input"), ("accepted", "completed"), ("accepted", "interrupted"), ("accepted", "failed"), ("accepted", "send-unknown"),
                   ("awaiting-input", "accepted"), ("awaiting-input", "send-unknown"),
                   # Repair only: an uncertain job resolved from verified provider evidence, never by resending.
                   ("send-unknown", "completed"), ("send-unknown", "failed")}
        if (expected, target) not in allowed:
            raise ValueError("unsupported state transition")
        with self._transaction() as db:
            row = self._leased(lease, message_id)
            if row["state"] != expected:
                raise StateConflict("unexpected job state")
            if row["continuation_of"] and expected == "sending" and target in {"accepted", "awaiting-input", "completed", "interrupted", "failed"}:
                raise StateConflict("use accept_continuation for a continuation")
            now = time.time()
            token = self._queue_final(db, row, result, now) if target == "completed" else (
                self._queue_terminal(db, row, target, result, now) if target in {"interrupted", "failed", "failed-before-send"} else None)
            db.execute("UPDATE jobs SET state=?,result=?,provider_ack_state=?,provider_ack_token=?,updated_at=? WHERE message_id=?",
                       (target, result, "pending" if token else "none", token, now, message_id))

    def accept_continuation(self, lease: ChannelLease, message_id: str, *, outcome: str = "accepted", result: str | None = None) -> None:
        if outcome not in {"accepted", "awaiting-input", "completed", "interrupted", "failed"}:
            raise ValueError("unsupported continuation outcome")
        with self._transaction() as db:
            child = self._leased(lease, message_id)
            if child["state"] != "sending" or not child["continuation_of"]:
                raise StateConflict("continuation is not being sent")
            parent = self._leased(lease, child["continuation_of"])
            if parent["state"] != "awaiting-input":
                raise StateConflict("original job is not awaiting input")
            now = time.time()
            token = self._queue_final(db, parent, result, now) if outcome == "completed" else (
                self._queue_terminal(db, parent, outcome, result, now) if outcome in {"interrupted", "failed"} else None)
            db.execute("UPDATE jobs SET state='completed',updated_at=? WHERE message_id=?", (now, message_id))
            db.execute("UPDATE jobs SET state=?,result=?,provider_ack_state=?,provider_ack_token=?,updated_at=? WHERE message_id=?",
                       (outcome, result, "pending" if token else "none", token, now, parent["message_id"]))

    def begin_acknowledgement(self, lease: ChannelLease, message_id: str) -> str:
        with self._transaction() as db:
            row = self._leased(lease, message_id)
            if row["state"] not in {"completed", "interrupted", "failed", "failed-before-send"} or row["provider_ack_state"] != "pending" or not row["provider_ack_token"]:
                raise StateConflict("provider result is not awaiting acknowledgement")
            db.execute("UPDATE jobs SET provider_ack_state='unknown',updated_at=? WHERE message_id=?", (time.time(), message_id))
            return row["provider_ack_token"]

    def finish_acknowledgement(self, lease: ChannelLease, message_id: str) -> None:
        with self._transaction() as db:
            row = self._leased(lease, message_id)
            if row["state"] not in {"completed", "interrupted", "failed", "failed-before-send"} or row["provider_ack_state"] != "unknown":
                raise StateConflict("provider acknowledgement is not in progress")
            db.execute("UPDATE jobs SET provider_ack_state='done',updated_at=? WHERE message_id=?", (time.time(), message_id))

    def recover_uncertain_sends(self, lease: ChannelLease) -> int:
        if not lease.active or lease.handle.closed:
            raise StateConflict("channel ownership is not active")
        with self._transaction() as db:
            rows = db.execute("""SELECT * FROM jobs WHERE provider=? AND external_id=?
                AND (state='sending' OR provider_ack_state='unknown')""", (lease.identity.provider, lease.identity.external_id)).fetchall()
            now = time.time()
            changed = 0
            for row in rows:
                phase = "send" if row["state"] == "sending" else "acknowledge"
                if phase == "send":
                    db.execute("UPDATE jobs SET state='send-unknown',updated_at=? WHERE message_id=?", (now, row["message_id"]))
                    changed += 1
                event_id = f"runtime-error:{row['message_id']}:{phase}"
                payload = _json({"code": "interrupted-uncertain", "phase": phase, "retryable": False})
                db.execute("INSERT OR IGNORE INTO events(event_id,message_id,correlation_id,kind,payload,created_at) VALUES(?,?,?,?,?,?)",
                           (event_id, row["message_id"], row["correlation_id"], "provider.error", payload, now))
                db.execute("INSERT OR IGNORE INTO repairs(event_id,provider,external_id,message_id,state,updated_at) VALUES(?,?,?,?,?,?)",
                           (event_id, row["provider"], row["external_id"], row["message_id"], "queued", now))
            return changed

    def begin_next_repair(self) -> dict | None:
        with self._transaction() as db:
            row = db.execute("""SELECT r.*, e.payload, j.correlation_id, j.sender_team, j.sender_agent
                FROM repairs r JOIN events e ON e.event_id=r.event_id JOIN jobs j ON j.message_id=r.message_id
                WHERE r.state='queued' ORDER BY r.rowid LIMIT 1""").fetchone()
            if row is None:
                return None
            db.execute("UPDATE repairs SET state='unknown',updated_at=? WHERE event_id=?", (time.time(), row["event_id"]))
            return dict(row)

    def finish_repair_assignment(self, event_id: str, agent: str) -> None:
        if not agent:
            raise ValueError("assigned repair agent is required")
        with self._transaction() as db:
            row = db.execute("SELECT state FROM repairs WHERE event_id=?", (event_id,)).fetchone()
            if row is None or row["state"] != "unknown":
                raise StateConflict("repair assignment is not in progress")
            db.execute("UPDATE repairs SET state='assigned',assigned_agent=?,updated_at=? WHERE event_id=?", (agent, time.time(), event_id))

    def begin_permission_response(self, message_id: str, event_id: str, option_id: str, *, sender_team: str, sender_agent: str) -> tuple[bool, str]:
        with self._transaction() as db:
            job = db.execute("SELECT * FROM jobs WHERE message_id=?", (message_id,)).fetchone()
            event = db.execute("SELECT * FROM events WHERE event_id=? AND message_id=?", (event_id, message_id)).fetchone()
            if not job or (job["sender_team"], job["sender_agent"]) != (sender_team, sender_agent):
                raise StateConflict("permission response sender does not own job")
            route = db.execute("""SELECT attached,team,agent,route_generation FROM agent_projections
                WHERE provider=? AND external_id=? AND team=? AND agent=?""",
                (job["provider"], job["external_id"], job["recipient_team"], job["recipient_agent"])).fetchone()
            if (not route or not route["attached"] or (route["team"], route["agent"]) != (job["recipient_team"], job["recipient_agent"])
                    or route["route_generation"] != job["route_generation"]):
                raise StateConflict("permission job's original attachment changed or requires reconciliation")
            grant = _grant(db, job["provider"], job["external_id"], job["recipient_team"], job["recipient_agent"], job["sender_team"])
            if (not grant or grant["route_generation"] != job["route_generation"]
                    or grant["grant_generation"] != job["grant_generation"]):
                raise StateConflict("permission job's grant changed or requires reconciliation")
            if not event or event["kind"] != "permission_request":
                raise StateConflict("permission request does not match this job")
            payload = json.loads(event["payload"])
            if payload.get("request_id") != event_id or not any(isinstance(option, dict) and option.get("optionId") == option_id for option in payload.get("options", [])):
                raise StateConflict("permission option does not match request")
            prior = db.execute("SELECT * FROM permission_responses WHERE event_id=?", (event_id,)).fetchone()
            if prior:
                if prior["option_id"] != option_id:
                    raise IdempotencyConflict("permission already has a different decision")
                return False, prior["state"]
            if job["state"] not in {"sending", "accepted", "awaiting-input"}:
                raise StateConflict("permission request is no longer pending")
            db.execute("INSERT INTO permission_responses(event_id,option_id,state,updated_at) VALUES(?,?,?,?)",
                       (event_id, option_id, "unknown", time.time()))
            return True, "unknown"

    def finish_permission_response(self, event_id: str, *, state: str) -> None:
        if state not in {"completed", "unsupported"}:
            raise ValueError("unsupported permission result")
        with self._transaction() as db:
            row = db.execute("SELECT state FROM permission_responses WHERE event_id=?", (event_id,)).fetchone()
            if row is None or row["state"] != "unknown":
                raise StateConflict("permission response is not in progress")
            db.execute("UPDATE permission_responses SET state=?,updated_at=? WHERE event_id=?", (state, time.time(), event_id))

    def record_event(self, message_id: str, *, event_id: str, correlation_id: str, kind: str, payload: dict) -> bool:
        encoded = _json(payload)
        with self._transaction() as db:
            job = db.execute("SELECT * FROM jobs WHERE message_id=?", (message_id,)).fetchone()
            if not job or job["correlation_id"] != correlation_id:
                raise StateConflict("event does not match job correlation")
            previous = db.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
            if previous:
                if (previous["message_id"], previous["correlation_id"], previous["kind"], previous["payload"]) != (message_id, correlation_id, kind, encoded):
                    raise IdempotencyConflict("event id is bound to different content")
                return False
            now = time.time()
            db.execute("INSERT INTO events(event_id,message_id,correlation_id,kind,payload,created_at) VALUES(?,?,?,?,?,?)", (event_id, message_id, correlation_id, kind, encoded, now))
            if kind == "provider.error":
                db.execute("INSERT OR IGNORE INTO repairs(event_id,provider,external_id,message_id,state,updated_at) VALUES(?,?,?,?,?,?)",
                           (event_id, job["provider"], job["external_id"], message_id, "queued", now))
            content = None
            if kind in {"progress", "input-request", "permission-request"} and isinstance(payload.get("text"), str):
                content = payload["text"]
            elif kind == "permission_request":
                content = _json({"kind": kind, "message_id": message_id, "correlation_id": correlation_id, **payload})
            if content:
                db.execute("""INSERT INTO deliveries(delivery_id,message_id,correlation_id,from_team,from_agent,
                    to_team,to_agent,content,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    ("event:" + event_id, message_id, correlation_id, job["recipient_team"], job["recipient_agent"],
                     job["sender_team"], job["sender_agent"], content, "queued", now, now))
        return True
