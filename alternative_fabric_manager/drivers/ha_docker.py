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

"""OpenSM in a container under the watchdog, for HA mode (see specs/ha.md)

The managed driver's container, with the watchdog as its entrypoint: the
manager copies watchdog.py, which needs only Python's standard library, to
the tmpfs the two containers share, and OpenSM's image runs it with its own
python3. It is both the manager's driver and the coordinator's runner.

The deployment must:
- mount the same tmpfs directory, [ha] ha_state_dir, into the manager's
  container at the same path, such as the host's /run/alternative-fabric-manager;
- mount the host's /proc read-only at [ha] host_proc, /host/proc, so that the
  manager can verify that no OpenSM runs on the host, in any container;
- create the manager's container with a stop timeout above
  [ha] shutdown_timeout, 30 s, and with an init process (docker run
  --init), which reaps the OpenSM processes that the shared PID namespace
  reparents to it.
"""

import contextlib
import hashlib
import logging
import os
import re
import shutil
import time

import docker.errors

from alternative_fabric_manager import ib_port, opensm_conf
from alternative_fabric_manager.drivers import docker as docker_driver
from alternative_fabric_manager.ha import watchdog as wd

LOG = logging.getLogger(__name__)
WATCHDOG = "watchdog.py"
# How long reach() keeps an answer: it runs a container
REACH_CACHE = 10.0
_PORT_UP = re.compile(r"State:\s*(Initializing|Armed|Active)\b")
_LINK_UP = re.compile(r"Physical state:\s*LinkUp\b")
_INFINIBAND = re.compile(r"Link layer:\s*InfiniBand\b")
# Each port's block of ibstat's output, which has "Port GUID:" lines too
_PORT_BLOCK = re.compile(r"^\s*(?:CA '|Port \d+:)", re.M)
# How long the probe may take
REACH_TIMEOUT = 20
_SWITCH = re.compile(r"^Switch\s*:\s*(0x[0-9a-fA-F]+)", re.M)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class HAManagedDocker(docker_driver.ManagedDocker):
    def __init__(self, config, client=None, m_key=None):
        super().__init__(config, client)
        self.state_dir = config.ha_state_dir
        # Called for the fabric's M_Key, for reach()'s SMPs
        self.m_key = m_key or (lambda: None)
        self._start = None
        self._reach = (None, -REACH_CACHE)
        # Whether the last probe found no image, to log only the change
        self._image_missing = False
        # The hashes of the cache files the start under way wrote, as OpenSM
        # sees them, for the start request
        self._cache_hashes = {}
        # Called for the switches this node's port reaches by the prober,
        # with per-port M_Key rows, or None to ask ibswitches
        self.reach_switches = None
        # Called for the expected switches' GUIDs, node GUIDs included, so
        # that ibswitches' count is of the expected switches found; None,
        # or an empty set, counts every switch
        self.expected_switches = None
        # The coordinator's start_gate, which gives the start request's
        # deadline when it's written, or refuses the start; without one, as
        # in tests, prepare's deadline
        self.start_gate = None

    def _run_kwargs(self):
        kwargs = super()._run_kwargs()
        conf = kwargs["command"][-1]
        kwargs["entrypoint"] = [
            "python3",
            os.path.join(self.state_dir, WATCHDOG),
            "--state-dir",
            self.state_dir,
            "--",
        ]
        # The image's own start script, which loads the kernel modules and
        # runs OpenSM logging to stdout, where the driver reads its markers
        kwargs["command"] = [self.config.opensm_start, "-F", conf]
        kwargs["volumes"] = [*kwargs["volumes"], f"{self.state_dir}:{self.state_dir}"]
        return kwargs

    # The coordinator's runner

    def prepare(self, instance, term, deadline):
        os.makedirs(self.state_dir, exist_ok=True)
        shutil.copyfile(wd.__file__, os.path.join(self.state_dir, WATCHDOG))
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(self.state_dir, wd.STOP))
        self._start = (instance, term, deadline)

    def write_lease(self, instance, term, deadline):
        wd.write_atomically(
            self.state_dir,
            wd.LEASE,
            {
                "boot_id": wd.boot_id(),
                "instance": instance,
                "term": term,
                "deadline": deadline,
                "held": deadline is None,
            },
        )

    def _container_paths(self):
        """OpenSM's files as the manager sees them, and as OpenSM does"""
        inside = opensm_conf.CONTAINER_CONFIG_DIR
        return {
            os.path.join(inside, "partitions.conf"): self.config.partitions_file,
            os.path.join(inside, "opensm.conf"): self.config.opensm_conf_file,
        }

    pulls_on_start = False

    def write_cache(self, container, files):
        super().write_cache(container, files)
        # What was written, for the start request's hashes: the cache is
        # rendered after it would once have been written
        self._cache_hashes.update(
            {
                f"{docker_driver.OPENSM_CACHE_DIR}/{name}": hashlib.sha256(
                    text.encode("ascii")
                ).hexdigest()
                for name, text in files.items()
            }
        )

    def start(self, prepare=None):
        # A reach probed before the image went, or a frozen node's restart,
        # mustn't pull it: the start would wait on the registry, holding the
        # lease (see specs/ha.md, Timeouts). Creating the container doesn't
        # pull, but this check also stops the node being eligible on a
        # cached reach. Failing instead, a takeover steps down for another
        # candidate, and a frozen node retries once keep_image() has pulled
        # it.
        try:
            present = self.has_image()
        except docker.errors.DockerException as e:
            raise docker_driver.ReloadError(f"Docker: {e}") from e
        if not present:
            # Not eligible from the coordinator's next reach refresh, rather
            # than after this cache too, so that it doesn't keep winning the
            # lease only to fail again
            self._reach = (None, time.monotonic())
            raise docker_driver.ReloadError(
                f"OpenSM's image {self.config.image} isn't on this node"
            )
        self._cache_hashes = {}

        def prepared(container):
            # The start request once every file OpenSM reads is written:
            # prepare, with per-port M_Keys, rewrites opensm.conf and renders
            # the cache (specs/secured-profile.md, HA mode).
            if prepare is not None:
                prepare(container)
            self._write_start_request()

        return super().start(prepare=prepared)

    def _write_start_request(self):
        instance, term, deadline = self._start
        hashes = {
            inside: _sha256(outside)
            for inside, outside in self._container_paths().items()
        }
        hashes.update(self._cache_hashes)
        gate = (
            self.start_gate()
            if self.start_gate is not None
            else contextlib.nullcontext(deadline)
        )
        with gate as deadline:
            # A start after a stop of the same takeover, as when a turn-on
            # fails and OpenSM is started again, removes that stop request;
            # the gate refuses once a step-down has revoked the start.
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.state_dir, wd.STOP))
            wd.write_atomically(
                self.state_dir,
                wd.START,
                {
                    "boot_id": wd.boot_id(),
                    "instance": instance,
                    "term": term,
                    "deadline": deadline,
                    "hashes": hashes,
                },
            )

    def stop(self):
        """Ask the watchdog to stop OpenSM; kill its container, paused or not,
        if it doesn't within a few seconds"""
        os.makedirs(self.state_dir, exist_ok=True)
        with open(os.path.join(self.state_dir, wd.STOP), "w") as f:
            f.write("stop")
        end = time.monotonic() + 5
        while time.monotonic() < end and self._opensm_pids():
            time.sleep(0.2)
        try:
            container = self.client.containers.get(self.container_name)
            if container.status in ("running", "paused"):
                container.kill()
            container.remove(force=True)
        except docker.errors.NotFound:
            pass
        except docker.errors.DockerException as e:
            LOG.warning("Can't remove the OpenSM container: %s", e)
        # Rejoining: no stale lease or start request survives a stop.
        for name in (wd.LEASE, wd.START):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.state_dir, name))

    def _opensm_pids(self):
        """OpenSM processes anywhere on the host, through its /proc"""
        proc = self.config.host_proc
        pids = []
        try:
            entries = os.listdir(proc)
        except OSError:
            LOG.error("Can't read the host's processes at %s", proc)
            return None
        for pid in entries:
            if not pid.isdigit():
                continue
            try:
                with open(os.path.join(proc, pid, "comm")) as f:
                    if f.read().strip() != "opensm":
                        continue
                with open(os.path.join(proc, pid, "stat")) as f:
                    state = f.read().rsplit(")", 1)[1].split()[0]
            except (OSError, IndexError):
                continue
            # A zombie has exited, and can't act, whoever has yet to reap it.
            if state not in ("Z", "X"):
                pids.append(int(pid))
        return pids

    def verify_stopped(self):
        # Unreadable counts as not verified.
        return self._opensm_pids() == []

    def ask(self, node):
        # SMInfo DISABLE by directed route is still to come (see specs/ha.md,
        # Fencing); self-stop and the watchdog don't depend on it.
        LOG.info("Asking %s's SM to stop isn't implemented yet", node)

    def node_ports(self):
        """This host's physical InfiniBand ports, for its node row, probed
        in the coordinator's helper container"""
        return self.physical_ports(name=self.reach_name)

    def reach(self):
        """Switches this node's port reaches, or None if its port is down"""
        value, when = self._reach
        if time.monotonic() - when < REACH_CACHE:
            return value
        value = self._probe_reach()
        self._reach = (value, time.monotonic())
        return value

    def _probe_reach(self):
        # The probe runs in OpenSM's image, and containers.run() would pull
        # it, on the coordinator's lease thread when it is the first probe.
        # A node without the image can't start OpenSM either, so it reports
        # nothing reached until keep_image() has pulled it.
        try:
            present = self.has_image()
        except docker.errors.DockerException as e:
            LOG.warning("Can't probe this node's reach: %s", e)
            return None
        if present != (not self._image_missing):
            self._image_missing = not present
            if present:
                LOG.info("OpenSM's image is here, so this node can be eligible")
            else:
                LOG.warning("No OpenSM image here, so this node isn't eligible")
        if not present:
            return None
        switches = None
        if self.reach_switches is not None:
            # With per-port M_Key rows, ibswitches -y with one key can't
            # pass a re-keyed port: the prober finds the switches, in a
            # helper container of the coordinator's own.
            try:
                switches = self.reach_switches()
            except Exception as e:  # noqa: BLE001 - nothing reached
                LOG.warning("Can't probe this node's reach with the prober: %s", e)
                return None
        key = None if switches is not None else self.m_key()
        # The key goes in the environment, never the command: a command that
        # exits non-zero raises ContainerError, whose message is the whole
        # command, and that was logged below, M_Key and all.
        command = [
            "sh",
            "-c",
            # The port OpenSM would use, and no other: another one's reach
            # says nothing about what OpenSM would reach. With none up, it
            # prints nothing, so the node reaches nothing.
            ib_port.FUNCTION
            + "args=$(afm_port) || exit 0; set -- $args; "
            + f'timeout {REACH_TIMEOUT} ibstat "$2" "$4"; echo ===; '
            + (
                ""
                if switches is not None
                else f'timeout {REACH_TIMEOUT} ibswitches "$@"'
                + (' -y "$AFM_M_KEY"' if key else "")
            ),
        ]
        try:
            output = self.client.containers.run(
                image=self.config.image,
                entrypoint=command[:2],
                command=command[2:],
                environment={
                    **({"AFM_M_KEY": key} if key else {}),
                    **ib_port.environment(self.reach_guid()),
                },
                network_mode="host",
                privileged=True,
                # run()'s remove doesn't remove the image's anonymous
                # volumes, so they're tmpfs mounts instead.
                tmpfs=self.scratch_mounts(),
                remove=True,
            )
        except docker.errors.ContainerError as e:
            # Its message holds the command and its output: only the status
            # is logged.
            LOG.warning("Can't probe this node's reach: exit status %s", e.exit_status)
            return None
        except docker.errors.DockerException as e:
            LOG.warning("Can't probe this node's reach: %s", e)
            return None
        status, _, listed = output.decode(errors="replace").partition("===")
        # An InfiniBand port with its link up, in Init or above
        if not any(
            _PORT_UP.search(port) and _LINK_UP.search(port) and _INFINIBAND.search(port)
            for port in _PORT_BLOCK.split(status)[1:]
        ):
            return None
        if switches is not None:
            return len(switches)
        found = {int(guid, 16) for guid in _SWITCH.findall(listed)}
        # A new switch, or an adapter answering as one, never makes this
        # node reach more (specs/zero-touch.md); until any switch is
        # expected, as on a new deployment, every switch counts, or no
        # candidate would be eligible.
        expected = self.expected_switches() if self.expected_switches else None
        if expected:
            found &= expected
        return len(found)
