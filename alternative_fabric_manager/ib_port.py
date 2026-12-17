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

"""The port the InfiniBand tools use

Without -C and -P, infiniband-diags picks one of the host's active ports
itself, and may pick a virtual function's. The kernel refuses the
directed-route SMPs of ibswitches, ibnetdiscover and smpquery -D there
("send failed; Invalid argument"), so one virtual function active on the
host, rather than passed through to a guest, would fail every fabric check,
and make the node ineligible to start OpenSM. So the tools are always told
which port to use, the one OpenSM uses:

- [opensm_conf] guid's, if it is set, and no other, even if it is down;
- otherwise the first that isn't down, by device name and then port number,
  as OpenSM chooses, but never a virtual function's, which OpenSM doesn't
  leave out. The manager chooses it before it starts OpenSM, and renders it
  as guid in opensm.conf, so that OpenSM uses the same port.
"""

import re

# Defines the shell function afm_port, which prints "-C <device> -P <port>"
# for the port to use, or prints nothing and returns 1 if there is none.
# With an argument, it prints the port's GID after that.
# AFM_PORT_GUID is guid as the second half of a GID, if it is set. Virtual
# functions and mlx5 sub-functions are told apart as in
# allowed_sm.PORTS_SCRIPT. It needs only the shell's built-in commands.
# AFM_SYSFS is for tests only.
FUNCTION = r"""afm_port() (
    LC_ALL=C
    cd "${AFM_SYSFS:-/sys/class/infiniband}" 2>/dev/null || exit 1
    for dev in *; do
        case $dev in *[!A-Za-z0-9_.-]*) continue ;; esac
        [ -d "$dev/ports" ] || continue
        [ -e "$dev/device/physfn" ] && continue
        path=$(cd -P "$dev/device" 2>/dev/null && pwd -P) || continue
        case ${path##*/} in mlx5_core.sf.*) continue ;; esac
        for port in "$dev"/ports/*; do
            [ -d "$port" ] || continue
            read -r layer 2>/dev/null <"$port/link_layer" || continue
            [ "$layer" = InfiniBand ] || continue
            # Initializing is enough: only a subnet manager makes it Active.
            read -r state 2>/dev/null <"$port/state" || continue
            case $state in [234]:*) ;; *) continue ;; esac
            gid=
            read -r gid 2>/dev/null <"$port/gids/0"
            if [ -n "${AFM_PORT_GUID-}" ]; then
                case $gid in *:"$AFM_PORT_GUID") ;; *) continue ;; esac
            fi
            printf '%s\n' "-C $dev -P ${port##*/}${1:+ $gid}"
            exit 0
        done
    done
    exit 1
)
"""

SCRIPT = FUNCTION + "afm_port gid\n"

# For a script in which a tool that fails is an answer: with no port to use,
# the tools fail, rather than choose one
NO_PORT = "-C none -P 1"

_PORT = re.compile(
    r"-C ([A-Za-z0-9_.-]{1,64}) -P ([0-9]{1,3}) "
    r"(?:[0-9a-fA-F]{4}:){4}((?:[0-9a-fA-F]{4}:){3}[0-9a-fA-F]{4})"
)


def environment(guid):
    """The scripts' environment for [opensm_conf] guid, or None: of a list,
    the first; nothing if it isn't a GUID, or
    is 0, OpenSM's default"""
    try:
        value = int(str(guid).split(",")[0].strip(), 0)
    except ValueError:
        return {}
    if not 0 < value < 2**64:
        return {}
    text = f"{value:016x}"
    return {"AFM_PORT_GUID": ":".join(text[i : i + 4] for i in range(0, 16, 4))}


def parse(output):
    """SCRIPT's output as (the tools' arguments, the port's GUID), or None
    if it isn't that"""
    match = _PORT.fullmatch(output.strip())
    if not match:
        return None
    device, port, guid = match.groups()
    return ["-C", device, "-P", port], "0x" + guid.replace(":", "")
