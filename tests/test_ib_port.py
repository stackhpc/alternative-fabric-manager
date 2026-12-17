"""The port the InfiniBand tools use: never a virtual function's"""

import os
import shutil
import subprocess

import pytest

from alternative_fabric_manager import ib_port

PF = "fe80:0000:0000:0000:0409:73ff:ffc7:5168"
PF_2 = "fe80:0000:0000:0000:0409:73ff:ffc7:5169"
VF = "fe80:0000:0000:0000:02ff:ee00:0000:0002"
STATES = {1: "1: DOWN", 2: "2: INIT", 3: "3: ARMED", 4: "4: ACTIVE"}


def device(root, name, ports, vf=False, sf=False):
    """A device in a fake /sys/class/infiniband: ports as {n: (link layer,
    state, GID 0)}, its device a link to a PCI function or an SF"""
    target = root.parent / "devices" / (f"mlx5_core.sf.{name}" if sf else name)
    target.mkdir(parents=True)
    if vf:
        (target / "physfn").mkdir()
    (root / name).mkdir(parents=True)
    os.symlink(target, root / name / "device")
    for port, (layer, state, gid) in ports.items():
        directory = root / name / "ports" / str(port)
        (directory / "gids").mkdir(parents=True)
        (directory / "link_layer").write_text(layer + "\n")
        (directory / "state").write_text(STATES[state] + "\n")
        (directory / "gids" / "0").write_text(gid + "\n")


def port(root, guid=None):
    """The port the script picks, with none of the host's tools in PATH"""
    result = subprocess.run(
        [shutil.which("sh"), "-c", ib_port.SCRIPT],
        env={
            "PATH": "/nonexistent",
            "AFM_SYSFS": str(root),
            **ib_port.environment(guid),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.stderr == ""
    picked = ib_port.parse(result.stdout)
    assert result.returncode == (0 if picked else 1)
    if picked is None:
        return None
    (_, name, _, number), picked_guid = picked
    # What is remembered finds the same port again.
    gid = (root / name / "ports" / number / "gids" / "0").read_text().strip()
    assert gid.endswith(ib_port.environment(picked_guid)["AFM_PORT_GUID"])
    return name, int(number)


@pytest.fixture
def root(tmp_path):
    return tmp_path / "infiniband"


def test_an_active_virtual_function_is_never_used(root):
    # Named so that they sort first
    device(root, "mlx5_0", {1: ("InfiniBand", 4, VF)}, vf=True)
    device(root, "mlx5_1", {1: ("InfiniBand", 4, VF)}, sf=True)
    device(root, "mlx5_2", {1: ("Ethernet", 4, PF_2)})
    assert port(root) is None
    device(root, "mlx5_3", {1: ("InfiniBand", 1, PF)})
    assert port(root) is None
    device(root, "mlx5_4", {1: ("InfiniBand", 4, PF_2)})
    assert port(root) == ("mlx5_4", 1)


def test_the_first_port_that_isnt_down_is_used_as_opensm_does(root):
    device(root, "mlx5_0", {1: ("InfiniBand", 1, PF), 2: ("InfiniBand", 2, PF_2)})
    # One on another fabric, which has a subnet manager already
    device(root, "mlx5_1", {1: ("InfiniBand", 4, PF)})
    assert port(root) == ("mlx5_0", 2)


def test_the_port_opensm_is_bound_to_is_the_only_one(root):
    device(root, "mlx5_0", {1: ("InfiniBand", 4, PF)})
    device(root, "mlx5_1", {1: ("InfiniBand", 2, PF_2)})
    assert port(root, "0x40973ffffc75169") == ("mlx5_1", 1)
    assert port(root, "0x40973ffffc75169,0x40973ffffc75168") == ("mlx5_1", 1)
    (root / "mlx5_1" / "ports" / "1" / "state").write_text("1: DOWN\n")
    assert port(root, "0x40973ffffc75169") is None
    assert port(root, "0x1") is None


def test_without_infiniband_there_is_no_port(root):
    assert port(root) is None


@pytest.mark.parametrize("guid", [None, "", "0", "x", "0x1" + "0" * 16])
def test_what_isnt_a_guid_is_no_port(guid):
    assert ib_port.environment(guid) == {}


@pytest.mark.parametrize(
    "output",
    ["", "sh: error\n", f"-C a;b -P 1 {PF}", "-C a -P 1", f"-C a -P 1 -x {PF}"],
)
def test_only_the_scripts_own_output_becomes_arguments(output):
    assert ib_port.parse(output) is None
