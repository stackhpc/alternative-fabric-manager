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

"""Keep the fabric's partitions in line with Neutron

Every change bumps the generation of the recorded state, and creates a job
with the effect the change must have. One thread syncs OpenSM with the
recorded state: it renders the whole partitions file, without quarantined
objects, writes it, has OpenSM sweep it, and records what OpenSM swept and
which objects each part of it is for. A job completes only once a sweep of
its generation or later has its effect, OpenSM reported no pkey errors for
its ports, and a fabric check passed. networking-mlnx waits for a port's job
before it lets the port become ACTIVE, so a port is never reported as in its
partition before OpenSM has put it there.
"""

import contextlib
import datetime
import functools
import json
import logging
import os
import random
import secrets
import threading
import time
import uuid

import sqlalchemy as sa

from alternative_fabric_manager import (
    allowed_sm,
    class_keys,
    db,
    effects,
    opensm_conf,
    partial,
    partitions,
    port_keeper,
    sa_rate,
    scan,
)
from alternative_fabric_manager import config as config_mod
from alternative_fabric_manager.drivers import (
    UNATTRIBUTED,
    PartitionsRejected,
    ReloadError,
)

LOG = logging.getLogger(__name__)

GENERATION = "generation"
APPLIES = "applies"
# Whether the per-port M_Key base was stored before the manager's current
# start: a start that stored it can't begin per-port keys
BASE_KEPT = "m_key_base_kept"
# HA: the highest term whose leader has written the secured profile's
# records, which every such write raises to its own term first (see
# specs/ha.md, The secured profile)
LEADER_FENCE = "leader_fence"
# Where the expected switches were recorded from: ibswitches, whose GUIDs
# are node GUIDs, or the prober, whose are the switches' port 0 GUIDs (see
# specs/zero-touch.md, Expected switches)
EXPECTED_SOURCE = "expected_switches_source"
IBSWITCHES = "ibswitches"
PROBER = "prober"
# The configuration hash's HMAC key, shared with HA mode's epochs (see
# ha/lease.py, HASH_KEY)
CONFIG_HASH_KEY = "config_hash_key"
APPLY_PREFIX = "# Apply "
RETRY_DELAY = 2.0
# How many passing scans in a row must miss a learnt physical port before
# it's forgotten (specs/ha.md, Where a port is)
PRUNE_AFTER = 3
# _needs_sync()'s reason for restoring the last swept file
RESTORE = "the last swept partitions must be restored"
OPEN = (db.JobStatus.PENDING, db.JobStatus.RUNNING)


class NotFound(LookupError):
    pass


class Conflict(ValueError):
    """A request for what something else holds, which may succeed later"""


class StaleLeader(ReloadError):
    """A later term's leader has written the secured profile's records: this
    instance no longer leads, and mustn't write them"""


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value):
    # SQLite returns naive datetimes.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def _body(content):
    """A partitions file without the line that changes on every apply"""
    return "".join(
        line
        for line in (content or "").splitlines(keepends=True)
        if not line.startswith(APPLY_PREFIX)
    )


def _increment(session, name):
    """Increment a counter in place, which locks its row until the
    transaction ends, so that concurrent instances never lose an increment,
    as a read and a write would under Galera; return its new value"""
    for _attempt in range(2):
        result = session.execute(
            sa.update(db.State)
            .where(db.State.name == name)
            .values(value=db.State.value + 1)
        )
        if result.rowcount == 1:
            return session.scalar(
                sa.select(db.State.value).where(db.State.name == name)
            )
        try:
            with session.begin_nested():
                session.add(db.State(name=name, value=1))
            return 1
        except sa.exc.IntegrityError:
            # Another instance created it first; increment it.
            continue
    raise RuntimeError(f"Can't increment {name}")


# A request's attempts when it conflicts with another writer
REQUEST_ATTEMPTS = 5


def _retried(method):
    """Run a request's whole transaction again, validation included, when it
    conflicts with another writer, so that the retry's validation gives the
    answer, not a 500 or a 400 from the constraint (see specs/ha.md, Galera
    specifics). The lock is released between attempts."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            try:
                return method(self, *args, **kwargs)
            except (sa.exc.DBAPIError, sa.orm.exc.StaleDataError) as e:
                # Stale: another instance deleted a row since it was read, as
                # when a sweep settles a native member's removal.
                stale = isinstance(e, sa.orm.exc.StaleDataError)
                if not (stale or db.is_conflict(e)) or attempt == REQUEST_ATTEMPTS:
                    raise
                LOG.info(
                    "%s conflicted with another writer, retrying: %s",
                    method.__name__,
                    e if stale else e.orig,
                )
                time.sleep(random.uniform(0.05, 0.2) * attempt)  # noqa: S311 - jitter

    return wrapper


# Keys a start stores, a start before any port is keyed with them, so that
# a backup taken between holds them
LATE_KEYS = ("key_mgr_seed", "m_key_base")


def _stored_key(session, name, initial=None):
    """One of the fabric's shared keys, stored as initial, or generated, if
    it's missing"""
    secret = session.get(db.Secret, name)
    if secret is None:
        secret = db.Secret(name=name, value=initial or opensm_conf.new_key())
        session.add(secret)
    return secret.value


def _canonical_seed(value):
    """The seed as the manager stores and writes it, or None if it isn't one"""
    try:
        seed = int(value, 0)
    except (TypeError, ValueError):
        return None
    return f"0x{seed:016x}" if 0 < seed < 2**64 else None


class Manager:
    def __init__(self, config, sessionmaker, driver, template=None):
        self.config = config
        self.sessionmaker = sessionmaker
        self.driver = driver
        self.template = template or partitions.load_template(config.partitions_template)
        # The pkeys that no VLAN network may take: the default partition's,
        # the flat networks', and those of the template's static partitions
        self.reserved_pkeys = partitions.pkeys(
            partitions.render(config, [], 0, self.template)
        ) | {partitions.DEFAULT_PKEY, config.flat_pkey}
        # One SQLite connection is shared by every thread, so all database
        # access is serialised.
        self._lock = threading.Lock()
        # Whether keys() may generate the keys that a start must store before
        # anything uses them (LATE_KEYS): only a start, never a command run
        # beside the manager, or a command could store one that no backup
        # holds, and the next start would take it as stored by an earlier
        # one (specs/secured-profile.md, The seed, and A new base key).
        self._stores_late_keys = False
        self._wakeup = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        # The partitions file last written and swept
        self._written = None
        # In HA mode, called when OpenSM stops, instead of starting it again
        self.on_opensm_stopped = None
        # The leader's term, recorded with each sweep (see specs/ha.md)
        self.term = 0
        self._iteration_started = None
        # Consecutive fabric checks that got no answer, and applies that
        # failed to write, signal or sweep: the coordinator steps down on
        # three of either (see Stepping down)
        self.unanswered_checks = 0
        self.failed_applies = 0
        # Consecutive checks that found expected switches missing
        self.missing_checks = 0
        # How many settled fabric checks in a row have seen each switch, by
        # its GUID: kept in memory, and counted afresh at every start of
        # OpenSM (_start_opensm), so that a switch is recorded as expected
        # only once the fabric has been stable for [opensm] confirm_checks
        # under the running OpenSM (specs/zero-touch.md)
        self._seen_checks = {}
        # Whether the last fabric check saw another master, or OpenSM's own
        # not master: no sweep counts, nor is one made, until a check passes
        self._contested_fabric = False
        # While a switch is missing (specs/ha.md): whether a check found
        # expected switches missing and no sweep has been made since a check
        # passed after it, so that no job completes in full; whether a check
        # has passed since, so that the next sweep is that fresh sweep; and
        # the last scan's placements, {GUID: place}, with its mark in
        # OpenSM's log of sweep starts, taken before it, and its term
        self._missing_fabric = False
        self._fresh_due = False
        self._last_scan = None
        # The (GUID, place) pairs a sweep was made for, since a grant was
        # placed only after its sweep: each is swept for once
        self._resweeps = set()
        # Checks since the last passing ibnetdiscover scan, which keeps the
        # adapters' links at most once every confirm_checks checks
        self._checks_since_scan = 0
        self._scanned_once = False
        # How many passing scans in a row haven't found each learnt
        # physical port, and the host each was seen for at the last passing
        # check that read a dump, kept in memory and counted afresh at each
        # start of OpenSM (_start_opensm), which only delays pruning and
        # relearning
        self._unfound = {}
        self._sightings = {}
        # Why the last _judge failed only on missing switches, if it did
        self._only_missing = False
        # A generation whose render or apply failed in a way that can't be
        # traced to an object, so that it isn't tried again until the
        # recorded state changes
        self._failed_generation = None
        # How many sweeps this manager has recorded: a job's per-port M_Key
        # evidence counts only if it was taken after the last of them
        self._sweeps = 0
        # Per-port M_Keys, which act only while the m_key_per_port group is
        # named or rows exist, in single node with the managed driver
        self.port_keeper = port_keeper.PortKeeper(self)
        # Allowed SMs, which act only while the list is in effect, in single
        # node with the managed driver
        self.allowed_sms = allowed_sm.AllowedSMs(self)
        # The port chosen for the OpenSM of the start under way
        self._opensm_guid = None
        # The allowed_sm_guids value of the start under way
        self._allowed_list = None
        # Class keys: the seed rule and the turn-off guard
        self.class_keys = class_keys.ClassKeys(self)
        # The SA request rate limit's drops, logged
        self.sa_rate = sa_rate.SARate(self)
        # This configuration's hash, worked out once it's needed
        self._config_hash = None
        # In HA mode, why the leader should step down so that a takeover's
        # start applies the per-port M_Key target, which the coordinator
        # reads and clears (specs/zero-touch.md, Applying)
        self.apply_requested = None
        # In HA mode, the coordinator's: whether a freeze holds this
        # leader, which keeps OpenSM where it is
        self.leader_held = None

    # The leader fence

    @contextlib.contextmanager
    def fenced_session(self):
        """A session for the secured profile's records: in HA mode, while
        this instance leads, it first raises the leader fence to its term,
        and raises StaleLeader if a later term's leader has (see specs/ha.md,
        The secured profile). Elsewhere, as for an operator's command, a
        plain session."""
        with self._lock, self.sessionmaker() as session:
            if self.config.ha and self.term:
                self._raise_fence(session)
            yield session

    def _claim_fence(self):
        """Raise the leader fence to this term, and commit it"""
        for attempt in range(3):
            try:
                with self.fenced_session() as session:
                    session.commit()
                return
            except (sa.exc.IntegrityError, sa.exc.OperationalError):
                # Two first raises racing to insert the row, or a Galera
                # certification conflict: the next attempt sees the winner's.
                if attempt == 2:
                    raise

    def _raise_fence(self, session):
        # A new nonce every time, so that the row always changes: Galera
        # certifies a transaction against another only on rows they both
        # changed, so a deposed leader's transaction, which reads the fence
        # at its own term, conflicts with the successor's raise rather than
        # slipping past it.
        nonce = uuid.uuid4().hex
        result = session.execute(
            sa.update(db.State)
            .where(db.State.name == LEADER_FENCE, db.State.value <= self.term)
            .values(value=self.term, text=nonce)
        )
        if result.rowcount == 1:
            return
        if session.get(db.State, LEADER_FENCE) is None:
            # The first fenced write ever; a racing first write fails its
            # commit, and is retried as any failed write is.
            session.add(db.State(name=LEADER_FENCE, value=self.term, text=nonce))
            session.flush()
            return
        session.rollback()
        raise StaleLeader(
            f"A later term's leader has written the records; term {self.term} "
            "no longer leads"
        )

    # Requests

    @staticmethod
    def _bump(session):
        """Bump the generation, first in a request's transaction"""
        return _increment(session, GENERATION)

    @staticmethod
    def _release(session, kind, object_id):
        """A request for an object releases it from quarantine"""
        session.execute(
            sa.delete(db.Quarantine).where(
                db.Quarantine.kind == kind, db.Quarantine.object_id == object_id
            )
        )

    def _commit_job(
        self, session, generation, operation, object_id, effect, waiting=None
    ):
        """Create a request's job and commit; a request that must wait is
        recorded as deferred, waiting = (kind, values, reason)"""
        job = db.Job(
            operation=operation,
            object_id=object_id,
            generation=generation,
            effect=effects.dumps(effect),
            deadline=_now() + datetime.timedelta(seconds=self.config.job_timeout),
        )
        if waiting is not None:
            kind, values, reason = waiting
            job.error = f"waiting: {reason}"
            LOG.info("%s of %s %s waits: %s", operation, kind, object_id, reason)
        session.add(job)
        session.flush()
        if waiting is not None:
            session.add(
                db.Deferred(
                    kind=kind,
                    object_id=object_id,
                    job_id=job.id,
                    data=json.dumps(values),
                )
            )
        session.commit()
        self._wakeup.set()
        return job.id

    # Late requests (see specs/ha.md)

    @staticmethod
    def revision_of(data):
        """Neutron's revision_number in a request's dict, or None"""
        if not isinstance(data, dict):
            return None
        value = data.get("revision_number")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    def _check_late(self, session, kind, object_id, revision):
        """After the generation bump: refuse a late create or update with
        InvalidRequest, return the job of an open deferred request that this
        one resends, or None to go ahead"""
        tombstone = session.get(db.Tombstone, (kind, object_id))
        if tombstone is not None:
            if kind == "network":
                # A network is never created again under its ID.
                raise partitions.InvalidRequest(
                    f"Network {object_id} was deleted: a late request"
                )
            if revision is not None and not (
                (tombstone.set_revision is None or revision > tombstone.set_revision)
                and (
                    tombstone.deleted_revision is None
                    or revision >= tombstone.deleted_revision
                )
            ):
                raise partitions.InvalidRequest(
                    f"Port {object_id} was deleted, and revision {revision} "
                    "is from before: a late request"
                )
        if revision is None:
            return None
        model = db.Network if kind == "network" else db.Port
        current = session.get(model, object_id)
        if (
            current is not None
            and current.revision is not None
            and revision < current.revision
        ):
            raise partitions.InvalidRequest(
                f"The {kind} {object_id} is at revision {current.revision}, "
                f"past {revision}: a late request"
            )
        waiting = self._waiting(session, kind, object_id)
        if waiting is not None:
            waited = json.loads(waiting.data).get("revision")
            if waited is not None:
                if revision < waited:
                    raise partitions.InvalidRequest(
                        f"The {kind} {object_id} waits at revision {waited}, "
                        f"past {revision}: a late request"
                    )
                if revision == waited:
                    # A resend: the waiting request's job is the one
                    # networking-mlnx polls, so keep it.
                    return waiting.job_id
        return None

    def _bury(self, session, kind, object_id, revision, live):
        """Leave or raise a deleted object's tombstone, before its deferred
        request is superseded"""
        waiting = self._waiting(session, kind, object_id)
        tombstone = session.get(db.Tombstone, (kind, object_id))
        set_revisions = [
            r
            for r in (
                live.revision if live is not None else None,
                json.loads(waiting.data).get("revision") if waiting else None,
                tombstone.set_revision if tombstone is not None else None,
            )
            if r is not None
        ]
        deleted = [
            r
            for r in (
                revision,
                tombstone.deleted_revision if tombstone is not None else None,
            )
            if r is not None
        ]
        if tombstone is None:
            tombstone = db.Tombstone(kind=kind, object_id=object_id)
            session.add(tombstone)
        tombstone.set_revision = max(set_revisions, default=None)
        tombstone.deleted_revision = max(deleted, default=None)
        tombstone.deleted_at = _now()
        if (
            kind == "port"
            and live is not None
            and live.revision is not None
            and revision is not None
            and revision < live.revision
        ):
            # Unusual, so worth a warning; at the port's revision is the
            # ordinary case, which a late deletion after a host move can't
            # be told from (see Late requests). Applied either way.
            LOG.warning(
                "Deleting %s %s at revision %d, below its %d: if it was "
                "late, Neutron still has it",
                kind,
                object_id,
                revision,
                live.revision,
            )

    def forget_tombstones(self, days=7):
        """Drop tombstones older than their keeping time"""
        cutoff = _now() - datetime.timedelta(days=days)
        with self._lock, self.sessionmaker() as session:
            session.execute(
                sa.delete(db.Tombstone).where(db.Tombstone.deleted_at < cutoff)
            )
            session.commit()

    def forget_revisions(self):
        """After Neutron's database is restored: drop every tombstone and
        recorded revision, and return how many tombstones there were"""
        with self._lock, self.sessionmaker() as session:
            count = session.scalar(sa.select(sa.func.count()).select_from(db.Tombstone))
            session.execute(sa.delete(db.Tombstone))
            session.execute(sa.update(db.Network).values(revision=None))
            session.execute(sa.update(db.Port).values(revision=None))
            for row in session.scalars(sa.select(db.Deferred)):
                values = json.loads(row.data)
                values.pop("revision", None)
                row.data = json.dumps(values)
            session.commit()
            return count

    @staticmethod
    def _supersede(session, kind, object_id, reason="Superseded by a later request"):
        """Drop an object's deferred request, failing its job"""
        row = session.get(db.Deferred, (kind, object_id))
        if row is None:
            return
        job = session.get(db.Job, row.job_id)
        if job is not None and job.status in OPEN:
            job.status = db.JobStatus.FAILED
            job.error = reason
            job.finished_at = _now()
        session.delete(row)
        session.flush()

    @staticmethod
    def _waiting(session, kind, object_id):
        """An object's deferred request, if its job is still open"""
        row = session.get(db.Deferred, (kind, object_id))
        if row is None:
            return None
        job = session.get(db.Job, row.job_id)
        return row if job is not None and job.status in OPEN else None

    @staticmethod
    def _network_blocked(session, network_id, values):
        """Why a network's request must wait, if it must"""
        pkey = values["pkey"]
        if pkey is None:
            return None
        if session.get(db.NativePkey, pkey) is not None:
            return f"partition key 0x{pkey:04x} is in UFM's native API's use"
        other = session.scalar(
            sa.select(db.Network).where(
                db.Network.pkey == pkey, db.Network.id != network_id
            )
        )
        if other is None:
            return None
        return f"partition key 0x{pkey:04x} is still network {other.id}'s"

    @staticmethod
    def _set_network(session, network_id, values):
        network = session.get(db.Network, network_id)
        if network is None:
            network = db.Network(id=network_id)
            session.add(network)
        network.pkey = values["pkey"]
        network.name = values["name"]
        if values.get("revision") is not None:
            network.revision = max(network.revision or 0, values["revision"])
        session.flush()

    @staticmethod
    def _port_blocked(session, port_id, values):
        """Why a port's request must wait, if it must"""
        network_id = values["network_id"]
        if session.get(db.Network, network_id) is None:
            return f"network {network_id} is waiting"
        quarantined = session.get(db.Quarantine, ("network", network_id))
        if quarantined is not None:
            # It would be left out of the file with its network. A network's
            # next request releases it, and networking-mlnx resends each
            # failed object on its own, so its ports may come first: wait,
            # since a 400 would be final.
            return f"network {network_id} is quarantined: {quarantined.reason}"
        native = session.scalar(
            sa.select(db.NativeMember.pkey)
            .where(db.NativeMember.guid == values["guid"])
            .limit(1)
        )
        if native is not None:
            return f"GUID 0x{values['guid']} is in native pkey 0x{native:04x}"
        other = session.scalar(
            sa.select(db.Port).where(
                db.Port.guid == values["guid"], db.Port.id != port_id
            )
        )
        if other is None:
            return None
        # A GUID can be in only one network's partition. networking-mlnx
        # deletes a GUID's old port before it sends a new one, but the
        # deletion can arrive later; if it never does, the job fails.
        return f"GUID 0x{values['guid']} is still port {other.id}'s"

    @staticmethod
    def _set_port(session, port_id, values):
        port = session.get(db.Port, port_id)
        if port is None:
            port = db.Port(id=port_id)
            session.add(port)
        port.network_id = values["network_id"]
        port.guid = values["guid"]
        port.host = values["host"]
        port.vnic_type = values.get("vnic_type")
        if values.get("revision") is not None:
            port.revision = max(port.revision or 0, values["revision"])
        # Set, so no longer deleted (see Late requests)
        session.execute(
            sa.delete(db.Tombstone).where(
                db.Tombstone.kind == "port", db.Tombstone.object_id == port_id
            )
        )
        session.flush()

    @staticmethod
    def _network_effect(session, network_id, pkey):
        """A network request's effect, before it is set: creating the network
        is a grant, since its partition has only its ports as members, so it
        grants nothing to any port, and so is an update that keeps its pkey;
        one that changes it moves every port's membership, so it is a
        revocation on its ports' hosts (specs/ha.md, While a switch is
        missing)"""
        live = session.get(db.Network, network_id)
        hosts = []
        if live is not None:
            hosts = list(
                session.scalars(
                    sa.select(db.Port.host).where(db.Port.network_id == network_id)
                )
            )
        return effects.network_present(
            network_id,
            pkey,
            # An update that keeps its pkey moves no membership.
            grant=live is None or live.pkey == pkey,
            hosts=hosts,
        )

    @staticmethod
    def _port_effect(session, port_id, pkey, values):
        """A port request's effect, before it is set: a grant if the port is
        new, or keeps its GUID and pkey, as a migration's new host does; a
        revocation if it moves network or changes GUID, which removes a
        membership (specs/ha.md, While a switch is missing)"""
        live = session.get(db.Port, port_id)
        grant = live is None or (
            live.guid == values["guid"] and live.network_id == values["network_id"]
        )
        return effects.port_present(
            port_id,
            pkey,
            values["guid"],
            grant=grant,
            host=values["host"],
            old_host=live.host if live is not None else None,
            vnic_type=values.get("vnic_type"),
        )

    @_retried
    def put_network(self, network_id, data):
        """Create or update a network's partition"""
        partitions.check_id(network_id)
        pkey = partitions.pkey_from_network(dict(data, id=network_id))
        if pkey in self.reserved_pkeys:
            raise partitions.InvalidRequest(
                f"Partition key 0x{pkey:04x} of network {network_id} is reserved"
            )
        values = {
            "pkey": pkey,
            "name": str(data.get("name") or "")[:255],
            "revision": self.revision_of(data),
        }
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            generation = self._bump(session)
            resent = self._check_late(
                session, "network", network_id, values["revision"]
            )
            if resent is not None:
                return resent
            self._supersede(session, "network", network_id)
            self._release(session, "network", network_id)
            effect = self._network_effect(session, network_id, pkey)
            reason = self._network_blocked(session, network_id, values)
            if reason:
                return self._commit_job(
                    session,
                    generation,
                    "put_network",
                    network_id,
                    effect,
                    ("network", values, reason),
                )
            self._set_network(session, network_id, values)
            return self._commit_job(
                session, generation, "put_network", network_id, effect
            )

    @_retried
    def delete_network(self, network_id, data=None):
        partitions.check_id(network_id)
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            generation = self._bump(session)
            self._bury(
                session,
                "network",
                network_id,
                self.revision_of(data),
                session.get(db.Network, network_id),
            )
            self._supersede(
                session, "network", network_id, "Superseded by its deletion"
            )
            for row in list(session.scalars(sa.select(db.Deferred))):
                if (
                    row.kind == "port"
                    and json.loads(row.data)["network_id"] == network_id
                ):
                    self._supersede(
                        session,
                        "port",
                        row.object_id,
                        f"Network {network_id} was deleted",
                    )
            ports = list(
                session.scalars(
                    sa.select(db.Port).where(db.Port.network_id == network_id)
                )
            )
            hosts = [port.host for port in ports]
            network = session.get(db.Network, network_id)
            if network is not None:
                session.execute(
                    sa.delete(db.Port).where(db.Port.network_id == network_id)
                )
                session.delete(network)
            self._release(session, "network", network_id)
            for port in ports:
                self._release(session, "port", port.id)
            # Even when the network is gone, answer with a job rather than
            # 404, which networking-mlnx takes as done: a DELETE is sent again
            # when its first job failed, and OpenSM may still have the
            # network's partition until a sweep shows otherwise.
            return self._commit_job(
                session,
                generation,
                "delete_network",
                network_id,
                effects.network_absent(
                    network_id,
                    [port.id for port in ports],
                    [port.guid for port in ports],
                    hosts,
                ),
            )

    @_retried
    def put_port(self, port_id, data):
        """Make a port's GUID a member of its network's partition"""
        partitions.check_id(port_id)
        guid = partitions.guid_from_port(data)
        network_id = data.get("network_id")
        values = {
            "network_id": network_id,
            "guid": f"{guid:016x}",
            "host": str(data.get("binding:host_id") or "")[:255],
            "revision": self.revision_of(data),
            # Recorded as sent, so that a type this version doesn't know is
            # kept as it is, and judged as one (While a switch is missing)
            "vnic_type": str(data.get("binding:vnic_type") or "")[:64] or None,
        }
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            # First, so that every read below sees the requests serialised
            # before this one (see Shared state, Late requests)
            generation = self._bump(session)
            resent = self._check_late(session, "port", port_id, values["revision"])
            if resent is not None:
                return resent
            network = session.get(db.Network, network_id)
            waiting_network = self._waiting(session, "network", network_id)
            if network is None and waiting_network is None:
                # The network was never sent, or its request failed. Fail
                # rather than let the port become ACTIVE outside its
                # partition.
                raise partitions.InvalidRequest(
                    f"Port {port_id} is on network {network_id}, which has no partition"
                )
            if network is not None:
                pkey = network.pkey
            else:
                pkey = json.loads(waiting_network.data)["pkey"]
            self._supersede(session, "port", port_id)
            self._release(session, "port", port_id)
            effect = self._port_effect(
                session,
                port_id,
                self.config.flat_pkey if pkey is None else pkey,
                values,
            )
            reason = self._port_blocked(session, port_id, values)
            if reason:
                return self._commit_job(
                    session,
                    generation,
                    "put_port",
                    port_id,
                    effect,
                    ("port", values, reason),
                )
            self._set_port(session, port_id, values)
            return self._commit_job(session, generation, "put_port", port_id, effect)

    @_retried
    def delete_port(self, port_id, data=None):
        partitions.check_id(port_id)
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            generation = self._bump(session)
            self._bury(
                session,
                "port",
                port_id,
                self.revision_of(data),
                session.get(db.Port, port_id),
            )
            self._supersede(session, "port", port_id, "Superseded by its deletion")
            port = session.get(db.Port, port_id)
            guid = port.guid if port is not None else None
            hosts = [port.host] if port is not None else []
            if port is not None:
                session.delete(port)
            self._release(session, "port", port_id)
            # As for networks: the GUID may still be in the partition until a
            # sweep shows otherwise.
            return self._commit_job(
                session,
                generation,
                "delete_port",
                port_id,
                effects.port_absent(port_id, guid, hosts),
            )

    # UFM's native pkey API (see specs/native-pkeys.md)

    @staticmethod
    def _supersede_native(session, row):
        """Fail a row's job, if it's open"""
        job = session.get(db.Job, row.job_id) if row.job_id is not None else None
        if job is not None and job.status in OPEN:
            job.status = db.JobStatus.FAILED
            job.error = "Superseded by a later request"
            job.finished_at = _now()

    def _native_job(self, session, generation, operation, object_id, effect, row):
        """Record a change to a native pkey or member as its row's job, in
        place of the row's last, whose effect is no longer wanted

        Without a deadline: nobody polls it, and what it says of the row
        must stay true until a sweep settles it.
        """
        self._supersede_native(session, row)
        job = db.Job(
            operation=operation,
            object_id=object_id,
            generation=generation,
            effect=effects.dumps(effect),
        )
        session.add(job)
        session.flush()
        row.job_id = job.id

    @staticmethod
    def _native_job_failed(session, row):
        """Whether a row's last change failed, so needs a new job if it's
        sent again"""
        job = session.get(db.Job, row.job_id) if row.job_id is not None else None
        return job is not None and job.status == db.JobStatus.FAILED

    def _given_up(self, job):
        """Whether an open job without a deadline has outlasted job_timeout"""
        timeout = datetime.timedelta(seconds=self.config.job_timeout)
        return job.deadline is None and _now() - _aware(job.created_at) > timeout

    @staticmethod
    def _native_applied(session, member_ids):
        """The last swept body's membership of each native member"""
        applied = session.get(db.Applied, 1)
        members = {}
        if applied is not None:
            members = json.loads(applied.attribution or "{}").get("members", {})
        return {
            member_id: members[member_id][0][1]
            for member_id in member_ids
            if members.get(member_id)
        }

    def _native_membership(self, session, row, swept):
        """A member's membership if it is applied, or None: its last change's
        job completed, the last swept body has it, and it isn't quarantined,
        as it would be missing from the next"""
        job = session.get(db.Job, row.job_id) if row.job_id is not None else None
        if job is not None and job.status != db.JobStatus.COMPLETED:
            return None
        member_id = partitions.native_member_id(row.pkey, row.guid)
        if swept.get(member_id) != row.membership:
            return None
        for key in (
            ("member", member_id),
            ("pkey", partitions.native_pkey_id(row.pkey)),
        ):
            if session.get(db.Quarantine, key) is not None:
                return None
        return row.membership

    def _check_not_cloudx(self, session, pkey):
        """Raise Conflict if the CloudX API holds a pkey"""
        if pkey in self.reserved_pkeys:
            raise partitions.InvalidRequest(f"Partition key 0x{pkey:04x} is reserved")
        network = session.scalar(sa.select(db.Network).where(db.Network.pkey == pkey))
        if network is not None:
            raise Conflict(f"Partition key 0x{pkey:04x} is network {network.id}'s")

    @staticmethod
    def _unswept_pkeys(session):
        """The pkeys that the last swept body has, or in which some port may
        still hold a membership (specs/ha.md, Possibly held memberships)"""
        applied = session.get(db.Applied, 1)
        if applied is None:
            return set()
        swept = json.loads(applied.attribution or "{}").get("partitions", {})
        held = partial.Held.loads(applied.held).held
        return {int(pkey) for pkey in swept} | {p for p, v in held.items() if v}

    def _check_swept_out(self, session, pkey):
        """Raise Conflict unless a pkey that the native API doesn't have is
        gone from the fabric: a 404, or a new pkey without members, would
        say that nothing is in it"""
        self._check_not_cloudx(session, pkey)
        if pkey in self._unswept_pkeys(session):
            raise Conflict(f"OpenSM may still have partition key 0x{pkey:04x}")

    def _no_native_pkey(self, session, pkey):
        """Return NotFound for a pkey the native API doesn't have, or raise"""
        self._check_swept_out(session, pkey)
        return NotFound(f"Pkey 0x{pkey:04x}")

    @_retried
    def list_pkeys(self):
        """Every pkey that either API has recorded, or that the fabric may
        still have: one missing here is known to be gone"""
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            found = set(self.reserved_pkeys)
            found.update(session.scalars(sa.select(db.NativePkey.pkey)))
            found.update(
                session.scalars(
                    sa.select(db.Network.pkey).where(db.Network.pkey.is_not(None))
                )
            )
            return sorted(found | self._unswept_pkeys(session))

    @_retried
    def add_native_pkey(self, pkey, name, ip_over_ib=True):
        """Create an empty native pkey"""
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            generation = self._bump(session)
            self._check_not_cloudx(session, pkey)
            row = session.get(db.NativePkey, pkey)
            if row is None:
                self._check_swept_out(session, pkey)
                row = db.NativePkey(pkey=pkey, name=name, ip_over_ib=ip_over_ib)
                session.add(row)
            elif row.removing:
                # Its deletion's job must not remove it now. Its old members
                # have jobs of their own, so are still removed.
                self._supersede_native(session, row)
                row.job_id = None
                row.removing = False
                row.name = name
                row.ip_over_ib = ip_over_ib
            elif row.name != name:
                raise Conflict(f"Partition key 0x{pkey:04x} exists, as {row.name}")
            row.generation = generation
            self._release(session, "pkey", partitions.native_pkey_id(pkey))
            session.commit()
        self._wakeup.set()

    @_retried
    def add_native_guids(self, pkey, name, memberships, index0=False):
        """Set GUIDs' memberships, {GUID: membership}, in a native pkey, whose
        name must be the one given, if any"""
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            generation = self._bump(session)
            self._check_not_cloudx(session, pkey)
            parent = session.get(db.NativePkey, pkey)
            if parent is None or parent.removing:
                raise Conflict(f"Partition key 0x{pkey:04x} doesn't exist")
            if name is not None and parent.name != name:
                # Such as a late request from the network that had it before
                raise Conflict(f"Partition key 0x{pkey:04x} exists, as {parent.name}")
            parent.generation = generation
            pkey_key = ("pkey", partitions.native_pkey_id(pkey))
            self._release(session, *pkey_key)
            ids = [partitions.native_member_id(pkey, guid) for guid in memberships]
            swept = self._native_applied(session, ids)
            for guid, membership in memberships.items():
                self._add_native_guid(
                    session,
                    generation,
                    (pkey, guid),
                    membership,
                    index0,
                    swept,
                )
            session.commit()
        self._wakeup.set()

    def _add_native_guid(self, session, generation, key, membership, index0, swept):
        """Set one GUID's membership"""
        pkey, guid = key
        port = session.scalar(sa.select(db.Port).where(db.Port.guid == guid))
        if port is not None:
            raise Conflict(f"GUID 0x{guid} is port {port.id}'s")
        first = session.scalar(
            sa.select(db.NativeMember.pkey).where(
                db.NativeMember.guid == guid,
                db.NativeMember.pkey != pkey,
                db.NativeMember.index0.is_(True),
                db.NativeMember.removing.is_(False),
            )
        )
        if index0 and first is not None:
            raise Conflict(f"GUID 0x{guid} has pkey 0x{first:04x} at index 0 already")
        member_id = partitions.native_member_id(pkey, guid)
        row = session.get(db.NativeMember, key)
        new = row is None
        if new:
            row = db.NativeMember(pkey=pkey, guid=guid, membership=membership)
            session.add(row)
        else:
            quarantined = session.get(db.Quarantine, ("member", member_id))
            if (
                not row.removing
                and (row.membership, row.index0) == (membership, index0)
                and quarantined is None
                and not self._native_job_failed(session, row)
            ):
                # As it is already, or is about to be
                return
            self._note_held(session, row, swept)
        self._release(session, "member", member_id)
        row.membership, row.index0 = membership, index0
        row.removing = False
        self._native_job(
            session,
            generation,
            "put_member",
            member_id,
            effects.native_member_present(member_id, pkey, guid, membership, grant=new),
            row,
        )

    def _note_held(self, session, row, swept):
        """Before a member changes, keep the membership it's known to have"""
        if not row.removing:
            row.held = self._native_membership(session, row, swept) or row.held

    def _remove_native_member(self, session, generation, row, swept):
        if row.removing and not self._native_job_failed(session, row):
            return
        self._note_held(session, row, swept)
        row.removing = True
        member_id = partitions.native_member_id(row.pkey, row.guid)
        self._release(session, "member", member_id)
        self._native_job(
            session,
            generation,
            "delete_member",
            member_id,
            effects.native_member_absent(member_id, row.guid),
            row,
        )

    @_retried
    def delete_native_guids(self, pkey, guids):
        """Remove GUIDs from a native pkey"""
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            generation = self._bump(session)
            rows = [session.get(db.NativeMember, (pkey, guid)) for guid in guids]
            rows = [row for row in rows if row is not None]
            if not rows:
                if session.get(db.NativePkey, pkey) is None:
                    raise self._no_native_pkey(session, pkey)
                raise NotFound(f"GUID 0x{guids[0]} in pkey 0x{pkey:04x}")
            ids = [partitions.native_member_id(pkey, row.guid) for row in rows]
            swept = self._native_applied(session, ids)
            for row in rows:
                self._remove_native_member(session, generation, row, swept)
            session.commit()
        self._wakeup.set()

    @_retried
    def delete_native_pkey(self, pkey):
        """Remove a native pkey and its members"""
        with self._lock, self.sessionmaker() as session:
            db.check_serving(session)
            generation = self._bump(session)
            row = session.get(db.NativePkey, pkey)
            if row is None:
                raise self._no_native_pkey(session, pkey)
            members = self._native_members(session, pkey)
            ids = [partitions.native_member_id(pkey, m.guid) for m in members]
            swept = self._native_applied(session, ids)
            for member in members:
                self._remove_native_member(session, generation, member, swept)
            if not row.removing or self._native_job_failed(session, row):
                row.removing = True
                pkey_id = partitions.native_pkey_id(pkey)
                self._release(session, "pkey", pkey_id)
                self._native_job(
                    session,
                    generation,
                    "delete_pkey",
                    pkey_id,
                    effects.native_pkey_absent(pkey_id, [m.guid for m in members]),
                    row,
                )
            session.commit()
        self._wakeup.set()

    @staticmethod
    def _native_members(session, pkey):
        return list(
            session.scalars(
                sa.select(db.NativeMember)
                .where(db.NativeMember.pkey == pkey)
                .order_by(db.NativeMember.guid)
            )
        )

    @_retried
    def get_native_pkey(self, pkey):
        """Return a native pkey's name, ip_over_ib, and members as (GUID,
        membership, index0), membership None if none is known to be applied"""
        with self._lock, self.sessionmaker() as session:
            # A node that is behind could hide a member.
            db.check_serving(session)
            ids = [
                row.job_id
                for row in [
                    session.get(db.NativePkey, pkey),
                    *self._native_members(session, pkey),
                ]
                if row is not None and row.job_id is not None
            ]
            jobs = list(
                session.scalars(
                    sa.select(db.Job)
                    .where(db.Job.id.in_(ids), db.Job.status.in_(OPEN))
                    .order_by(db.Job.id)
                )
            )
            if jobs:
                self._evaluate(session, jobs)
                session.commit()
            row = session.get(db.NativePkey, pkey)
            if row is None:
                raise self._no_native_pkey(session, pkey)
            rows = self._native_members(session, pkey)
            ids = [partitions.native_member_id(pkey, m.guid) for m in rows]
            swept = self._native_applied(session, ids)
            members = []
            for member in rows:
                if member.removing:
                    membership = member.held
                else:
                    membership = self._native_membership(session, member, swept)
                members.append((member.guid, membership, member.index0))
            return row.name, row.ip_over_ib, members

    @staticmethod
    def _settle_native(session, job):
        """Forget what a completed job removed from the native API's pkeys"""
        if job.operation not in ("delete_pkey", "delete_member"):
            return
        model = db.NativePkey if job.operation == "delete_pkey" else db.NativeMember
        session.flush()
        session.execute(
            sa.delete(model).where(model.job_id == job.id, model.removing.is_(True))
        )

    def retry_deferred(self):
        """Apply the deferred requests that no longer have to wait, oldest
        first, until none can be; drop those whose jobs have ended, and the
        ports that waited on a dropped network"""
        with self._lock, self.sessionmaker() as session:
            progress = True
            while progress:
                progress = False
                rows = list(
                    session.scalars(sa.select(db.Deferred).order_by(db.Deferred.job_id))
                )
                for row in rows:
                    if sa.inspect(row).deleted or sa.inspect(row).detached:
                        # Dropped with its network earlier in this pass
                        continue
                    if self._retry(session, row):
                        progress = True
            session.commit()

    def _retry(self, session, row):
        """Apply or drop one deferred request; return whether it changed"""
        job = session.get(db.Job, row.job_id)
        if job is not None:
            self._time_out(job)
        if job is None or job.status not in OPEN:
            session.delete(row)
            # Its ports wait for it only if the network doesn't exist: an
            # existing network's ports aren't held up by its update.
            if row.kind == "network" and session.get(db.Network, row.object_id) is None:
                for other in list(session.scalars(sa.select(db.Deferred))):
                    if (
                        other.kind == "port"
                        and json.loads(other.data)["network_id"] == row.object_id
                    ):
                        self._supersede(
                            session,
                            "port",
                            other.object_id,
                            f"Network {row.object_id}'s request ended unapplied",
                        )
            session.flush()
            return True
        values = json.loads(row.data)
        if row.kind == "network":
            blocked = self._network_blocked(session, row.object_id, values)
        else:
            blocked = self._port_blocked(session, row.object_id, values)
        if blocked:
            return False
        LOG.info("Applying the waiting %s %s", job.operation, row.object_id)
        job.generation = self._bump(session)
        job.error = ""
        # It keeps its deadline: a request that waited too long fails, and
        # networking-mlnx sends it again, rather than outlast Nova's wait.
        # Its change releases it from quarantine, as a request does.
        self._release(session, row.kind, row.object_id)
        # Whether it is a grant, and which hosts it touches, as the state is
        # now, before it's applied: what it changes is from this state.
        if row.kind == "network":
            job.effect = effects.dumps(
                self._network_effect(session, row.object_id, values["pkey"])
            )
            self._set_network(session, row.object_id, values)
        else:
            # Its network's pkey is what it is now, not when the port waited.
            pkey = session.get(db.Network, values["network_id"]).pkey
            job.effect = effects.dumps(
                self._port_effect(
                    session,
                    row.object_id,
                    self.config.flat_pkey if pkey is None else pkey,
                    values,
                )
            )
            self._set_port(session, row.object_id, values)
        session.delete(row)
        session.flush()
        return True

    @_retried
    def get_job(self, job_id):
        with self._lock, self.sessionmaker() as session:
            job = session.get(db.Job, job_id)
            if job is None:
                raise NotFound(f"Job {job_id}")
            if job.status in OPEN:
                self._evaluate(session, [job])
                session.commit()
            return job

    @staticmethod
    def _time_out(job):
        """Fail a job past its deadline; return whether it was"""
        if job.status not in OPEN or job.deadline is None:
            return False
        if _now() <= _aware(job.deadline):
            return False
        job.status = db.JobStatus.FAILED
        if job.error.startswith("waiting: "):
            # A deferred request, whose wait never ended
            job.error = "Timed out " + job.error
        else:
            job.error = job.error or "Timed out waiting for OpenSM to apply it"
        job.finished_at = _now()
        return True

    # Keys and OpenSM's options

    def keys(self):
        """Return the fabric's shared OpenSM keys, generating any missing

        A missing seed is stored as the operator's override, if there is one:
        ports may already be keyed with it, set by hand before the manager
        kept a seed (see specs/secured-profile.md, The seed). The seed and
        the per-port M_Key base are generated only by a start; elsewhere a
        missing one is left out.
        """
        initial = {
            "key_mgr_seed": _canonical_seed(self.config.opensm_conf.get("key_mgr_seed"))
        }
        for attempt in range(2):
            with self._lock, self.sessionmaker() as session:
                try:
                    keys = {}
                    for name in opensm_conf.KEYS:
                        if name in LATE_KEYS and not self._stores_late_keys:
                            secret = session.get(db.Secret, name)
                            if secret is not None:
                                keys[name] = secret.value
                            continue
                        keys[name] = _stored_key(session, name, initial.get(name))
                    session.commit()
                except sa.exc.IntegrityError:
                    # Another instance stored a key first, which surfaces at
                    # a flush or the commit; read the stored keys back.
                    session.rollback()
                    if attempt:
                        raise
                    continue
                return keys

    def _keep_seed(self):
        """Store the class keys' seed if it's missing, and refuse an override
        that isn't the stored seed

        The seed is stored whatever the groups, so that backups hold it before
        any port is keyed with it, and it can't be replaced: ports keyed with
        another seed would have keys no SM can reproduce (see
        specs/secured-profile.md, The seed). keys() stores every missing key,
        so the per-port M_Key base is stored here too, for the same reason.
        """
        seed = self.keys()["key_mgr_seed"]
        override = self.config.opensm_conf.get("key_mgr_seed")
        if override is not None and _canonical_seed(override) != seed:
            # Neither value is logged: they're secrets.
            raise config_mod.ConfigError(
                "[opensm_conf] key_mgr_seed differs from the seed in the "
                "database, which can't be replaced. Ports keyed with the stored "
                "seed need it: remove the option. Ports keyed with the option's "
                "seed need the database that holds it: restore that database"
            )

    def _base_stored(self):
        """Whether the per-port M_Key base is stored already"""
        with self._lock, self.sessionmaker() as session:
            return session.get(db.Secret, "m_key_base") is not None

    def _seed_stored(self):
        """Whether the class keys' seed is stored already"""
        with self._lock, self.sessionmaker() as session:
            return session.get(db.Secret, "key_mgr_seed") is not None

    def _record_base_kept(self, kept):
        """Record whether this start found the per-port M_Key base stored

        A start that stored the base can't begin per-port keys: the next
        start, after a backup that holds it, can (see
        specs/secured-profile.md, Per-port M_Keys). The start records it for
        the checks' arming to read, and in HA mode, for a later term's
        leader. Every start overwrites it.
        """
        for attempt in range(2):
            with self.fenced_session() as session:
                try:
                    row = session.get(db.State, BASE_KEPT)
                    if row is None:
                        session.add(db.State(name=BASE_KEPT, value=int(kept)))
                    else:
                        row.value = int(kept)
                    session.commit()
                except sa.exc.IntegrityError:
                    # Another process created the row first; overwrite it.
                    session.rollback()
                    if attempt:
                        raise
                    continue
                return

    def base_kept(self):
        """Whether the running manager's start found the per-port M_Key base
        already stored, so that it may begin per-port keys; False if no start
        has recorded it"""
        with self._lock, self.sessionmaker() as session:
            row = session.get(db.State, BASE_KEPT)
            return bool(row is not None and row.value)

    def config_hash(self):
        """This configuration's hash, as HA mode's epochs use it: an HMAC
        keyed by a secret in the database, generated once, so that a hash
        that's recorded, as a failed per-port M_Key turn-on's is, doesn't let
        anyone who sees it test guesses of a key set in [opensm_conf]. The
        same in single node, so that a single-node database moved to HA mode
        keeps its record's meaning."""
        if self._config_hash is not None:
            return self._config_hash
        for attempt in range(2):
            with self._lock, self.sessionmaker() as session:
                row = session.get(db.Secret, CONFIG_HASH_KEY)
                if row is None:
                    row = db.Secret(name=CONFIG_HASH_KEY, value=secrets.token_hex(32))
                    session.add(row)
                    try:
                        session.commit()
                    except sa.exc.IntegrityError:
                        # Another process stored one first: read it back.
                        session.rollback()
                        if attempt:
                            raise
                        continue
                key = row.value
            self._config_hash = config_mod.config_hash(self.config, key)
            return self._config_hash

    def may_apply(self):
        """Whether OpenSM may be restarted to apply the per-port M_Key
        target: not while a freeze holds this leader"""
        return not (self.leader_held is not None and self.leader_held())

    def request_apply(self, why):
        """Restart OpenSM so that its start applies the per-port M_Key
        target: in single node, stop it, and the applier's next iteration
        starts it again, as after OpenSM stops; in HA mode, ask the
        coordinator to step down and release the lease, so that a
        takeover's start, possibly this node's own, applies it
        (specs/zero-touch.md, Applying)"""
        if self.config.ha:
            self.apply_requested = why
            return
        LOG.warning("Restarting OpenSM: %s", why)
        self.driver.stop()
        self._written = None
        self._wakeup.set()

    def _key(self, name):
        """The key OpenSM uses, if any: an override, or a hardened one"""
        if name in self.config.opensm_conf:
            return self.config.opensm_conf[name]
        if name in self.config.hardening_groups:
            return self.keys()[name]
        return None

    def _fabric(self, switches=None):
        """The fabric, with switches the prober found if it was given them:
        with per-port keys, ibswitches -y <m_key> can't reach a re-keyed
        port"""
        if switches is None:
            return self.driver.fabric(
                m_key=self._key("m_key"), sa_key=self._key("sa_key")
            )
        return self.driver.fabric(
            m_key=self._key("m_key"), sa_key=self._key("sa_key"), switches=switches
        )

    def _write_opensm_conf(self, port_keys=False):
        """Write opensm.conf; port_keys is whether OpenSM starts with
        per-port M_Keys on, which a start decides once it has verified the
        ports"""
        if self.config.driver != "managed":
            return
        groups = self.class_keys.groups(self.config.hardening_groups)
        if port_keys:
            # On while the group is no longer named, at a turn-off whose
            # verify failed: OpenSM then stays on the previous target.
            groups = groups | {port_keeper.GROUP}
        overrides = dict(self.config.opensm_conf)
        if "key_mgr_seed" in overrides:
            # The stored spelling, which _keep_seed checked the override
            # against, so that OpenSM can't parse it differently
            overrides["key_mgr_seed"] = self.keys()["key_mgr_seed"]
        generated = {}
        if self.allowed_sms.active():
            if self._allowed_list is None:
                raise ReloadError("No allowed_sm_guids list was worked out")
            generated[allowed_sm.OPTION] = self._allowed_list
            if allowed_sm.OPTION in overrides:
                # The manager's spelling of the override, which the start's
                # checks passed
                overrides[allowed_sm.OPTION] = self._allowed_list
        content = opensm_conf.render(
            overrides,
            hardening=groups,
            keys=(
                self.keys()
                if groups
                & {"m_key", "sm_key", "sa_key", port_keeper.GROUP, class_keys.GROUP}
                else None
            ),
            key_lease_period=self.config.key_lease_period,
            port_keys=port_keys,
            generated=generated,
            guid=self._opensm_guid,
        )
        # The keys are secrets.
        partitions.write_atomically(self.config.opensm_conf_file, content, 0o600)
        # Which classes OpenSM may now key, for the turn-off guard
        self.class_keys.record(groups, overrides)

    def _key_leases(self):
        """The key leases opensm.conf gets, as "name N s" or "name permanent",
        for the start log: what's written, not what's asked for"""
        if self.config.driver != "managed":
            return ""
        leases = {
            name: str(self.config.key_lease_period)
            for group in self.class_keys.groups(self.config.hardening_groups)
            for name in opensm_conf.HARDENING[group]
            if opensm_conf.is_key_lease(name)
        }
        leases.update(
            (name, value)
            for name, value in self.config.opensm_conf.items()
            if opensm_conf.is_key_lease(name)
        )
        return ", ".join(
            f"{name} {'permanent' if value.strip() in ('0', '0x0') else value + ' s'}"
            for name, value in sorted(leases.items())
        )

    # Syncing OpenSM

    def start(self):
        """Write the current state, start OpenSM, then keep it in sync"""
        # Before anything is written or started, so that a refused seed
        # leaves OpenSM as it was. Whether the base was stored is read first,
        # since _keep_seed stores every missing key, the base too.
        if self.config.ha and self.term:
            # The leader fence, raised and committed before any record is
            # read: a fenced session that only reads rolls its raise back, so
            # Galera would certify nothing against it, and a deposed
            # leader's write could land between these reads and the first
            # write (specs/ha.md, The secured profile).
            self._claim_fence()
        base_kept = self._base_stored()
        seed_kept = self._seed_stored()
        self._stores_late_keys = True
        self.port_keeper.refuse_start()
        self.class_keys.refuse_start(seed_kept)
        self._keep_seed()
        # In HA mode, behind the leader fence, which this raises first.
        self._record_base_kept(base_kept)
        self._stop.clear()
        # Counted afresh for each OpenSM this manager starts
        self.unanswered_checks = 0
        self.failed_applies = 0
        self.missing_checks = 0
        self._seen_checks = {}
        self.apply_requested = None
        # A new leader inherits a contested check: its first sweep then
        # doesn't count until a check passes (see Job completion).
        with self._lock, self.sessionmaker() as session:
            applied = session.get(db.Applied, 1)
            self._contested_fabric = bool(applied and applied.contested)
            # And one that found switches missing: no sweep counts in full
            # until a check passes and the leader sweeps again.
            self._missing_fabric = bool(applied and applied.missing)
        self._fresh_due = False
        LOG.info(
            "OpenSM hardening: %s; key leases written: %s",
            ", ".join(sorted(self.config.hardening_groups)) or "none",
            self._key_leases() or "none",
        )
        overridden = sorted(
            name for name in self.config.opensm_conf if opensm_conf.is_key_lease(name)
        )
        if overridden and self.config.driver == "managed":
            # Easy to miss when key_lease_period is meant to cover every key
            LOG.warning(
                "[opensm_conf] sets %s, which wins over [opensm] key_lease_period",
                ", ".join(overridden),
            )
        try:
            self._start_opensm()
        except ReloadError as e:
            if not (self.port_keeper.active() or self.allowed_sms.active()):
                raise
            # A start with per-port M_Keys can fail for a reason the next
            # one may not have, such as a prober that couldn't run, or a
            # fabric part-way through a turn-on, and so can one with allowed
            # SMs, whose port probe may fail while the image is pulled: the
            # applier's check starts OpenSM again at every interval, as
            # after OpenSM stops.
            LOG.error("Failed to start OpenSM, retrying at every check: %s", e)
        self._thread = threading.Thread(target=self._run, name="applier", daemon=True)
        self._thread.start()
        self._wakeup.set()

    def stop(self):
        self.halt()
        self.driver.stop()

    def halt(self):
        """Stop the applier, leaving OpenSM to whoever stops it: in HA mode,
        the coordinator, which verifies that it stopped"""
        self._stop.set()
        self._wakeup.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()
        self._thread = None

    def iteration_age(self):
        """How long the applier's current iteration has run, or 0 between
        iterations: the coordinator's liveness check (see specs/ha.md)"""
        started = self._iteration_started
        return 0.0 if started is None else time.monotonic() - started

    def _run(self):
        while not self._stop.is_set():
            self._wakeup.wait(self.config.check_interval)
            self._wakeup.clear()
            if self._stop.is_set():
                return
            self._iteration_started = time.monotonic()
            try:
                self._check_opensm()
                self.reconcile()
            except Exception:
                LOG.exception("Failed to sync OpenSM")
                time.sleep(RETRY_DELAY)
                self._wakeup.set()
            finally:
                self._iteration_started = None

    def _start_opensm(self):
        """Write the current state's files and start OpenSM with them

        If the current state can't be rendered, OpenSM starts with the last
        partitions file, which passed the checks when it was written, rather
        than not at all, and the next sync deals with the state.

        With allowed SMs, this host's ports are read first, and a list that
        would lock OpenSM out refuses the start with ReloadError.
        """
        self._allowed_list = None
        self._seen_checks = {}
        # A scan of an earlier OpenSM, or term, places nothing for this one,
        # and its counts of the hosts' physical ports start again.
        self._last_scan = None
        self._resweeps = set()
        self._unfound = {}
        self._sightings = {}
        if self.allowed_sms.active():
            self._allowed_list = self.allowed_sms.prepare()
        if self.config.driver == "managed":
            self._opensm_guid = self.driver.choose_port()
        self.class_keys.reset()
        self.sa_rate.reset()
        self._write_opensm_conf()
        # What OpenSM starts with is recorded as swept only if the driver saw
        # OpenSM's first sweep read it; a driver may not start OpenSM at all.
        self._written = None
        while True:
            try:
                content, generation, attribution = self._render()
            except partitions.InvalidPartitions as e:
                if not os.path.exists(self.config.partitions_file):
                    raise
                LOG.error(
                    "Starting OpenSM with the last partitions file, since the "
                    "current state can't be rendered: %s",
                    e,
                )
                with open(self.config.partitions_file) as f:
                    self._extend_held(f.read(), None)
                self._driver_start()
                return
            stamped = self._stamp(content)
            self._extend_held(stamped, generation)
            partitions.write_atomically(self.config.partitions_file, stamped)
            try:
                report = self._driver_start()
            except PartitionsRejected as e:
                if self._quarantine_line(e, attribution, generation):
                    continue
                body = self._last_swept()
                if not body:
                    raise
                self._unattributable(str(e), generation)
                LOG.error("Starting OpenSM with the last swept partitions")
                restored = self._stamp(_body(body))
                self._extend_held(restored, self._last_swept_generation())
                partitions.write_atomically(self.config.partitions_file, restored)
                self._driver_start()
                return
            # A start that the driver saw sweep is a sweep, with its pkey
            # errors; otherwise the next sync sweeps and records it.
            # Not while another SM may have acted: a sweep then counts only
            # after a passing check, so the next sync sweeps again.
            if report is not None and not self._contested_fabric:
                self._record(stamped, generation, attribution, report)
            return

    def _driver_start(self):
        """Start OpenSM: with per-port M_Keys, through the steps before and
        after each start (specs/secured-profile.md, Per-port M_Keys)"""
        if not self.port_keeper.active():
            return self.driver.start()
        return self.port_keeper.start(self.driver.start)

    def _check_opensm(self):
        """Start OpenSM again if it has stopped, with the current state, or,
        in HA mode, tell the coordinator, which steps down"""
        if self.driver.running():
            return
        if self.on_opensm_stopped is not None:
            self._written = None
            self.on_opensm_stopped()
            return
        LOG.error("OpenSM isn't running; starting it again")
        try:
            self._start_opensm()
        except (OSError, ReloadError, partitions.InvalidPartitions) as e:
            LOG.error("Failed to start OpenSM: %s", e)

    def _state(self, session):
        """Return the generation, and the networks, ports and native pkeys,
        with their members, to render"""
        state = session.get(db.State, GENERATION)
        generation = state.value if state is not None else 0
        quarantined = {
            (q.kind, q.object_id) for q in session.scalars(sa.select(db.Quarantine))
        }
        networks = [
            n
            for n in session.scalars(sa.select(db.Network))
            if ("network", n.id) not in quarantined
        ]
        kept = {n.id for n in networks}
        ports = [
            p
            for p in session.scalars(sa.select(db.Port))
            if p.network_id in kept and ("port", p.id) not in quarantined
        ]
        native = {
            row.pkey: (row, [])
            for row in session.scalars(sa.select(db.NativePkey))
            if not row.removing
            and ("pkey", partitions.native_pkey_id(row.pkey)) not in quarantined
        }
        for row in session.scalars(sa.select(db.NativeMember)):
            member = ("member", partitions.native_member_id(row.pkey, row.guid))
            if row.pkey in native and not row.removing and member not in quarantined:
                native[row.pkey][1].append(row)
        return generation, networks, ports, list(native.values())

    def _render_state(self, generation, networks, ports, native):
        """Render and check networks and ports, and attribute the result"""
        members = {}
        for port in ports:
            members.setdefault(port.network_id, []).append(int(port.guid, 16))
        pairs = [(network, members.get(network.id, [])) for network in networks]
        content = partitions.render(self.config, pairs, generation, self.template)
        content = partitions.append_native(content, self.config, native)
        partitions.validate(
            content,
            {n.pkey: set(guids) for n, guids in pairs if n.pkey is not None},
            {guid for n, guids in pairs if n.pkey is None for guid in guids},
            flat_pkey=self.config.flat_pkey,
            shared_default=self.config.shared_default_partition,
            native={
                row.pkey: {int(m.guid, 16): m.membership for m in members}
                for row, members in native
            },
        )
        by_pkey = {n.pkey: n.id for n in networks if n.pkey is not None}
        if any(n.pkey is None for n in networks):
            by_pkey[self.config.flat_pkey] = "flat"
        attribution = partitions.attribute(
            content,
            by_pkey,
            {int(p.guid, 16): p.id for p in ports},
            native={row.pkey for row, _members in native},
        )
        return content, attribution

    def _render(self):
        """Render the recorded state, quarantining the objects that break
        the checks; return the file, its generation and its attribution

        Raise InvalidPartitions if the state can't be rendered for a reason
        that no object accounts for, such as a broken template.
        """
        while True:
            with self._lock, self.sessionmaker() as session:
                # Never from a node still catching up, which would render an
                # older state (see Galera specifics)
                db.check_serving(session)
                generation, networks, ports, native = self._state(session)
                try:
                    content, attribution = self._render_state(
                        generation, networks, ports, native
                    )
                    return content, generation, attribution
                except partitions.InvalidPartitions as e:
                    e.generation = generation
                    culprits = [
                        ("network", n.id) for n in networks if n.pkey in e.pkeys
                    ]
                    culprits += [
                        ("port", p.id) for p in ports if int(p.guid, 16) in e.guids
                    ]
                    for row, members in native:
                        if row.pkey in e.pkeys:
                            culprits.append(
                                ("pkey", partitions.native_pkey_id(row.pkey))
                            )
                        culprits += [
                            ("member", partitions.native_member_id(m.pkey, m.guid))
                            for m in members
                            if int(m.guid, 16) in e.guids
                        ]
                    # Each round leaves out at least one more object, so
                    # this ends.
                    if not self._quarantine(session, culprits, str(e), generation):
                        e.generation = generation
                        raise
                    session.commit()

    @staticmethod
    def _quarantine(session, culprits, reason, generation):
        """Leave objects out of the partitions file until they're sent again,
        and fail their jobs, and those of a network's ports, up to the
        generation that was rendered; return how many were quarantined

        An object sent again since that generation is left alone: what was
        rendered isn't what it is now, and its new request releases it anyway.
        """
        count = 0
        for kind, object_id in culprits:
            newer = session.scalar(
                sa.select(db.Job.id).where(
                    db.Job.object_id == object_id, db.Job.generation > generation
                )
            )
            if kind == "pkey":
                # Creating it, or adding to it, makes no job of its own.
                row = session.get(db.NativePkey, int(object_id, 16))
                newer = row is None or row.generation > generation or None
            if newer is not None:
                continue
            count += 1
            LOG.error("Quarantining %s %s: %s", kind, object_id, reason)
            session.merge(db.Quarantine(kind=kind, object_id=object_id, reason=reason))
            if kind == "network":
                ids = [object_id] + list(
                    session.scalars(
                        sa.select(db.Port.id).where(db.Port.network_id == object_id)
                    )
                )
                operations = ("put_network", "put_port")
            elif kind == "pkey":
                ids = [
                    partitions.native_member_id(int(object_id, 16), guid)
                    for guid in session.scalars(
                        sa.select(db.NativeMember.guid).where(
                            db.NativeMember.pkey == int(object_id, 16)
                        )
                    )
                ]
                operations = ("put_member",)
            elif kind == "member":
                ids, operations = [object_id], ("put_member",)
            else:
                ids, operations = [object_id], ("put_port",)
            session.execute(
                sa.update(db.Job)
                .where(
                    db.Job.object_id.in_(ids),
                    db.Job.operation.in_(operations),
                    db.Job.status.in_(OPEN),
                    db.Job.generation <= generation,
                    # A waiting request wasn't rendered.
                    db.Job.id.not_in(sa.select(db.Deferred.job_id)),
                )
                .values(
                    status=db.JobStatus.FAILED,
                    error=f"Quarantined {kind} {object_id}: {reason}",
                    finished_at=_now(),
                )
            )
        return count

    def _stamp(self, content):
        """Add an apply counter, so that OpenSM sees a changed file on every
        apply, and runs a pkey sweep. It goes last, so that OpenSM's line
        numbers are those of the attribution."""
        with self._lock, self.sessionmaker() as session:
            count = _increment(session, APPLIES)
            session.commit()
        return content + f"{APPLY_PREFIX}{count}\n"

    @staticmethod
    def _applied(session):
        applied = session.get(db.Applied, 1)
        if applied is None:
            applied = db.Applied(id=1)
            session.add(applied)
            session.flush()
        return applied

    # The possibly held memberships (specs/ha.md, While a switch is missing)

    @staticmethod
    def _locked_applied(session):
        """applied, locked until the transaction ends, so that a write of the
        possibly held map by another process waits rather than interleaves"""
        applied = session.get(db.Applied, 1, with_for_update=True)
        if applied is None:
            applied = db.Applied(id=1)
            session.add(applied)
            session.flush()
        return applied

    def _stale(self, applied):
        """Whether a later term's leader has written applied or its map"""
        return bool(
            self.term
            and (
                (applied.term or 0) > self.term or (applied.held_term or 0) > self.term
            )
        )

    def _extend_held(self, content, generation):
        """Add a body's memberships to the possibly held map before it's
        written to OpenSM's file, in a compare-and-set on the term: raises
        StaleLeader, and the body isn't written, if a later term's leader
        has written it

        If applied records a sweep of a body the map never saw, as another
        version's leader in a rolling upgrade may have made, the map may
        lack what that body removed: it is no longer complete.
        """
        with self._lock, self.sessionmaker() as session:
            applied = self._locked_applied(session)
            if self._stale(applied):
                session.rollback()
                raise StaleLeader(
                    f"A later term's leader has written the possibly held "
                    f"memberships; term {self.term} no longer leads"
                )
            hosts = dict(session.execute(sa.select(db.Port.guid, db.Port.host)).all())
            held = partial.Held.loads(applied.held)
            if (
                self.term
                and held.complete
                and (applied.held_term or 0) not in (self.term, self.term - 1)
            ):
                # Every takeover raises the term by one: another term led
                # between, and may have written a body it never recorded,
                # as an older version's leader that crashed would have.
                LOG.warning(
                    "The possibly held memberships were last written in term "
                    "%s, before term %s: not complete until a sweep of the "
                    "whole fabric",
                    applied.held_term,
                    self.term - 1,
                )
                held.complete = False
            if applied.body and not held.saw(applied.generation, applied.body):
                if held.complete:
                    LOG.warning(
                        "Generation %s was swept without the possibly held "
                        "memberships seeing it: no port's grant completes "
                        "while a switch is missing until a sweep of the whole "
                        "fabric",
                        applied.generation,
                    )
                held.complete = False
                # What OpenSM last swept may still be held too.
                held.add(
                    partial.body_entries(applied.body, hosts),
                    applied.generation,
                    applied.body,
                )
            held.add(partial.body_entries(content, hosts), generation, content)
            applied.held = held.dumps()
            applied.held_term = self.term
            session.commit()

    def _last_swept_generation(self):
        with self._lock, self.sessionmaker() as session:
            applied = session.get(db.Applied, 1)
            return applied.generation if applied else None

    def _block_held_reset(self, session):
        """--confirm-fabric removed an expected switch: it may be a hung one,
        still forwarding, so the map isn't reset again until --reset-held"""
        applied = self._locked_applied(session)
        held = partial.Held.loads(applied.held)
        # Every confirmation that drops a switch moves the mark on, so that
        # only a check that judged its list lets --reset-held run alone.
        check = _aware(applied.check_time)
        held.blocked_after = check.timestamp() if check is not None else 0
        newly = not held.blocked
        held.blocked = True
        applied.held = held.dumps()
        if newly:
            LOG.warning(
                "An expected switch was removed: the pkeys and hosts its ports may "
                "hold stay tainted until --reset-held, once it's unplugged or wiped"
            )

    def reset_held(self, confirmed=False):
        """--reset-held: reset the possibly held map to the swept body's
        memberships, plus those of the GUIDs with pkey errors in that sweep,
        and let it reset itself again; return the pkeys and hosts it
        untaints (specs/ha.md, Possibly held memberships).

        confirmed: it runs after a --confirm-fabric in the same command,
        which has just recorded every switch the fabric has. On its own, it
        resets only while a confirmation's block is set, and returns None,
        changing nothing, without one: the map resets itself at a passing
        check. On its own it also needs the evidence the confirmation
        would have given: a fresh passing check, taken after the block was
        set, with no fresh sweep due (_held_reset_refusal); otherwise it
        raises PortKeysError, since an expected switch may be missing, and
        maybe hung. It raises PortKeysError too if the latest body written
        isn't the one swept, as while a write or its sweep is under way; the
        block stays, so that a rerun needs no second confirmation."""
        with self._lock, self.sessionmaker() as session:
            applied = self._locked_applied(session)
            held = partial.Held.loads(applied.held)
            if not confirmed and not held.blocked:
                session.rollback()
                return None
            refusal = self._sweep_refusal(applied)
            if refusal is not None:
                session.rollback()
                raise port_keeper.PortKeysError(
                    f"{refusal}, so the memberships ports may hold weren't reset"
                )
            refusal = None if confirmed else self._held_reset_refusal(applied, held)
            if refusal is not None:
                session.rollback()
                raise port_keeper.PortKeysError(
                    f"{refusal}, so the memberships ports may hold weren't reset: "
                    "run it again once a check passes, or, if the missing "
                    "switches are gone, run --confirm-fabric --reset-held, which "
                    "drops them"
                )
            if not (
                applied.body
                and held.latest_is(applied.body)
                and held.saw(applied.generation, applied.body)
            ):
                session.rollback()
                raise port_keeper.PortKeysError(
                    "the latest partitions written haven't been swept yet, so "
                    "the memberships ports may hold weren't reset: run it again "
                    "once the manager's sweep has finished"
                )
            hosts = held.tainted_hosts()
            errors = set(json.loads(applied.pkey_errors or "[]")) - {UNATTRIBUTED}
            pkeys = held.reset(errors)
            applied.held = held.dumps()
            # held_term stays the last leader's: this command leads no term,
            # and the reset needs no compare-and-set of its own. It ran on
            # applied locked, against the body the last sweep recorded, so a
            # leader's later extension sees it and adds to it, and a later
            # term's leader judges the map by that leader's term as before.
            session.commit()
        return sorted(pkeys), sorted(hosts - held.tainted_hosts())

    @staticmethod
    def _sweep_refusal(applied):
        """Why the last sweep isn't evidence of what OpenSM set, as
        _reset_held_if_fresh also requires, with what to deal with first; or
        None. Both --reset-held paths refuse on it."""
        if UNATTRIBUTED in json.loads(applied.pkey_errors or "[]"):
            return (
                "the last sweep had a pkey error that OpenSM's log tied to no "
                "port, so any port may still hold what it should have lost: "
                "find its cause in OpenSM's log, and run it again once a sweep "
                "has none"
            )
        cleared = json.loads(applied.enforcement_errors or "[]")
        if cleared:
            return (
                "OpenSM cleared the enforcement of switch ports ("
                + ", ".join(cleared)
                + "): deal with them first, as the README's \"When a switch "
                'port stops enforcing partitions" says (--show-enforcement-errors '
                "lists them), then run it again"
            )
        return None

    def _held_reset_refusal(self, applied, held):
        """Why --reset-held on its own can't reset now, or None: the
        persisted forms of what a passing check's own reset needs
        (_reset_held_if_fresh), from a check fresh as job completion counts
        it, and taken after the block was set, so that it judged the
        switches the confirmation recorded. A missing switch is listed only
        by a check that judged the switches, so no list of them is trusted
        here: a check that couldn't query the fabric lists none."""
        check = _aware(applied.check_time)
        if not applied.check_ok or applied.contested or check is None:
            detail = applied.check_detail or "no fabric check is recorded"
            return f"the last fabric check didn't pass ({detail})"
        age = (_now() - check).total_seconds()
        if age > 2 * self.config.check_interval:
            return f"the last fabric check is {age:.0f} s old: the manager may be down"
        if applied.missing:
            return (
                "switches were missing, and the fresh sweep due since they "
                "returned hasn't been made"
            )
        if held.blocked_after is None or check.timestamp() <= held.blocked_after:
            return "no fabric check has passed since the confirmation"
        return None

    @staticmethod
    def _host_ports(session):
        """Each host's learnt physical ports, {host: {GUID}}, without those
        kept as learnt for no host after a conflicting learn"""
        found = {}
        for row in session.scalars(sa.select(db.HostPort)):
            if row.host:
                found.setdefault(row.host, set()).add(row.guid)
        return found

    @staticmethod
    def _open_grants(session, generation=None):
        """The open grants applied by generation, if given, as (job, effect,
        the live port's vnic_type) triples, oldest first"""
        waiting = set(session.scalars(sa.select(db.Deferred.job_id)))
        found = []
        for job in session.scalars(
            sa.select(db.Job).where(db.Job.status.in_(OPEN)).order_by(db.Job.id)
        ):
            effect = effects.loads(job.effect)
            if job.id in waiting or not partial.is_grant(effect):
                continue
            if generation is not None and job.generation > generation:
                continue
            port = (
                session.get(db.Port, effect["port"])
                if effect.get("kind") == "port"
                else None
            )
            found.append((job, effect, port.vnic_type if port is not None else None))
        return found

    @staticmethod
    def _grant_place(effect, vnic_type, scan_, host_ports):
        """Where a scan places a port grant's GUID: as the scan has it, or,
        for a virtual function whose GUID the dump doesn't list at all, by
        its host's learnt physical ports; None if it isn't placed"""
        guids = effect.get("guids", [])
        if effect.get("kind") != "port" or not guids:
            return None
        where = scan_["placed"].get(guids[0])
        if (
            where is not None
            or guids[0] in scan_["listed"]
            or not partial.is_virtual_function(effect, vnic_type)
        ):
            return where
        host = effect.get("host")
        return partial.host_place(host, scan_["placed"], host_ports.get(host))

    def _sweep_placements(self, session, generation):
        """What a sweep records of the last scan before it: the places of
        the GUIDs its open grants involve, and the scan's mark and term"""
        scan_ = self._last_scan
        if scan_ is None or scan_["term"] != self.term or scan_["mark"] is None:
            return None
        host_ports = self._host_ports(session)
        guids = {}
        for _job, effect, vnic_type in self._open_grants(session, generation):
            where = self._grant_place(effect, vnic_type, scan_, host_ports)
            if where is not None:
                guids[effect["guids"][0]] = where
        return {
            "mark": list(scan_["mark"]),
            "term": self.term,
            "guids": dict(sorted(guids.items())),
        }

    def _placement_moved(self):
        """Whether an open grant's GUID, or for a virtual function its host's
        physical ports, the last scan places where the last sweep's records
        don't, so that a sweep now may complete it: once for each place it
        is seen in, so that this is bounded (specs/ha.md, Where a port is)"""
        scan_ = self._last_scan
        if (
            not self._missing_fabric
            or scan_ is None
            or scan_["term"] != self.term
            or scan_["mark"] is None
        ):
            return False
        with self._lock, self.sessionmaker() as session:
            applied = session.get(db.Applied, 1)
            if applied is None:
                return False
            recorded = json.loads(applied.placements or "null") or {}
            swept = (
                recorded.get("guids", {}) if recorded.get("term") == self.term else {}
            )
            host_ports = self._host_ports(session)
            grants = self._open_grants(session, applied.generation)
            # Forget the jobs that have ended, so that the set stays as
            # small as the open jobs
            open_ids = {job.id for job, _effect, _vnic in grants}
            self._resweeps = {seen for seen in self._resweeps if seen[0] in open_ids}
            for job, effect, vnic_type in grants:
                where = self._grant_place(effect, vnic_type, scan_, host_ports)
                if where is None:
                    continue
                guid = effect["guids"][0]
                if swept.get(guid) == where:
                    continue
                # By job and place: a later job at the same place gets its
                # own sweep.
                seen = (job.id, json.dumps(where, sort_keys=True))
                if seen in self._resweeps:
                    continue
                self._resweeps.add(seen)
                return True
        return False

    def _record(self, content, generation, attribution, report):
        """Record what OpenSM swept"""
        with self._lock, self.sessionmaker() as session:
            applied = self._applied(session)
            if self.term and (applied.term or 0) > self.term:
                # A deposed leader's late write: the successor's sweep stands.
                LOG.error("Not recording a sweep of term %s", self.term)
                session.rollback()
                return
            applied.generation = generation
            applied.term = self.term
            applied.body = content
            applied.attribution = json.dumps(attribution, sort_keys=True)
            # A sweep is judged only by a fabric check taken after it.
            applied.check_ok = False
            applied.check_partial = False
            applied.check_placed = "[]"
            applied.check_detail = "Not checked since the last sweep"
            placements = self._sweep_placements(session, generation)
            applied.placements = None if placements is None else json.dumps(placements)
            if self._fresh_due:
                # The fresh sweep after a partial period: started after a
                # passing check that followed the last that found switches
                # missing, so it counts in full.
                self._fresh_due = False
                self._missing_fabric = False
            applied.missing = self._missing_fabric
            pkey_errors = report.pkey_errors if report else set()
            # With per-port M_Key rows, ports OpenSM couldn't reach hold
            # jobs too.
            unreached, unattributed = self.port_keeper.sweep_errors(session, report)
            recorded = sorted(f"{g:016x}" for g in pkey_errors | unreached)
            if (report and report.unattributed) or unattributed:
                recorded.append(UNATTRIBUTED)
            applied.pkey_errors = json.dumps(recorded)
            # Cleared enforcement stays recorded until an operator clears it,
            # since a later sweep needn't report it again.
            enforcement = set(json.loads(applied.enforcement_errors or "[]"))
            enforcement |= report.enforcement_errors if report else set()
            applied.enforcement_errors = json.dumps(sorted(enforcement))
            session.commit()
        for guid in sorted(pkey_errors):
            LOG.error("OpenSM couldn't set the pkey table of 0x%016x", guid)
        if report and report.unattributed:
            LOG.error(
                "OpenSM couldn't set a pkey table it names no port GUID for, "
                "so no job of this sweep completes"
            )
        self._sweeps += 1
        self._written = content

    def _last_swept(self):
        with self._lock, self.sessionmaker() as session:
            applied = session.get(db.Applied, 1)
            return applied.body if applied else None

    def _needs_sync(self):
        """Why OpenSM needs the partitions file applied, if it does

        The recorded state is the source of truth. The file is rewritten
        and applied if it isn't what the manager last applied, for example
        after someone edited it, or after an apply failed; if the recorded
        state has changed, or no longer renders to it, for example after it
        changed in the database without a job; or if OpenSM couldn't set
        some ports' pkey tables.
        """
        with self._lock, self.sessionmaker() as session:
            state = session.get(db.State, GENERATION)
            generation = state.value if state is not None else 0
            applied = session.get(db.Applied, 1)
            applied_generation = applied.generation if applied else None
            blocked = self._blocked_by_pkey_errors(session, applied)
        if generation == self._failed_generation:
            # Not this generation again, but OpenSM must be on the last
            # swept file.
            return RESTORE if self._written is None else None
        if self._written is None:
            return "the last apply wasn't confirmed"
        if generation != applied_generation:
            return "the recorded state has changed"
        try:
            with open(self.config.partitions_file) as f:
                on_disk = f.read()
        except OSError:
            on_disk = None
        if on_disk != self._written:
            return "the partitions file was changed outside the manager"
        try:
            content, _generation, _attribution = self._render()
        except partitions.InvalidPartitions:
            return "the recorded state can't be rendered"
        if _body(content) != _body(self._written):
            return "the recorded state renders differently"
        if blocked:
            # Only while a job waits on them, so that a port that keeps
            # failing doesn't have the shared fabric swept forever
            return "OpenSM couldn't set the pkey tables of ports with open jobs"
        if self._placement_moved():
            return "an open grant was placed only after its sweep"
        return None

    def _blocked_by_pkey_errors(self, session, applied):
        """Whether an open job waits on the last sweep's pkey errors"""
        errors = set(json.loads(applied.pkey_errors or "[]")) if applied else set()
        if not errors:
            return False
        waiting = set(session.scalars(sa.select(db.Deferred.job_id)))
        for job in session.scalars(sa.select(db.Job).where(db.Job.status.in_(OPEN))):
            if job.id in waiting:
                continue
            if self._given_up(job):
                # No deadline ends it, so this does.
                continue
            if UNATTRIBUTED in errors:
                return True
            if errors & set(effects.loads(job.effect).get("guids", [])):
                return True
        return False

    def sync(self):
        """Make OpenSM's partitions match the recorded state"""
        if not self.driver.running():
            return
        if self._contested_fabric:
            # Another master could undo a sweep made now; wait for a check
            # that passes, then sweep, then check again.
            LOG.warning("Not applying the partitions while another SM may act")
            return
        reason = self._needs_sync()
        if reason is None:
            return
        if reason == RESTORE:
            self._restore()
            return
        LOG.info("Applying the partitions: %s", reason)
        error = ""
        attempt = 0
        while attempt < self.config.apply_attempts:
            attempt += 1
            try:
                content, generation, attribution = self._render()
            except partitions.InvalidPartitions as e:
                self._unattributable(str(e), getattr(e, "generation", None) or 0)
                self._restore()
                return
            stamped = self._stamp(content)
            try:
                # Until OpenSM confirms it, the file isn't what was applied,
                # from before the map has it: a reset uses the latest body
                # only once it has been swept.
                self._written = None
                # Before the file is written: a body OpenSM may have read is
                # in the possibly held map, even if this crashes before the
                # sweep is recorded.
                self._extend_held(stamped, generation)
                partitions.write_atomically(self.config.partitions_file, stamped)
                report = self.driver.reload()
            except PartitionsRejected as e:
                if not self._quarantine_line(e, attribution, generation):
                    self._unattributable(str(e), generation)
                    self._restore()
                    return
                # Render again without them; that's not a failed attempt.
                attempt -= 1
                continue
            except (OSError, ReloadError) as e:
                error = str(e)
                LOG.warning("Attempt %d to apply the partitions failed: %s", attempt, e)
                if attempt < self.config.apply_attempts:
                    time.sleep(RETRY_DELAY)
                continue
            self._record(stamped, generation, attribution, report)
            self._failed_generation = None
            self.failed_applies = 0
            LOG.info("Applied generation %d", generation)
            return
        # Leave the file as it is: OpenSM may have applied it, the next sync
        # tries again, and the jobs fail at their deadlines.
        self.failed_applies += 1
        LOG.error("Failed to apply the partitions: %s", error)

    def _quarantine_line(self, error, attribution, generation):
        """Quarantine the objects of a line OpenSM couldn't parse that changed
        since the last sweep; return whether there were any"""
        if error.line is None:
            return False
        objects = attribution.get("lines", {}).get(str(error.line), [])
        with self._lock, self.sessionmaker() as session:
            applied = session.get(db.Applied, 1)
            before = json.loads(applied.attribution or "{}") if applied else {}
            changed = []
            for kind, object_id in objects:
                if (kind, object_id) == ("network", "flat"):
                    # The flat partition is no one network's.
                    continue
                if kind in ("network", "pkey"):
                    now = {
                        k
                        for k, v in attribution["partitions"].items()
                        if v == object_id
                    }
                    then = {
                        k
                        for k, v in before.get("partitions", {}).items()
                        if v == object_id
                    }
                else:
                    now = attribution["members"].get(object_id)
                    then = before.get("members", {}).get(object_id)
                if now != then:
                    changed.append((kind, object_id))
            if not changed or not self._quarantine(
                session, changed, str(error), generation
            ):
                return False
            session.commit()
        return True

    def _unattributable(self, reason, generation):
        """A failure of a rendered generation that no object accounts for:
        fail the jobs of the generations since the last sweep up to it, and
        don't try it again; requests since then are tried when synced"""
        LOG.error("Generation %d can't be applied: %s", generation, reason)
        with self._lock, self.sessionmaker() as session:
            applied = session.get(db.Applied, 1)
            applied_generation = applied.generation if applied else 0
            session.execute(
                sa.update(db.Job)
                .where(
                    db.Job.generation > applied_generation,
                    db.Job.generation <= generation,
                    db.Job.status.in_(OPEN),
                    db.Job.id.not_in(sa.select(db.Deferred.job_id)),
                    # A native API's change has no deadline, and stays open
                    # until a sweep has it: a failed removal would never
                    # be settled (specs/native-pkeys.md).
                    db.Job.deadline.is_not(None),
                )
                .values(status=db.JobStatus.FAILED, error=reason, finished_at=_now())
            )
            session.commit()
        self._failed_generation = generation

    def _restore(self):
        """Put OpenSM back on the last file it swept; the next sync retries
        if this fails"""
        body = self._last_swept()
        if not body:
            return
        LOG.warning("Restoring the last swept partitions")
        try:
            restored = self._stamp(_body(body))
            self._written = None
            self._extend_held(restored, self._last_swept_generation())
            partitions.write_atomically(self.config.partitions_file, restored)
            report = self.driver.reload()
        except (OSError, ReloadError) as e:
            LOG.error("Failed to restore the last partitions: %s", e)
            return
        with self._lock, self.sessionmaker() as session:
            applied = session.get(db.Applied, 1)
            generation = applied.generation
            attribution = json.loads(applied.attribution or "{}")
        self._record(restored, generation, attribution, report)

    # The fabric

    def check_fabric(self):
        """Check that OpenSM sees every expected switch, and no other subnet
        manager is master, and record the result

        A check that fails only because expected switches are missing is
        partial (specs/ha.md, While a switch is missing): it places the
        ports from its own scan, on which the grants of the sweep before it
        may complete. It is still a failed check everywhere else.
        """
        # Taken before the scan, so that a sweep start during it counts
        mark = self._sweep_mark()
        partial_ = False
        missing = set()
        scanned = None
        outcome = fabric = None
        try:
            # With per-port M_Key rows, the prober finds the switches.
            outcome = self.port_keeper.check()
            fabric = self._fabric(outcome.switches if outcome else None)
            # What OpenSM logged since the last check: SMs it ignored, and
            # what its class key managers reported
            findings = self._log_findings()
            sm_problems, sm_contested = self.allowed_sms.check(findings)
            if findings is not None and self.class_keys.watching():
                self.class_keys.report(findings)
            if findings is not None and self.sa_rate.watching():
                self.sa_rate.report(findings)
        except ReloadError as e:
            # Not knowing is no evidence either way: a contested fabric stays
            # contested until a check passes.
            ok, detail = False, f"Can't query the fabric: {e}"
            self.unanswered_checks += 1
            # Nor is it a check that saw the switches.
            self._seen_checks = {}
        else:
            self._keep_expected(fabric, outcome, sm_contested)
            self.unanswered_checks = 0
            self._only_missing = False
            ok, detail = self._judge(fabric)
            missing = set(self._judged_missing)
            if ok and outcome and outcome.problems:
                ok, detail = False, "; ".join(outcome.problems)
            if ok and sm_problems:
                ok, detail = False, "; ".join(sm_problems)
            contested_now = (fabric is not None and self._contested(fabric)) or (
                sm_contested
            )
            # Partial: it fails only because expected switches are missing.
            partial_ = (
                not ok
                and self._only_missing
                and not contested_now
                and not (outcome and (outcome.problems or not outcome.complete))
                and not sm_problems
                and self.failed_applies == 0
                and not self.enforcement_errors()
            )
            # Only a passing check ends a contest; one that fails for another
            # reason, such as a missing switch, which the other SM may sit
            # behind, doesn't. An ignored SM on a known SM port contests it
            # until a query of the port clears it.
            self._contested_fabric = contested_now or (
                self._contested_fabric and not ok
            )
            if self._contested_fabric:
                # Another master may have set pkey tables since the last
                # sweep, so it is no evidence: sweep again, once the check
                # passes, before any job completes.
                LOG.error(
                    "Another subnet manager acted; the last sweep no longer counts"
                )
                self._written = None
            if partial_:
                scanned = self._scan(outcome, fabric.switches)
                # A check that couldn't scan isn't partial: it fails as before.
                partial_ = scanned is not None
        if missing:
            # A sweep made while a switch is missing doesn't count once it
            # is back: OpenSM sets its ports later, in a sweep the manager
            # doesn't watch.
            self._missing_fabric = True
            self._fresh_due = False
        elif ok and self._missing_fabric:
            # Sweep again: jobs complete in full only on that fresh sweep,
            # and a passing check after it.
            if not self._fresh_due:
                LOG.warning(
                    "No expected switch is missing: sweeping again before any "
                    "job completes in full"
                )
            self._fresh_due = True
            self._written = None
        end = self._sweep_mark() if scanned is not None else None
        self._last_scan = (
            None
            if scanned is None
            else {
                "placed": scanned["placed"],
                "listed": scanned["listed"],
                "mark": mark,
                "term": self.term,
            }
        )
        if not ok:
            LOG.error("Fabric check failed: %s", detail)
        summary = None
        # Read outside the lock: the hosts' physical ports are learnt only
        # at a passing check, never a partial one.
        dump = self._dump() if ok else None
        adapters = self._passing_scan(outcome, fabric) if ok else None
        with self._lock, self.sessionmaker() as session:
            # Locked, since a passing check may reset the possibly held map:
            # a --confirm-fabric beside it that blocks the reset waits for
            # this transaction rather than being lost under it.
            applied = self._locked_applied(session)
            if self.term and (applied.term or 0) > self.term:
                session.rollback()
                return ok
            applied.check_ok, applied.check_detail = ok, detail
            applied.check_time = _now()
            applied.contested = self._contested_fabric
            applied.check_partial = partial_
            applied.check_placed = json.dumps(
                self._placed_since_sweep(
                    session, applied, scanned, end, missing, outcome is not None
                )
                if partial_
                else []
            )
            applied.missing_switches = json.dumps(
                [f"{guid:016x}" for guid in sorted(missing)]
            )
            applied.missing = self._missing_fabric
            if ok:
                self._reset_held_if_fresh(session, applied)
                if adapters is not None and outcome is None:
                    self._keep_adapter_links(applied, adapters)
            session.flush()
            if missing:
                summary = self.missing_summary(session)
            session.commit()
        if not (ok and dump):
            # Relearning needs two passing checks in a row that read a dump.
            self._sightings = {}
        if ok and (adapters is not None or dump):
            self._keep_host_ports(adapters, dump)
        if summary:
            # The alarm: what the missing switches hold
            LOG.error("%s", summary)
        if ok:
            # At a check that passes: arm the per-port M_Key turn-on, and
            # apply the target (specs/zero-touch.md)
            try:
                self.port_keeper.after_check()
            except (ReloadError, port_keeper.PortKeysError) as e:
                LOG.error("Can't arm or apply per-port M_Keys: %s", e)
        return ok

    # While a switch is missing (specs/ha.md)

    def _sweep_mark(self):
        """The driver's mark of the sweep starts OpenSM has logged, or None
        if it can't tell, when nothing is placed"""
        starts = getattr(self.driver, "sweep_starts", None)
        if starts is None or not self.driver.running():
            return None
        try:
            mark = starts()
        except ReloadError as e:
            LOG.warning("Can't read OpenSM's sweep starts: %s", e)
            return None
        return None if mark is None else list(mark)

    def _dump(self):
        """OpenSM's virtualization dump, or "" if it can't be read"""
        reader = getattr(self.driver, "virtualization_dump", None)
        if reader is None:
            return ""
        try:
            return reader()
        except ReloadError as e:
            LOG.warning("Can't read OpenSM's virtualization dump: %s", e)
            return ""

    def _scan(self, outcome, found=()):
        """This check's own scan, or None if it couldn't scan: where it
        places each port, {GUID as 16 hex digits: place}, in prober mode
        from the recorded links of the ports its verifies reached,
        otherwise from an ibnetdiscover scan, vports through the
        virtualization dump read with it; and the GUIDs that dump lists at
        all (specs/ha.md, Where a port is)"""
        try:
            physical = self._physical(outcome, found)
            if physical is None:
                return None
            reader = getattr(self.driver, "virtualization_dump", None)
            dump = reader() if reader is not None else ""
        except ReloadError as e:
            LOG.error("Can't scan the fabric to place its ports: %s", e)
            return None
        entries = scan.parse_virtualization_dump(dump)
        placed = scan.place(physical, entries)
        return {
            "placed": {scan.guid_text(guid): where for guid, where in placed.items()},
            "listed": {scan.guid_text(entry[0]) for entry in entries if entry[0]},
        }

    def _physical(self, outcome, found):
        """The adapter ports a check's scan places, {GUID: place}, or None
        if there's no scan; raises ReloadError if it fails"""
        if outcome is not None:
            with self._lock, self.sessionmaker() as session:
                ports, links = port_keeper.port_keys.load(session)
            return scan.from_verify(outcome.results, ports, links)
        scanner = getattr(self.driver, "scan", None)
        if scanner is None:
            return None
        physical = scanner(m_key=self._key("m_key"))
        # Only through switches the check found: one ibnetdiscover lists
        # that ibswitches didn't is no evidence of a place.
        found = {scan.guid_text(guid) for guid in found}
        return {guid: where for guid, where in physical.items() if where[1] in found}

    def _passing_scan(self, outcome, fabric):
        """At a passing check, the adapter ports its scan finds, {GUID as 16
        hex digits: place}, or None if it has none: in prober mode a full
        verify's, otherwise an ibnetdiscover scan at most once every
        confirm_checks checks, the last one's links being kept for the
        grants placed through hosts' physical ports (specs/ha.md, Where a
        port is)"""
        if fabric is None:
            # No fabric to check, as with the none driver
            return None
        if outcome is not None:
            if not outcome.full:
                return None
        else:
            self._checks_since_scan += 1
            if (
                self._checks_since_scan < self.config.confirm_checks
                and self._scanned_once
            ):
                return None
        try:
            physical = self._physical(outcome, fabric.switches)
        except ReloadError as e:
            LOG.warning("Can't scan the whole fabric's adapters: %s", e)
            return None
        if physical is None:
            return None
        self._checks_since_scan = 0
        self._scanned_once = True
        return {scan.guid_text(guid): where for guid, where in physical.items()}

    def _unattributed(self, session, applied, missing, prober):
        """The adapter ports the last passing scan found cabled to a switch
        now missing that are neither a learnt physical port, a recorded
        port's GUID nor a node row's port: each may be a physical port of a
        host that a virtual function could land on, behind a hung leaf"""
        missing = {scan.guid_text(guid) for guid in missing}
        if prober:
            ports, links = port_keeper.port_keys.load(session)
            adapters = {
                scan.guid_text(link.peer_guid)
                for link in port_keeper.port_keys.paired(links)
                if scan.guid_text(link.guid) in missing
                and (
                    ports.get(link.peer_guid) is None
                    or not ports[link.peer_guid].switch
                )
            }
        else:
            if applied.adapter_links is None:
                # No passing scan yet: nothing says what is behind it.
                return {"no passing scan yet"}
            adapters = {
                guid
                for guid, where in json.loads(applied.adapter_links).items()
                if where[1] in missing
            }
        rows = {row.guid: row.host for row in session.scalars(sa.select(db.HostPort))}
        attributed = {guid for guid, host in rows.items() if host}
        attributed |= set(session.scalars(sa.select(db.Port.guid)))
        for text in session.scalars(sa.select(db.Node.port_guids)):
            node = {g.lower() for g in json.loads(text or "[]")}
            # A node none of whose ports is learnt runs no instance's VF.
            # Once one is, it is a hypervisor, and a VF may land on any of
            # its ports: the others count only once learnt themselves.
            if not node & set(rows):
                attributed |= node
        return adapters - attributed

    def _placed_since_sweep(self, session, applied, scanned, end, missing, prober):
        """The open grants' GUIDs this check places where the last scan
        before the sweep had them, with no OpenSM sweep start logged from
        that scan to the end of this one but the watched sweep's own; a
        virtual function placed by its host's physical ports needs the
        same learnt set in the same places, its GUID listed by neither dump
        read, and every adapter behind a missing switch attributed"""
        recorded = json.loads(applied.placements or "null")
        if not recorded or recorded.get("term") != self.term or end is None:
            return []
        start = recorded.get("mark")
        if not start or start[0] != end[0] or end[1] - start[1] != 1:
            return []
        host_ports = self._host_ports(session)
        unattributed = None
        placed = []
        for guid, where in recorded.get("guids", {}).items():
            if where and where[0] == "host":
                if guid in scanned["listed"]:
                    continue
                if unattributed is None:
                    unattributed = self._unattributed(session, applied, missing, prober)
                    if unattributed:
                        LOG.warning(
                            "Adapter ports behind the missing switches aren't "
                            "known to be any host's, so no virtual function is "
                            "placed by its host's ports: %s",
                            ", ".join(sorted(unattributed)[:5]),
                        )
                if unattributed:
                    continue
                now = partial.host_place(
                    where[1], scanned["placed"], host_ports.get(where[1])
                )
            else:
                now = scanned["placed"].get(guid)
            if now == where:
                placed.append(guid)
        return sorted(placed)

    def _reset_held_if_fresh(self, session, applied):
        """At a passing check after a sweep that counts in full, with no
        unattributed error, unless --confirm-fabric removed an expected
        switch since the last reset: reset the possibly held map to the
        swept body's memberships, plus the entries of the GUIDs with pkey
        errors in that sweep. The map is complete from then on."""
        errors = set(json.loads(applied.pkey_errors or "[]"))
        if (
            self._written is None
            or self._missing_fabric
            or self._contested_fabric
            or (self.term and applied.term != self.term)
            or UNATTRIBUTED in errors
            or json.loads(applied.enforcement_errors or "[]")
            or (applied.held_term or 0) > self.term
        ):
            return
        held = partial.Held.loads(applied.held)
        if held.blocked or not held.known:
            return
        if not (
            held.latest_is(applied.body) and held.saw(applied.generation, applied.body)
        ):
            # The latest body written isn't the one swept: its memberships
            # aren't evidence of what OpenSM set; wait for its sweep.
            return
        before = held.dumps()
        untainted = held.reset(errors)
        if held.dumps() == before:
            return
        applied.held = held.dumps()
        applied.held_term = self.term
        if untainted:
            LOG.info(
                "A sweep of the whole fabric cleared the possibly held "
                "memberships: pkeys %s are no longer tainted",
                ", ".join(f"0x{pkey:04x}" for pkey in sorted(untainted)),
            )

    @staticmethod
    def _keep_adapter_links(applied, adapters):
        """Where the check runs ibswitches, at a passing check whose scan
        found the whole fabric's adapters: add their links to those kept,
        so that an adapter whose link was down at this scan keeps its last
        link until a scan finds it elsewhere (specs/ha.md, Where a port
        is)"""
        kept = json.loads(applied.adapter_links or "{}")
        kept.update(adapters)
        applied.adapter_links = json.dumps(kept, sort_keys=True)

    def _keep_host_ports(self, adapters, dump):
        """At a passing check: prune and learn the hosts' physical ports, in
        a leader write behind the leader fence, so that a deposed leader's
        late check can't change them; one that can't write leaves them"""
        try:
            with self.fenced_session() as session:
                if adapters is not None:
                    self._prune_host_ports(session, adapters)
                if dump:
                    self._learn_host_ports(session, dump)
                session.commit()
        except StaleLeader as e:
            LOG.error("Not learning the hosts' physical ports: %s", e)

    def _prune_host_ports(self, session, adapters):
        """Drop a learnt physical port once PRUNE_AFTER passing scans in a
        row haven't found it, so that one scan made while its link flapped
        doesn't (specs/ha.md, Where a port is)"""
        for row in list(session.scalars(sa.select(db.HostPort))):
            if row.guid in adapters:
                self._unfound.pop(row.guid, None)
                continue
            self._unfound[row.guid] = self._unfound.get(row.guid, 0) + 1
            if self._unfound[row.guid] < PRUNE_AFTER:
                continue
            del self._unfound[row.guid]
            LOG.info(
                "Physical port 0x%s of host %s wasn't found by %d passing scans "
                "in a row: forgot it",
                row.guid,
                row.host or "(none)",
                PRUNE_AFTER,
            )
            session.delete(row)

    def _learn_host_ports(self, session, dump):
        """At a passing check: record each host's physical ports from the
        vports of its virtual functions, taking each from any other host
        (specs/ha.md, Where a port is). Only a vport the dump lists once,
        ACTIVE, at an index above 0, of a direct port bound to a host with
        no open job, on a physical port that is no recorded port's GUID, as
        a bare metal port's is. A node row's port can be learnt: a
        control-plane host that runs instances is a hypervisor too."""
        ports = {
            row.guid: row
            for row in session.scalars(
                sa.select(db.Port).where(db.Port.vnic_type == partial.VIRTUAL_FUNCTION)
            )
            if row.host
        }
        busy = {
            effects.loads(job.effect).get("port")
            for job in session.scalars(sa.select(db.Job).where(db.Job.status.in_(OPEN)))
        }
        recorded = db.tenant_guids(session)
        entries = scan.parse_virtualization_dump(dump)
        counts = {}
        for entry in entries:
            counts[entry[0]] = counts.get(entry[0], 0) + 1
        # Each physical port's hosts, as this dump shows them
        seen = {}
        for vport, physical, index, state in entries:
            if None in (vport, physical) or not index or state != scan.ACTIVE:
                continue
            if counts[vport] != 1:
                continue
            port = ports.get(scan.guid_text(vport))
            if port is None or port.id in busy:
                continue
            guid = scan.guid_text(physical)
            if guid in recorded:
                continue
            seen.setdefault(guid, set()).add(port.host)
        previous, self._sightings = self._sightings, {}
        for guid, hosts in sorted(seen.items()):
            row = session.get(db.HostPort, guid)
            if len(hosts) != 1:
                host = ""
            else:
                (host,) = hosts
                self._sightings[guid] = host
            if row is not None and row.host == host:
                continue
            if host and (row is None or not row.host):
                if row is not None and previous.get(guid) != host:
                    # Unlearnt by a conflict: learnt again only once two
                    # passing checks in a row see it for one host.
                    continue
                if row is None:
                    row = db.HostPort(guid=guid)
                    session.add(row)
                LOG.info("Learnt physical port 0x%s for host %s", guid, host)
                row.host = host
                row.learnt = _now()
                continue
            # Seen for another host than it's learnt for, or for two hosts
            # at once, as a stale dump after a migration may show it:
            # learnt for no host, which fails closed, until two passing
            # checks in a row agree.
            if row is None:
                row = db.HostPort(guid=guid)
                session.add(row)
            LOG.warning(
                "Physical port 0x%s is seen for %s, but learnt for %s: unlearnt "
                "it until two passing checks in a row see it for one host",
                guid,
                ", ".join(sorted(hosts)),
                row.host or "no host",
            )
            row.host = ""
            row.learnt = _now()

    @staticmethod
    def missing_summary(session):
        """What the missing switches hold, for the alarm and --status: the
        switches, the open jobs, and the tainted pkeys and hosts; None if
        the last check found none missing"""
        applied = session.get(db.Applied, 1)
        if applied is None:
            return None
        missing = json.loads(applied.missing_switches or "[]")
        if not missing:
            return None
        jobs = list(
            session.scalars(
                sa.select(db.Job).where(db.Job.status.in_(OPEN)).order_by(db.Job.id)
            )
        )
        held = partial.Held.loads(applied.held)
        shown = ", ".join(f"{job.operation} {job.object_id}" for job in jobs[:10])
        if len(jobs) > 10:
            shown += f" and {len(jobs) - 10} more"
        pkeys = ", ".join(f"0x{pkey:04x}" for pkey in sorted(held.tainted_pkeys()))
        hosts = ", ".join(sorted(held.tainted_hosts()))
        return (
            "Missing switches: "
            + ", ".join(f"0x{guid}" for guid in missing)
            + f" ({'a partial check' if applied.check_partial else 'not partial'})"
            + f"; they hold {len(jobs)} open jobs"
            + (f" ({shown})" if jobs else "")
            + f"; tainted pkeys: {pkeys or 'none'}"
            + f"; tainted hosts: {hosts or 'none'}"
            + ("; the map resets only with --reset-held" if held.blocked else "")
        )

    def _log_findings(self):
        """What OpenSM logged since the last check, read only when a group
        that judges it is in effect, or None"""
        if not (
            self.allowed_sms.active()
            or self.class_keys.watching()
            or self.sa_rate.watching()
        ):
            return None
        if not self.driver.running():
            return None
        return self.driver.log_findings()

    @staticmethod
    def _contested(fabric):
        """Whether another SM is master, or OpenSM's own isn't"""
        own = [state for guid, state in fabric.sms if guid in fabric.own_guids]
        others = [state for guid, state in fabric.sms if guid not in fabric.own_guids]
        return 3 not in own or 3 in others

    def _judge(self, fabric):
        self._judged_missing = set()
        if fabric is None:
            return True, "No fabric to check"
        with self._lock, self.sessionmaker() as session:
            # pending, which an older version wrote, is ignored: nothing is
            # pending any more (specs/zero-touch.md).
            expected = {
                int(s.guid, 16) for s in session.scalars(sa.select(db.ExpectedSwitch))
            }
            # HA: the other nodes' ports, whose SMs may hold the keys
            managed = {}
            if self.config.ha:
                for row in session.scalars(sa.select(db.Node)):
                    if row.name == self.config.node:
                        continue
                    for text in json.loads(row.port_guids or "[]"):
                        managed[int(text, 16)] = row.name
        others = [
            (guid, state) for guid, state in fabric.sms if guid not in fabric.own_guids
        ]
        for guid, state in others:
            LOG.warning("Another subnet manager, 0x%016x, is in state %d", guid, state)
        # Another managed node's SM fails the check whatever its state: it may
        # have the fabric's keys (specs/ha.md, Job completion).
        theirs = [(guid, state) for guid, state in others if guid in managed]
        if theirs:
            return False, "Another managed node's subnet manager is running: " + (
                ", ".join(
                    f"0x{guid:016x} (node {managed[guid]}, state {state})"
                    for guid, state in theirs
                )
            )
        masters = [guid for guid, state in others if state == 3]
        ours = [state for guid, state in fabric.sms if guid in fabric.own_guids]
        if 3 not in ours:
            # Jobs mustn't complete on partitions that no master applied.
            return False, (
                "OpenSM isn't master"
                if ours
                else "The SA has no record of OpenSM's own subnet manager"
            )
        missing = expected - fabric.switches
        self.missing_checks = self.missing_checks + 1 if missing else 0
        self._judged_missing = missing
        if not expected:
            return False, (
                "No expected switches yet: recording them once the fabric has "
                f"been stable for {self.config.confirm_checks} checks"
            )
        if missing:
            # Partial only if nothing else here fails it (specs/ha.md, While
            # a switch is missing)
            self._only_missing = not masters
            return False, "Missing switches: " + ", ".join(
                f"0x{guid:016x}" for guid in sorted(missing)
            )
        if masters:
            return False, "Another subnet manager is master: " + ", ".join(
                f"0x{guid:016x}" for guid in masters
            )
        return True, "The fabric is complete"

    # The expected switches (specs/zero-touch.md)

    @staticmethod
    def _master(fabric):
        """Whether OpenSM's own SM is master, as the SA says"""
        return 3 in [state for guid, state in fabric.sms if guid in fabric.own_guids]

    def _keep_expected(self, fabric, outcome, sm_contested):
        """Count the checks in a row that have seen each switch, and keep the
        expected switches from them: record the list once the fabric is
        stable, add a switch once it is, translate the list when its source
        changes, and drop a missing switch the prober shows gone

        Nothing changes, and the counts start again, while the check was
        contested or OpenSM isn't master: another SM may have changed what
        the fabric looks like. A check that couldn't query the fabric never
        gets here. In HA mode these are leader writes, behind the leader
        fence.
        """
        if fabric is None:
            return
        if self._contested(fabric) or sm_contested or not self._master(fabric):
            self._seen_checks = {}
            return
        if outcome is not None and not outcome.complete:
            # A verify that ran out of time is a failed query: part of the
            # switches would look like all of them, and one it didn't reach
            # like one that's gone.
            self._seen_checks = {}
            return
        found = set(fabric.switches)
        if outcome is not None:
            source, nodes = PROBER, dict(outcome.nodes)
        else:
            # ibswitches gives node GUIDs.
            source, nodes = IBSWITCHES, {guid: guid for guid in found}
        self._seen_checks = {guid: self._seen_checks.get(guid, 0) + 1 for guid in found}
        stable = {
            guid
            for guid, count in self._seen_checks.items()
            if count >= self.config.confirm_checks
        }
        with self.fenced_session() as session:
            rows = {
                int(row.guid, 16): (
                    None if row.node_guid is None else int(row.node_guid, 16)
                )
                for row in session.scalars(sa.select(db.ExpectedSwitch))
            }
            # Locked, so that a --confirm-fabric beside it waits for this
            # transaction rather than interleaving with it
            state = session.get(db.State, EXPECTED_SOURCE, with_for_update=True)
            recorded_source = state.text if state is not None else None
            expected = dict(rows)
            if expected and recorded_source != source:
                expected = self._translate(expected, recorded_source, source, nodes)
            # Fill in a node GUID the row lacks, as one recorded before they
            # were kept, so that a later change of source can translate it
            for guid in expected:
                if expected[guid] is None and nodes.get(guid) is not None:
                    expected[guid] = nodes[guid]
            if not expected:
                if found and stable == found:
                    expected = {guid: nodes.get(guid) for guid in found}
                    LOG.warning(
                        "Recorded the expected switches, seen by %d checks in a "
                        "row: %s",
                        self.config.confirm_checks,
                        ", ".join(f"0x{guid:016x}" for guid in sorted(found)),
                    )
            else:
                for guid in sorted(stable - set(expected)):
                    expected[guid] = nodes.get(guid)
                    LOG.warning(
                        "Switch 0x%016x, seen by %d checks in a row, is now expected",
                        guid,
                        self.config.confirm_checks,
                    )
                if source == PROBER:
                    links = port_keeper.port_keys.load(session)[1]
                    for guid in sorted(set(expected) - found):
                        if self.port_keeper.switch_gone(guid, links, outcome.verify):
                            del expected[guid]
                            LOG.warning(
                                "Expected switch 0x%016x is missing, and the "
                                "prober shows every recorded link to it down: "
                                "it's no longer expected",
                                guid,
                            )
            if expected != rows:
                session.execute(sa.delete(db.ExpectedSwitch))
                for guid, node in sorted(expected.items()):
                    session.add(
                        db.ExpectedSwitch(
                            guid=f"{guid:016x}",
                            pending=False,
                            node_guid=None if node is None else f"{node:016x}",
                        )
                    )
            if expected and recorded_source != source:
                if state is None:
                    session.add(db.State(name=EXPECTED_SOURCE, value=0, text=source))
                else:
                    state.text = source
            session.commit()

    @staticmethod
    def _translate(expected, recorded_source, source, nodes):
        """The expected switches, recorded from another source, in this
        check's terms, by each one's node GUID: a switch the new source can't
        match stays as it is, expected, and fails the check as missing, so
        that a switch already missing isn't dropped by the change"""
        by_node = {node: guid for guid, node in nodes.items() if node is not None}
        translated = {}
        unmatched = []
        for guid, node in expected.items():
            if node is None and recorded_source != PROBER:
                # Recorded by ibswitches, or before the source was kept:
                # its GUID may be the node GUID.
                node = guid
            new = by_node.get(node) if node is not None else None
            if new is None and guid in nodes:
                new = guid
            if new is None:
                translated.setdefault(guid, expected[guid])
                unmatched.append(guid)
            else:
                translated[new] = nodes.get(new, node)
        LOG.warning(
            "The expected switches were recorded from %s, and the check now "
            "finds them with %s: translated them by their node GUIDs%s",
            recorded_source or "an older version",
            source,
            (
                "; these stay as recorded, expected: "
                + ", ".join(f"0x{guid:016x}" for guid in sorted(unmatched))
            )
            if unmatched
            else "",
        )
        return translated

    def confirm_fabric(self):
        """Record the switches OpenSM sees as the fabric's expected ones,
        and nothing else: the checks fold OpenSM's cache, and arm the
        per-port M_Key turn-on, by themselves (specs/zero-touch.md, What
        stays manual). Returns a port_keeper.Confirmation."""
        keeper = self.port_keeper
        # No switch is pending: whatever answers as one is recorded, since
        # the list is only what a complete fabric has (specs/zero-touch.md).
        confirmation = port_keeper.Confirmation()
        probed = keeper.switches()
        fabric = self._fabric(None if probed is None else set(probed))
        if fabric is None:
            return confirmation
        found = sorted(fabric.switches)
        source = IBSWITCHES if probed is None else PROBER
        with self._lock, self.sessionmaker() as session:
            nodes = {
                guid if probed is None else probed.get(guid, guid) for guid in found
            }
            removed = [
                int(row.guid, 16)
                for row in session.scalars(sa.select(db.ExpectedSwitch))
                if int(row.guid, 16) not in found
                and int(row.node_guid or row.guid, 16) not in nodes
            ]
            if removed:
                # A removed switch may be a hung one, still forwarding with
                # the tables it last had (specs/ha.md, While a switch is
                # missing).
                self._block_held_reset(session)
            session.execute(sa.delete(db.ExpectedSwitch))
            for guid in found:
                node = guid if probed is None else probed.get(guid)
                session.add(
                    db.ExpectedSwitch(
                        guid=f"{guid:016x}",
                        pending=False,
                        node_guid=None if node is None else f"{node:016x}",
                    )
                )
            state = session.get(db.State, EXPECTED_SOURCE)
            if state is None:
                session.add(db.State(name=EXPECTED_SOURCE, value=0, text=source))
            else:
                state.text = source
            session.commit()
        confirmation.switches = found
        confirmation.removed = sorted(removed)
        return confirmation

    def enforcement_errors(self):
        """The switch ports whose partition enforcement OpenSM cleared, as
        "<switch GUID>:<port>", or "unattributed" for one it didn't name"""
        with self._lock, self.sessionmaker() as session:
            applied = session.get(db.Applied, 1)
            return json.loads(applied.enforcement_errors or "[]") if applied else []

    def clear_enforcement_errors(self):
        """Forget the switch ports whose enforcement OpenSM cleared, once an
        operator has dealt with them"""
        with self._lock, self.sessionmaker() as session:
            applied = self._applied(session)
            cleared = json.loads(applied.enforcement_errors or "[]")
            applied.enforcement_errors = "[]"
            session.commit()
        return cleared

    # Jobs

    def evaluate_jobs(self):
        """Complete the jobs whose effects the last sweep has, and fail those
        past their deadline"""
        with self._lock, self.sessionmaker() as session:
            jobs = list(
                session.scalars(sa.select(db.Job).where(db.Job.status.in_(OPEN)))
            )
            self._evaluate(session, jobs)
            session.commit()

    def _evaluate(self, session, jobs):
        """Complete what has its effect, then fail what is past its deadline,
        in that order. Cleared enforcement holds every job until an operator
        clears it; the spec's PortInfo check of it is still to come.

        On a partial check, grants that the missing switches can't matter to
        complete too, and every other job waits (specs/ha.md, A grant
        completes on a partial check)."""
        applied = session.get(db.Applied, 1)
        running = self.driver.running()
        fresh = datetime.timedelta(seconds=2 * self.config.check_interval)
        # Conditions 1, 4 and 5, or 1, the partial check, and the partial
        # reading of 5, which a contested check still breaks
        sound = (
            applied is not None
            and running
            and not self._contested_fabric
            and self._written is not None
            # Condition 1: evidence from this leader's own term, in HA mode
            and (not self.term or applied.term == self.term)
            and applied.check_time is not None
            and _now() - _aware(applied.check_time) <= fresh
            and not json.loads(applied.enforcement_errors or "[]")
        )
        ready = (
            sound
            and applied.check_ok
            # The sweep followed a passing check after any that found
            # switches missing
            and not self._missing_fabric
            and not applied.missing
        )
        partial_ready = sound and not applied.check_ok and applied.check_partial
        attribution = pkey_errors = None
        if ready or partial_ready:
            attribution = json.loads(applied.attribution or "{}")
            pkey_errors = set(json.loads(applied.pkey_errors or "[]"))
            if UNATTRIBUTED in pkey_errors:
                ready = partial_ready = False
        judge = self._grant_judge(session, applied) if partial_ready else None
        waiting = set(session.scalars(sa.select(db.Deferred.job_id)))
        for job in jobs:
            if job.id in waiting:
                # Not applied yet, whatever the file holds for its object
                self._time_out(job)
            elif (
                (ready or (judge is not None and judge(job) is None))
                and self._holds(job, applied, attribution, pkey_errors)
                and self.port_keeper.job_ready(session, job)
            ):
                job.status = db.JobStatus.COMPLETED
                job.finished_at = _now()
                self._settle_native(session, job)
            else:
                self._time_out(job)

    @staticmethod
    def _grant_judge(session, applied):
        """judge(job): why a job waits on the last partial check, or None if
        it may complete there (partial.judge_grant), or None if no grant
        can be judged, as before the possibly held map was recorded"""
        held = partial.Held.loads(applied.held)
        if not held.known:
            return None
        # Complete, and has seen every body swept since it was made so
        complete = held.complete and held.saw(applied.generation, applied.body)
        placed = set(json.loads(applied.check_placed or "[]"))
        pkey_errors = set(json.loads(applied.pkey_errors or "[]"))
        tainted_pkeys = held.tainted_pkeys()
        tainted_hosts = held.tainted_hosts()
        open_jobs = [
            (job, effects.loads(job.effect))
            for job in session.scalars(sa.select(db.Job).where(db.Job.status.in_(OPEN)))
        ]
        revocations = partial.revocations(open_jobs)

        def judge(job):
            effect = effects.loads(job.effect)
            port = (
                session.get(db.Port, effect["port"])
                if effect.get("kind") == "port"
                else None
            )
            return partial.judge_grant(
                effect,
                placed=placed,
                pkey_errors=pkey_errors,
                tainted_pkeys=tainted_pkeys,
                tainted_hosts=tainted_hosts,
                open_revocations=revocations,
                vnic_type=port.vnic_type if port is not None else None,
                complete=complete,
            )

        return judge

    @staticmethod
    def _holds(job, applied, attribution, pkey_errors):
        if (applied.generation or 0) < job.generation:
            return False
        effect = effects.loads(job.effect)
        if pkey_errors & set(effect.get("guids", [])):
            return False
        return effects.holds(effect, attribution)

    def reconcile(self):
        """Apply the requests that no longer wait, sync OpenSM, check the
        fabric, and complete the jobs it has applied"""
        self.retry_deferred()
        self.sync()
        # After the sweep: with per-port M_Keys, the check's Gets to the
        # ports of open jobs are their evidence, which counts only if it was
        # taken after the last recorded sweep.
        self.check_fabric()
        self.evaluate_jobs()
        self.forget_tombstones()

    apply_pending = reconcile


def fabric_status(session):
    """--status's lines on the fabric: the last check, and while switches
    are missing, what they hold (specs/ha.md, While a switch is missing)"""
    applied = session.get(db.Applied, 1)
    if applied is None or applied.check_time is None:
        return ["fabric check: none recorded"]
    if applied.check_ok:
        result = "passed"
    elif applied.check_partial:
        result = "partial"
    else:
        result = "failed"
    lines = [
        f"fabric check: {result} at {_aware(applied.check_time).isoformat()}: "
        f"{applied.check_detail}"
    ]
    if applied.missing and not json.loads(applied.missing_switches or "[]"):
        lines.append("fresh sweep: due, before any job completes in full")
    summary = Manager.missing_summary(session)
    if summary:
        lines.append(summary)
    held = partial.Held.loads(applied.held)
    if held.known and not held.complete:
        lines.append(
            "possibly held memberships: not complete until a sweep of the whole "
            "fabric, so no port's grant completes while a switch is missing"
        )
    for host, guids in sorted(Manager._host_ports(session).items()):
        lines.append(
            f"host {host}: physical ports "
            + ", ".join(f"0x{guid}" for guid in sorted(guids))
        )
    unlearnt = sorted(
        session.scalars(sa.select(db.HostPort.guid).where(db.HostPort.host == ""))
    )
    if unlearnt:
        lines.append(
            "physical ports seen for conflicting hosts, learnt for none until "
            "two passing checks agree: " + ", ".join(f"0x{guid}" for guid in unlearnt)
        )
    return lines
