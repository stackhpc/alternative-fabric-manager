# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""The fabric's desired state, and the jobs that apply it"""

import datetime
import enum
import os
import threading

import sqlalchemy as sa
from sqlalchemy import orm
from sqlalchemy.dialects import mysql

# UTC timestamps, to the microsecond on MariaDB too, whose DATETIME has
# whole seconds unless asked otherwise
# Counters that every request raises: 64-bit, so that none overflows in a
# cluster's life (see specs/ha.md). SQLite's INTEGER is 64-bit already, and
# only an INTEGER primary key autoincrements there.
Counter = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

Timestamp = sa.DateTime(timezone=True).with_variant(
    mysql.DATETIME(fsp=6), "mysql", "mariadb"
)
# Each database call's timeout, in seconds: a call blocked on an
# unreachable database must not hold up its loop (see specs/ha.md)
CALL_TIMEOUT = 3
# How long a session on SQLite waits for another thread's to close
SQLITE_SESSION_WAIT = 60
# MariaDB's error for a variable the server doesn't have
UNKNOWN_SYSTEM_VARIABLE = 1193
# ER_LOCK_DEADLOCK, which Galera also answers a certification conflict with
DEADLOCK = 1213


class Base(orm.DeclarativeBase):
    pass


class Network(Base):
    """A Neutron network: a VLAN network has its own partition, a flat
    network (pkey None) shares the default partition"""

    __tablename__ = "networks"

    id: orm.Mapped[str] = orm.mapped_column(sa.String(36), primary_key=True)
    pkey: orm.Mapped[int | None] = orm.mapped_column(unique=True, nullable=True)
    name: orm.Mapped[str] = orm.mapped_column(sa.String(255), default="")
    # Neutron's revision_number, the highest it was set at (see specs/ha.md,
    # Late requests)
    revision: orm.Mapped[int | None] = orm.mapped_column(sa.BigInteger, nullable=True)


class Port(Base):
    """A Neutron port, whose GUID is a full member of its network's
    partition"""

    __tablename__ = "ports"

    id: orm.Mapped[str] = orm.mapped_column(sa.String(36), primary_key=True)
    network_id: orm.Mapped[str] = orm.mapped_column(
        sa.ForeignKey("networks.id", ondelete="CASCADE"), index=True
    )
    # As 16 hex digits: a GUID often has its top bit set, which no SQL
    # integer type holds unsigned.
    # Unique: a GUID in two networks' partitions would be on both.
    guid: orm.Mapped[str] = orm.mapped_column(sa.String(16), unique=True)
    host: orm.Mapped[str] = orm.mapped_column(sa.String(255), default="")
    revision: orm.Mapped[int | None] = orm.mapped_column(sa.BigInteger, nullable=True)
    # Its binding:vnic_type as networking-mlnx sent it, such as direct for a
    # virtual function, which a grant on a partial check is judged by (see
    # specs/ha.md, While a switch is missing); None for a port recorded
    # before it was kept. Nullable, so that the previous version, which
    # doesn't write it, can share the database during a rolling upgrade.
    vnic_type: orm.Mapped[str | None] = orm.mapped_column(sa.String(64), nullable=True)


class NativePkey(Base):
    """A pkey set through UFM's native API (specs/native-pkeys.md)"""

    __tablename__ = "native_pkeys"

    pkey: orm.Mapped[int] = orm.mapped_column(primary_key=True, autoincrement=False)
    name: orm.Mapped[str] = orm.mapped_column(sa.String(255), default="")
    ip_over_ib: orm.Mapped[bool] = orm.mapped_column(default=True)
    # Kept until a sweep shows it gone
    removing: orm.Mapped[bool] = orm.mapped_column(default=False)
    # The generation it was last created or added to at
    generation: orm.Mapped[int] = orm.mapped_column(Counter, default=0)
    # Its deletion's job
    job_id: orm.Mapped[int | None] = orm.mapped_column(Counter, nullable=True)


class NativeMember(Base):
    """A GUID's membership of a native pkey"""

    __tablename__ = "native_members"

    pkey: orm.Mapped[int] = orm.mapped_column(
        sa.ForeignKey("native_pkeys.pkey", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    # As Port.guid, but in as many pkeys as it's added to
    guid: orm.Mapped[str] = orm.mapped_column(
        sa.String(16), primary_key=True, index=True
    )
    # "full" or "limited", as last asked for
    membership: orm.Mapped[str] = orm.mapped_column(sa.String(16))
    # The last one known to be applied before the latest change
    held: orm.Mapped[str | None] = orm.mapped_column(sa.String(16), nullable=True)
    index0: orm.Mapped[bool] = orm.mapped_column(default=False)
    removing: orm.Mapped[bool] = orm.mapped_column(default=False)
    # Its latest change's job
    job_id: orm.Mapped[int | None] = orm.mapped_column(Counter, nullable=True)


def tenant_guids(session):
    """The GUIDs, as text, of the ports that either API put in a partition"""
    return set(session.scalars(sa.select(Port.guid))) | set(
        session.scalars(sa.select(NativeMember.guid))
    )


class JobStatus(str, enum.Enum):
    # The values networking-mlnx reads. Anything other than Pending,
    # Running and Completed fails the request.
    PENDING = "Pending"
    RUNNING = "Running"
    COMPLETED = "Completed"
    FAILED = "Failed"


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


class Job(Base):
    """A change to the desired state, which completes once OpenSM has
    applied it"""

    __tablename__ = "jobs"

    id: orm.Mapped[int] = orm.mapped_column(Counter, primary_key=True)
    status: orm.Mapped[JobStatus] = orm.mapped_column(
        sa.Enum(JobStatus, native_enum=False, length=16),
        default=JobStatus.PENDING,
        index=True,
    )
    operation: orm.Mapped[str] = orm.mapped_column(sa.String(64))
    object_id: orm.Mapped[str] = orm.mapped_column(sa.String(36))
    # The first generation of the state that includes the change
    generation: orm.Mapped[int] = orm.mapped_column(Counter, default=0, index=True)
    # What must hold in a swept partitions file for the job to complete, as
    # JSON (see effects.py)
    effect: orm.Mapped[str] = orm.mapped_column(sa.Text, default="{}")
    deadline: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )
    error: orm.Mapped[str] = orm.mapped_column(sa.Text, default="")
    created_at: orm.Mapped[datetime.datetime] = orm.mapped_column(
        Timestamp, default=_now
    )
    finished_at: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )


class Tombstone(Base):
    """A deleted network or port, so that a late request for it is refused
    (see specs/ha.md, Late requests)"""

    __tablename__ = "tombstones"

    kind: orm.Mapped[str] = orm.mapped_column(sa.String(16), primary_key=True)
    object_id: orm.Mapped[str] = orm.mapped_column(sa.String(64), primary_key=True)
    # The highest revision it was set at, live or deferred, and the highest
    # it was deleted at
    set_revision: orm.Mapped[int | None] = orm.mapped_column(
        sa.BigInteger, nullable=True
    )
    deleted_revision: orm.Mapped[int | None] = orm.mapped_column(
        sa.BigInteger, nullable=True
    )
    deleted_at: orm.Mapped[datetime.datetime] = orm.mapped_column(
        Timestamp, default=_now, index=True
    )


class Quarantine(Base):
    """A network or port left out of the partitions file, because it broke
    a render or OpenSM's parse of it, until its next change"""

    __tablename__ = "quarantine"

    kind: orm.Mapped[str] = orm.mapped_column(sa.String(16), primary_key=True)
    object_id: orm.Mapped[str] = orm.mapped_column(sa.String(64), primary_key=True)
    reason: orm.Mapped[str] = orm.mapped_column(sa.Text, default="")


class Deferred(Base):
    """A request that waits for another object to give up its pkey or GUID

    networking-mlnx orders requests per object only, so a network that
    reuses a deleted network's VLAN, or a port that takes over a deleted
    port's GUID, can arrive before the deletion. The request waits, with
    its job, until the deletion arrives or the job's deadline passes.
    """

    __tablename__ = "deferred"

    kind: orm.Mapped[str] = orm.mapped_column(sa.String(16), primary_key=True)
    object_id: orm.Mapped[str] = orm.mapped_column(sa.String(64), primary_key=True)
    job_id: orm.Mapped[int] = orm.mapped_column(Counter, sa.ForeignKey("jobs.id"))
    # The request's values, as JSON
    data: orm.Mapped[str] = orm.mapped_column(sa.Text)


class Applied(Base):
    """What OpenSM last swept: one row"""

    __tablename__ = "applied"

    id: orm.Mapped[int] = orm.mapped_column(primary_key=True, default=1)
    generation: orm.Mapped[int] = orm.mapped_column(Counter, default=0)
    # The leader's term when it swept, and whether a check since saw another
    # master, so that every instance can judge jobs (see specs/ha.md)
    term: orm.Mapped[int] = orm.mapped_column(default=0)
    contested: orm.Mapped[bool] = orm.mapped_column(default=False)
    body: orm.Mapped[str] = orm.mapped_column(sa.Text, default="")
    # Which network each partition, and which port each membership, of the
    # body comes from, as JSON (see partitions.attribute())
    attribution: orm.Mapped[str] = orm.mapped_column(sa.Text, default="{}")
    # GUIDs whose pkey tables OpenSM couldn't set in that sweep, and switch
    # ports whose partition enforcement it cleared, as JSON lists
    pkey_errors: orm.Mapped[str] = orm.mapped_column(sa.Text, default="[]")
    enforcement_errors: orm.Mapped[str] = orm.mapped_column(sa.Text, default="[]")
    # The last fabric check
    check_ok: orm.Mapped[bool] = orm.mapped_column(default=False)
    check_time: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )
    check_detail: orm.Mapped[str] = orm.mapped_column(sa.Text, default="")
    # While a switch is missing (specs/ha.md). Each is nullable or has a
    # server default, so that the previous version, which doesn't write
    # them, can share the database during a rolling upgrade.
    # Whether the last check was partial: it failed only because expected
    # switches are missing; and the open grants' GUIDs it placed where the
    # last scan before the sweep had them, as a JSON list
    check_partial: orm.Mapped[bool] = orm.mapped_column(
        default=False, server_default=sa.false()
    )
    check_placed: orm.Mapped[str | None] = orm.mapped_column(sa.Text, nullable=True)
    # The expected switches the last check found missing, as a JSON list
    missing_switches: orm.Mapped[str | None] = orm.mapped_column(sa.Text, nullable=True)
    # Whether a check found expected switches missing and no sweep has been
    # made since a check passed after it: until one has, no job completes
    # in full, and a takeover inherits it
    missing: orm.Mapped[bool] = orm.mapped_column(
        default=False, server_default=sa.false()
    )
    # Recorded with each sweep: where the last scan before it placed the
    # GUIDs of the sweep's open grants, and that scan's mark in OpenSM's
    # log of sweep starts, as JSON
    placements: orm.Mapped[str | None] = orm.mapped_column(sa.Text, nullable=True)
    # The possibly held memberships, the latest body's, and whether an
    # expected switch was removed since the map was last reset, as JSON
    held: orm.Mapped[str | None] = orm.mapped_column(sa.Text, nullable=True)
    # The term of the leader that last wrote held, which every leader's
    # write of it compares and sets
    held_term: orm.Mapped[int] = orm.mapped_column(default=0, server_default="0")
    # Where the check runs ibswitches: the adapter ports the last passing
    # check's ibnetdiscover scan found, and the switch port each is cabled
    # to, as JSON, for the virtual functions placed by their hosts' ports
    adapter_links: orm.Mapped[str | None] = orm.mapped_column(sa.Text, nullable=True)


class ExpectedSwitch(Base):
    """A switch that a complete fabric has, as the manager recorded it once
    the fabric was stable, or an operator confirmed (specs/zero-touch.md)"""

    __tablename__ = "expected_switches"

    guid: orm.Mapped[str] = orm.mapped_column(sa.String(16), primary_key=True)
    # Written by the previous version, which didn't expect a switch the
    # prober found for the first time until a later --confirm-fabric found
    # it again. Kept for that version during a rolling upgrade; this one
    # ignores it, and writes it false. With a server default, so that a
    # version without it can still add rows.
    pending: orm.Mapped[bool] = orm.mapped_column(
        default=False, server_default=sa.false()
    )
    # Its node GUID, from the prober's NodeInfo or ibswitches' own, kept
    # beside the GUID it was recorded by, which is the switch's port 0 GUID
    # with per-port M_Key rows: when the source of the list changes, each
    # switch is translated by it, both ways. Nullable, so that the previous
    # version, which doesn't write it, can share the database.
    node_guid: orm.Mapped[str | None] = orm.mapped_column(sa.String(16), nullable=True)


class Lease(Base):
    """Which instance leads, and runs OpenSM: one row (see specs/ha.md)"""

    __tablename__ = "lease"

    id: orm.Mapped[int] = orm.mapped_column(primary_key=True, default=1)
    holder_node: orm.Mapped[str] = orm.mapped_column(sa.String(255), default="")
    holder_uuid: orm.Mapped[str] = orm.mapped_column(sa.String(36), default="")
    # Only goes up; every leader's write to the database is a compare-and-set
    # on it
    term: orm.Mapped[int] = orm.mapped_column(default=0)
    # The holder bumps it to renew; others watch it for expiry.
    counter: orm.Mapped[int] = orm.mapped_column(sa.BigInteger, default=0)
    released: orm.Mapped[bool] = orm.mapped_column(default=True)
    moved_at: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )
    # The freeze: "", "requested", "frozen" or "ending"
    freeze_state: orm.Mapped[str] = orm.mapped_column(sa.String(16), default="")
    freeze_term: orm.Mapped[int] = orm.mapped_column(default=0)
    freeze_by: orm.Mapped[str] = orm.mapped_column(sa.String(255), default="")
    freeze_at: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )
    # A request's deadline for the leader's acknowledgement
    freeze_request_deadline: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )
    freeze_expires: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )
    # An operator's confirmation that the holder's OpenSM can't act, for a
    # takeover that ends a freeze the leader never acknowledged: the term
    confirmed_term: orm.Mapped[int] = orm.mapped_column(default=0)


class TargetEntry(Base):
    """An instance that may have run OpenSM since the last verified stop"""

    __tablename__ = "target_entries"

    node: orm.Mapped[str] = orm.mapped_column(sa.String(255), primary_key=True)
    instance_uuid: orm.Mapped[str] = orm.mapped_column(sa.String(36), primary_key=True)
    term: orm.Mapped[int] = orm.mapped_column()
    # A frozen leader's entry: its watchdog lease is held, so the unconfirmed
    # wait doesn't stop its OpenSM, and it leaves only verified or confirmed
    held: orm.Mapped[bool] = orm.mapped_column(default=False)


class Node(Base):
    """A manager instance's node, as it registers and heartbeats"""

    __tablename__ = "nodes"

    name: orm.Mapped[str] = orm.mapped_column(sa.String(255), primary_key=True)
    instance_uuid: orm.Mapped[str] = orm.mapped_column(sa.String(36), default="")
    heartbeat: orm.Mapped[int] = orm.mapped_column(sa.BigInteger, default=0)
    config_hash: orm.Mapped[str] = orm.mapped_column(sa.String(64), default="")
    # Expected switches it reaches from its own port
    reach: orm.Mapped[int] = orm.mapped_column(default=0)
    # Its adapters' node GUIDs, as a JSON list of hex strings
    adapters: orm.Mapped[str] = orm.mapped_column(sa.Text, default="[]")
    # Its physical functions' port GUIDs, as a JSON list of 16 hex digits
    # each, from the last probe that found any (see specs/ha.md, The
    # secured profile). Nullable, so that the previous version, which
    # doesn't write it, can share the database during a rolling upgrade.
    port_guids: orm.Mapped[str | None] = orm.mapped_column(sa.Text, nullable=True)
    # Its OpenSM verified stopped: by which instance, at which lease term
    verified_stop_uuid: orm.Mapped[str] = orm.mapped_column(sa.String(36), default="")
    verified_stop_term: orm.Mapped[int] = orm.mapped_column(default=-1)
    # Stopped cleanly, so not a live candidate
    stopped: orm.Mapped[bool] = orm.mapped_column(default=False)


class Secret(Base):
    """Keys that every OpenSM of the fabric must share, kept across restarts"""

    __tablename__ = "secrets"

    name: orm.Mapped[str] = orm.mapped_column(sa.String(64), primary_key=True)
    value: orm.Mapped[str] = orm.mapped_column(sa.String(255))


class State(Base):
    """Counters and settings kept across restarts"""

    __tablename__ = "state"

    name: orm.Mapped[str] = orm.mapped_column(sa.String(64), primary_key=True)
    value: orm.Mapped[int] = orm.mapped_column(Counter, default=0)
    # For a setting that isn't a number, such as the per-port M_Key base's
    # fingerprint. Nullable, so that the previous version, which doesn't
    # write it, can share the database during a rolling upgrade.
    text: orm.Mapped[str | None] = orm.mapped_column(sa.String(255), nullable=True)


class FabricPort(Base):
    """A port OpenSM's cache listed, and which M_Key it holds: never the key
    itself (see specs/secured-profile.md, Per-port M_Keys)"""

    __tablename__ = "fabric_ports"

    # The port GUID, as 16 lower-case hex digits, as Port.guid
    guid: orm.Mapped[str] = orm.mapped_column(sa.String(16), primary_key=True)
    # Its node's GUID; a switch's ports share its port 0's GUID
    node_guid: orm.Mapped[str | None] = orm.mapped_column(sa.String(16), nullable=True)
    # As its NodeInfo said: None until it answers one
    switch: orm.Mapped[bool | None] = orm.mapped_column(nullable=True)
    # m_key, derived or unknown
    holds: orm.Mapped[str] = orm.mapped_column(sa.String(16), default="unknown")
    # Its ProtectBits were 0 at the last Get, so it answers any key
    lapsed: orm.Mapped[bool] = orm.mapped_column(default=False)
    reachable: orm.Mapped[bool] = orm.mapped_column(default=False)
    # An operator released it (--release-port), until it next answers its key
    released: orm.Mapped[bool] = orm.mapped_column(default=False)
    last_seen: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )


class FabricLink(Base):
    """A link as OpenSM's neighbors file has it, from its local (GUID, port)
    to its peer's; each direction is a row of its own"""

    __tablename__ = "fabric_links"

    guid: orm.Mapped[str] = orm.mapped_column(sa.String(16), primary_key=True)
    port: orm.Mapped[int] = orm.mapped_column(primary_key=True, autoincrement=False)
    peer_guid: orm.Mapped[str] = orm.mapped_column(sa.String(16))
    peer_port: orm.Mapped[int] = orm.mapped_column()
    last_seen: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )


class HostPort(Base):
    """A hypervisor's physical port, learnt at a passing check from OpenSM's
    virtualization dump: a vport of it was a virtual function's port bound
    to the host. A virtual function whose vport doesn't exist yet is placed
    by them (specs/ha.md, Where a port is)."""

    __tablename__ = "host_ports"

    # The physical port's GUID, as 16 lower-case hex digits: one host's at a
    # time, the last it was learnt for
    guid: orm.Mapped[str] = orm.mapped_column(sa.String(16), primary_key=True)
    host: orm.Mapped[str] = orm.mapped_column(sa.String(255), index=True)
    learnt: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )


class KnownSMPort(Base):
    """A port whose SM may hold the fabric's keys, so that OpenSM ignoring an
    SM there contests the fabric (specs/secured-profile.md, Allowed SM
    GUIDs, The fabric check). Kept when it's no longer this host's: its
    old host's files still hold the keys."""

    __tablename__ = "known_sm_ports"

    # The port GUID, as 16 lower-case hex digits
    guid: orm.Mapped[str] = orm.mapped_column(sa.String(16), primary_key=True)
    # This host's physical port, as the last start's probe found it, which
    # can't be dropped; otherwise an operator recorded it, or a probe no
    # longer finds it
    own: orm.Mapped[bool] = orm.mapped_column(default=False, server_default=sa.false())
    recorded: orm.Mapped[datetime.datetime | None] = orm.mapped_column(
        Timestamp, nullable=True
    )


# Columns added to existing tables since the first release, until the
# schema is managed by Alembic
_ADDED_COLUMNS = {
    "applied": {
        "term": "INTEGER NOT NULL DEFAULT 0",
        "contested": "BOOLEAN NOT NULL DEFAULT 0",
        "check_partial": "BOOLEAN NOT NULL DEFAULT 0",
        "check_placed": "TEXT",
        "missing_switches": "TEXT",
        "missing": "BOOLEAN NOT NULL DEFAULT 0",
        "placements": "TEXT",
        "held": "TEXT",
        "held_term": "INTEGER NOT NULL DEFAULT 0",
        "adapter_links": "TEXT",
    },
    "nodes": {
        "port_guids": "TEXT",
    },
    "networks": {
        "revision": "INTEGER",
    },
    "ports": {
        "revision": "INTEGER",
        "vnic_type": "VARCHAR(64)",
    },
    "jobs": {
        "generation": "INTEGER NOT NULL DEFAULT 0",
        "effect": "TEXT NOT NULL DEFAULT '{}'",
        "deadline": "DATETIME",
    },
    "state": {
        "text": "VARCHAR(255)",
    },
    "expected_switches": {
        "pending": "BOOLEAN NOT NULL DEFAULT 0",
        "node_guid": "VARCHAR(16)",
    },
}


def _upgrade(engine):
    """Add the columns an older database lacks

    Jobs from before effects existed can't be judged, so the open ones fail,
    and networking-mlnx sends their requests again.
    """
    inspector = sa.inspect(engine)
    missing = {
        table: [
            name
            for name in columns
            if name not in {c["name"] for c in inspector.get_columns(table)}
        ]
        for table, columns in _ADDED_COLUMNS.items()
    }
    with engine.begin() as connection:
        for table, names in missing.items():
            for name in names:
                definition = _ADDED_COLUMNS[table][name]
                connection.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
                )
        # create_all() leaves existing tables' indexes alone.
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_jobs_generation ON jobs (generation)"
        )
        if "effect" in missing["jobs"]:
            connection.execute(
                sa.update(Job.__table__)
                .where(
                    Job.__table__.c.status.in_([JobStatus.PENDING, JobStatus.RUNNING])
                )
                .values(status=JobStatus.FAILED, error="Superseded by an upgrade")
            )


def is_conflict(error):
    """Whether a database error is a certain abort that racing with another
    writer explains, so that running the transaction again is safe: a
    deadlock, as Galera reports a certification conflict, or a constraint
    violation (see specs/ha.md, Galera specifics)"""
    if isinstance(error, sa.exc.IntegrityError):
        return True
    return isinstance(error, sa.exc.DBAPIError) and getattr(error.orig, "args", ())[
        :1
    ] == (DEADLOCK,)


class NotServing(Exception):
    """The Galera node can't serve: not in a Primary component, or not
    ready (see specs/ha.md, Galera specifics)"""


# wsrep_sync_wait's bits for reads, updates and deletes, and inserts
SYNC_WAIT = 7


def check_serving(session):
    """Raise NotServing unless the session's Galera node is in a Primary
    component and ready; a single server, or SQLite, always serves. Whether
    it has caught up is the causal wait's job (SYNC_WAIT), which every
    statement makes."""
    if session.get_bind().dialect.name == "sqlite":
        return
    # This SELECT waits causally too, but it is not what keeps a request
    # from reading a lagging node's older state: every statement's own wait
    # is, SYNC_WAIT, the generation bump's above all. Neither is removable.
    try:
        wsrep_on = session.scalar(sa.text("SELECT @@wsrep_on"))
    except sa.exc.DBAPIError as e:
        session.rollback()
        if UNKNOWN_SYSTEM_VARIABLE in getattr(e.orig, "args", ())[:1]:
            return
        raise NotServing(f"Can't tell whether the node serves: {e}") from e
    if not wsrep_on:
        return
    try:
        rows = dict(
            session.execute(
                sa.text(
                    "SHOW STATUS WHERE Variable_name IN "
                    "('wsrep_cluster_status', 'wsrep_ready')"
                )
            ).all()
        )
    except sa.exc.DBAPIError as e:
        session.rollback()
        raise NotServing(f"Can't tell whether the node serves: {e}") from e
    if not rows:
        return
    if rows.get("wsrep_cluster_status") != "Primary" or rows.get("wsrep_ready") != "ON":
        raise NotServing(
            f"Galera node is {rows.get('wsrep_cluster_status')}, "
            f"ready {rows.get('wsrep_ready')}"
        )


class SchemaError(Exception):
    """The database's schema isn't the one this version needs"""


def _alembic_config(url):
    from alembic.config import Config

    config = Config()
    config.set_main_option(
        "script_location", os.path.join(os.path.dirname(__file__), "migrations")
    )
    # Alembic's options are interpolated, so a literal % must be doubled.
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def upgrade(url):
    """Bring a server database's schema up to date, at deploy time"""
    from alembic import command

    command.upgrade(_alembic_config(url), "head")


def _check_schema(engine):
    """Refuse a server database whose schema isn't this version's"""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    head = ScriptDirectory.from_config(
        _alembic_config(engine.url.render_as_string(hide_password=False))
    ).get_current_head()
    with engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    if current != head:
        raise SchemaError(
            f"The database's schema is at {current or 'nothing'}, not {head}: "
            "run alternative-fabric-manager --db-upgrade"
        )


def _make_server_engine(url, call_timeout=CALL_TIMEOUT):
    """An engine for MariaDB or Galera"""
    timeout = max(1, int(call_timeout))
    engine = sa.create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=3600,
        connect_args={
            "connect_timeout": timeout,
            "read_timeout": timeout,
            "write_timeout": timeout,
        },
    )

    @sa.event.listens_for(engine, "connect")
    def _session_settings(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("SET SESSION time_zone = '+00:00'")
        # Every statement waits until this Galera node has applied what the
        # cluster had committed when it began: reads (1), updates and
        # deletes (2), and inserts (4). Not reads alone, since a request's
        # transaction begins with the generation bump, an UPDATE, and no
        # read after it waits (see specs/ha.md, Galera specifics). A server
        # without wsrep has no such variable, but any other failure must not
        # be hidden.
        try:
            cursor.execute(f"SET SESSION wsrep_sync_wait = {SYNC_WAIT}")
        except Exception as e:
            if UNKNOWN_SYSTEM_VARIABLE not in getattr(e, "args", ())[:1]:
                raise
        cursor.close()

    return engine


def make_sessionmaker(database, call_timeout=CALL_TIMEOUT):
    """Return a session factory for an SQLite file, or a database URL

    An SQLite file's schema is created, and upgraded in place; a server
    database's is managed with Alembic, at deploy time.
    """
    if "://" in database:
        engine = _make_server_engine(database, call_timeout)
        _check_schema(engine)
        return orm.sessionmaker(engine, expire_on_commit=False)
    return _make_sqlite_sessionmaker(database)


class _ExclusiveSession(orm.Session):
    """A session that has SQLite's one connection to itself until it closes

    Every session shares one sqlite3 connection (see
    _make_sqlite_sessionmaker), and two threads using it at once share its
    transaction and cursors, and can crash the interpreter. The manager
    already serialises its sessions with its lock; this covers the rest,
    such as an HA coordinator's threads in the unit tests. The lock is
    taken after the manager's, never before, so the wait only bounds a
    session left open by mistake: it raises rather than hangs.
    """

    def __init__(self, *args, exclusive, **kwargs):
        if not exclusive.acquire(timeout=SQLITE_SESSION_WAIT):
            raise RuntimeError(
                f"Another thread held the SQLite session for over "
                f"{SQLITE_SESSION_WAIT} s"
            )
        self._exclusive = exclusive
        try:
            super().__init__(*args, **kwargs)
        except BaseException:
            self._release()
            raise

    def _release(self):
        lock, self._exclusive = self._exclusive, None
        if lock is not None:
            lock.release()

    def close(self):
        try:
            super().close()
        finally:
            self._release()


def _make_sqlite_sessionmaker(database):
    """Return a session factory for an SQLite file, creating the schema"""
    if database != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(database)), exist_ok=True)
    engine = sa.create_engine(
        f"sqlite:///{database}",
        connect_args={"check_same_thread": False},
        # One connection, so that an in-memory database is shared, and
        # writes are serialised.
        poolclass=sa.pool.StaticPool,
    )

    @sa.event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    _upgrade(engine)
    if database != ":memory:":
        # It holds the fabric's OpenSM keys.
        os.chmod(database, 0o600)
    return orm.sessionmaker(
        engine,
        class_=_ExclusiveSession,
        expire_on_commit=False,
        # Re-entrant: a thread may open a session inside another.
        exclusive=threading.RLock(),
    )
