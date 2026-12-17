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

"""UFM's native pkey API, /resources/pkeys (specs/native-pkeys.md)"""

import re
from typing import Annotated

import fastapi

from alternative_fabric_manager import api_types, partitions

_PKEY = re.compile(r"0x[0-9a-fA-F]{1,4}")
_GUID = re.compile(r"(0x)?[0-9a-fA-F]{16}")
_NO_GUID = {"0" * 16, "f" * 16}
MEMBERSHIPS = ("full", "limited")
# UFM's limit
MAX_NAME = 40


def parse_pkey(text):
    if not isinstance(text, str) or not _PKEY.fullmatch(text):
        raise partitions.InvalidRequest(f"{text!r} isn't a pkey, such as 0x7ff0")
    pkey = int(text, 16)
    if not 1 <= pkey < partitions.DEFAULT_PKEY:
        raise partitions.InvalidRequest(f"pkey {text} isn't between 0x1 and 0x7ffe")
    return pkey


def parse_guid(text):
    """Return a GUID as the database has it, 16 lower-case hex digits"""
    if isinstance(text, str) and _GUID.fullmatch(text):
        guid = text.lower().removeprefix("0x")
        if guid not in _NO_GUID:
            return guid
    raise partitions.InvalidRequest(f"{text!r} isn't a port's GUID")


def _parse_bool(data, name, default):
    value = data.get(name, default)
    if not isinstance(value, bool):
        raise partitions.InvalidRequest(f"{name} must be true or false")
    return value


def _parse_name(data, default):
    if "partition_name" not in data:
        return default
    name = data["partition_name"]
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_NAME:
        raise partitions.InvalidRequest(
            f"partition_name must have 1 to {MAX_NAME} characters"
        )
    return name


def parse_memberships(data):
    """Return {GUID: membership} from guids with membership or memberships"""
    guids = data.get("guids")
    if not isinstance(guids, list) or not guids:
        raise partitions.InvalidRequest("guids must be a list of GUIDs")
    values = data.get("memberships")
    if values is None:
        values = [data.get("membership", "full")] * len(guids)
    elif "membership" in data:
        raise partitions.InvalidRequest("Give membership or memberships, not both")
    if not isinstance(values, list) or len(values) != len(guids):
        raise partitions.InvalidRequest("memberships must have one for each GUID")
    for value in values:
        if value not in MEMBERSHIPS:
            raise partitions.InvalidRequest(f"{value!r} isn't full or limited")
    found = {}
    for text, value in zip(guids, values, strict=True):
        if found.setdefault(parse_guid(text), value) != value:
            raise partitions.InvalidRequest(f"{text} is given two memberships")
    return found


def add_routes(router, config, manager, check_frozen):
    """Add the API's routes. With it off they answer 503: a 404, as for a
    route that doesn't exist, would tell networking-mlnx that a GUID has
    been removed."""

    def check_on():
        if not config.native_pkeys:
            raise fastapi.HTTPException(
                status_code=503, detail="[api] native_pkeys is off"
            )

    def check_serving(_on: Annotated[None, fastapi.Depends(check_on)]):
        check_frozen()

    depends = [fastapi.Depends(check_serving)]

    @router.get("/resources/pkeys", dependencies=[fastapi.Depends(check_on)])
    def list_pkeys():
        return [f"0x{pkey:x}" for pkey in manager.list_pkeys()]

    @router.post("/resources/pkeys/add", dependencies=depends)
    def create_pkey(data: api_types.JsonBody):
        pkey = parse_pkey(data.get("pkey"))
        manager.add_native_pkey(
            pkey,
            # UFM's default
            _parse_name(data, f"api_pkey_0x{pkey:x}"),
            _parse_bool(data, "ip_over_ib", True),
        )
        return {}

    @router.post("/resources/pkeys", dependencies=depends, include_in_schema=False)
    @router.post("/resources/pkeys/", dependencies=depends)
    def add_guids(data: api_types.JsonBody):
        pkey = parse_pkey(data.get("pkey"))
        manager.add_native_guids(
            pkey,
            _parse_name(data, None),
            parse_memberships(data),
            index0=_parse_bool(data, "index0", False),
        )
        return {}

    @router.delete("/resources/pkeys/{pkey}/guids/{guids}", dependencies=depends)
    def remove_guids(pkey: str, guids: str):
        manager.delete_native_guids(
            parse_pkey(pkey), [parse_guid(guid) for guid in guids.split(",")]
        )
        return {}

    @router.delete("/resources/pkeys/{pkey}", dependencies=depends)
    def delete_pkey(pkey: str):
        manager.delete_native_pkey(parse_pkey(pkey))
        return {}

    @router.get("/resources/pkeys/{pkey}", dependencies=[fastapi.Depends(check_on)])
    def get_pkey(pkey: str, guids_data: bool = False):
        name, ip_over_ib, members = manager.get_native_pkey(parse_pkey(pkey))
        body = {"partition": name, "ip_over_ib": ip_over_ib}
        if guids_data:
            body["guids"] = [
                {"guid": guid, "membership": membership, "index0": index0}
                for guid, membership, index0 in members
            ]
        return body
