"""OpenSM as processes under the real watchdog, for the failover tests

It is both the manager's driver (start, running, reload, fabric, stop) and
the coordinator's runner (prepare, write_lease, stop, verify_stopped, ask).
The "OpenSM" is fake_opensm.py, which registers itself in a shared fabric
directory, where the tests count the masters.
"""

import json
import os
import signal
import subprocess
import sys
import time

from alternative_fabric_manager.drivers import Fabric, ReloadError, SweepReport
from alternative_fabric_manager.ha import watchdog as wd

FAKE = os.path.join(os.path.dirname(__file__), "fake_opensm.py")
SWITCH = 0x1


def guid_of(node):
    return 0x1000 + int(node.rsplit("-", 1)[-1])


def process_state(pid):
    """A process's state letter, or None if it is gone"""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return None


def processes(kind, fabric=None, node=None):
    """Live processes of a kind, "fake" (fake_opensm.py itself) or
    "watchdog", optionally only those of one fabric directory or node, from
    /proc, as {pid: state letter}. Paused ones are included."""
    found = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read().split(b"\0")
        except OSError:
            continue
        if kind == "fake":
            # The fake itself, python fake_opensm.py ..., not the watchdog,
            # whose arguments name it too
            matches = len(cmdline) > 1 and cmdline[1].endswith(b"fake_opensm.py")
        else:
            matches = b"alternative_fabric_manager.ha.watchdog" in cmdline
        if not matches:
            continue
        if fabric is not None and fabric.encode() not in cmdline:
            continue
        if node is not None and node.encode() not in cmdline:
            continue
        state = process_state(int(pid))
        if state not in (None, "Z", "X"):
            found[int(pid)] = state
    return found


def masters(fabric):
    """The fake SMs that can act as master now: alive, not stopped, and not
    disabled. A paused (stopped) one can't act until it resumes."""
    found = []
    for name in os.listdir(fabric):
        if not name.startswith("sm-") or not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(fabric, name)) as f:
                entry = json.load(f)
        except (OSError, ValueError):
            continue
        state = process_state(entry["pid"])
        if state is None or state in ("Z", "X"):
            continue
        if entry.get("master") and state not in ("T", "t"):
            found.append(entry)
    return found


class ProcessRunner:
    def __init__(self, config, fabric):
        self.config = config
        self.fabric_dir = fabric
        self.state_dir = config.ha_state_dir
        os.makedirs(self.state_dir, exist_ok=True)
        self.node = config.node
        self.guid = guid_of(self.node)
        self.watchdog = None
        self._start = None

    # The coordinator's runner

    def prepare(self, instance, term, deadline):
        for name in (wd.STOP,):
            try:
                os.unlink(os.path.join(self.state_dir, name))
            except OSError:
                pass
        try:
            os.unlink(os.path.join(self.fabric_dir, f"ask-{self.node}"))
        except OSError:
            pass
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

    def _own_sms(self):
        return list(processes("fake", self.fabric_dir, self.node))

    def _fault(self, name):
        return os.path.exists(os.path.join(self.fabric_dir, f"{name}-{self.node}"))

    def switches(self):
        """The switches this node's port reaches: a test's switches-<node>
        file, for a split fabric, or else its fabric-wide switches file, or
        else the one switch. Comma-separated hex GUIDs."""
        for name in (f"switches-{self.node}", "switches"):
            path = os.path.join(self.fabric_dir, name)
            if os.path.exists(path):
                with open(path) as f:
                    return {int(g, 16) for g in f.read().split(",") if g.strip()}
        return {SWITCH}

    def reach(self):
        """The switches it reaches, unless a test cut this node's link"""
        if self._fault("linkdown"):
            return None
        return len(self.switches())

    def _unstoppable(self):
        """A test's fault: this node's OpenSM can't be stopped, nor its stop
        verified, as when self-stop fails (see Why the unconfirmed wait is
        enough). Only the watchdog's own kill still works."""
        return os.path.exists(os.path.join(self.fabric_dir, f"unstoppable-{self.node}"))

    def verify_stopped(self):
        return not self._unstoppable() and not self._own_sms()

    def ask(self, node):
        with open(os.path.join(self.fabric_dir, f"ask-{node}"), "w") as f:
            f.write("disable")

    # The manager's driver

    def choose_port(self):
        return None

    def start(self):
        instance, term, deadline = self._start
        hashes = {
            path: wd.sha256(path)
            for path in (self.config.partitions_file, self.config.opensm_conf_file)
            if os.path.exists(path)
        }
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
        self.watchdog = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "alternative_fabric_manager.ha.watchdog",
                "--state-dir",
                self.state_dir,
                "--die-with",
                str(os.getpid()),
                "--",
                sys.executable,
                FAKE,
                "--fabric",
                self.fabric_dir,
                "--node",
                self.node,
                "--guid",
                str(self.guid),
                "--start-delay",
                os.environ.get("AFM_FAKE_START_DELAY", "1.5"),
                "--partitions",
                self.config.partitions_file,
                *(
                    ["--ignore-ask"]
                    if os.environ.get("AFM_FAKE_HONOURS_ASK") != "1"
                    else []
                ),
            ],
            start_new_session=True,
        )
        end = time.monotonic() + self.config.start_timeout
        while time.monotonic() < end:
            if self._own_sms() and self._sweeps() is not None:
                return SweepReport()
            if self.watchdog.poll() is not None:
                raise ReloadError("The watchdog refused to start OpenSM")
            time.sleep(0.1)
        raise ReloadError("OpenSM didn't start")

    def _sweeps(self):
        pids = self._own_sms()
        if not pids:
            return None
        try:
            with open(os.path.join(self.fabric_dir, f"sweeps-{pids[0]}")) as f:
                return int(f.read() or 0)
        except (OSError, ValueError):
            return None

    def running(self):
        return (
            self.watchdog is not None
            and self.watchdog.poll() is None
            and bool(self._own_sms())
        )

    def reload(self):
        pids = self._own_sms()
        if not pids or self.watchdog is None:
            raise ReloadError("OpenSM isn't running")
        # A test's fault: the call to OpenSM hangs, as a wedged container's
        # docker exec might, until the test removes the file.
        while self._fault("hang"):
            time.sleep(0.1)
        before = self._sweeps() or 0
        # To the watchdog, as Docker signals a container's first process,
        # which passes it on to OpenSM
        os.kill(self.watchdog.pid, signal.SIGHUP)
        end = time.monotonic() + self.config.sweep_timeout
        while time.monotonic() < end:
            if (self._sweeps() or 0) > before:
                return SweepReport()
            time.sleep(0.05)
        raise ReloadError("No sweep")

    def fabric(self, m_key=None, sa_key=None):
        # A paused OpenSM's SA doesn't answer.
        if any(
            state in ("T", "t")
            for state in processes("fake", self.fabric_dir, self.node).values()
        ):
            raise ReloadError("The SA doesn't answer")
        return Fabric(
            self.switches(),
            [(int(entry["guid"]), 3) for entry in masters(self.fabric_dir)],
            {self.guid},
        )

    # While a switch is missing (specs/ha.md): the check's scan, the
    # virtualization dump, and the sweep starts between scans

    def scan(self, m_key=None):
        """Where this node's scan places each adapter port: a test's ports
        file, {port GUID: [switch GUID, port]} in hex, of which those on a
        switch this node reaches. A paused leaf's ports aren't placed."""
        path = os.path.join(self.fabric_dir, "ports")
        if not os.path.exists(path):
            return {}
        with open(path) as f:
            ports = json.load(f)
        switches = self.switches()
        return {
            int(guid, 16): ["port", f"{int(switch, 16):016x}", port]
            for guid, (switch, port) in ports.items()
            if int(switch, 16) in switches
        }

    def virtualization_dump(self):
        return ""

    def sweep_starts(self):
        """The fake counts a sweep at each SIGHUP, as OpenSM logs one"""
        pids = self._own_sms()
        sweeps = self._sweeps()
        if not pids or sweeps is None:
            raise ReloadError("OpenSM isn't running")
        return (pids[0], sweeps)

    def stop(self):
        if self._unstoppable():
            return
        with open(os.path.join(self.state_dir, wd.STOP), "w") as f:
            f.write("stop")
        if self.watchdog is not None:
            try:
                self.watchdog.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(self.watchdog.pid, signal.SIGKILL)
                self.watchdog.wait()
        # One left by an earlier instance of this node
        for pid in self._own_sms():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        end = time.monotonic() + 5
        while self._own_sms() and time.monotonic() < end:
            time.sleep(0.05)
