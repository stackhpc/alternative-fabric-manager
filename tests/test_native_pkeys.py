"""UFM's native pkey API (specs/native-pkeys.md)"""

import datetime
import pathlib
import random

import pytest
import sqlalchemy as sa
from fastapi import testclient

from alternative_fabric_manager import api, db, effects, partitions
from alternative_fabric_manager import config as config_mod
from alternative_fabric_manager.drivers import (
    Fabric,
    PartitionsRejected,
    ReloadError,
    SweepReport,
)
from tests import conftest
from tests.conftest import AUTH, GUID, NETWORK_ID, PORT_ID, URL

PKEYS = "/ufmRestV3/resources/pkeys"
PARENT, SUB = 0x7FF1, 0x7FF0
G1, G2, G3 = (f"02ffee000000000{n}" for n in (1, 2, 3))
SWITCH = 0xEC0D9A0300B12560
OWN = 0x040973FFFFC75168


@pytest.fixture
def client(config, manager):
    config.native_pkeys = True
    return testclient.TestClient(api.create_app(config, manager), headers=AUTH)


def _add(client, pkey, *guids, expect=200, create=True, **kwargs):
    if create and client.get(f"{PKEYS}/{hex(pkey)}").status_code == 404:
        _create(client, pkey)
    body = {"pkey": hex(pkey), "partition_name": "net", "guids": list(guids)}
    response = client.post(f"{PKEYS}/", json={**body, **kwargs})
    assert response.status_code == expect, response.text


def _create(client, pkey, name="net", expect=200, **kwargs):
    body = {"pkey": hex(pkey), "partition_name": name, "index0": False, **kwargs}
    response = client.post(f"{PKEYS}/add", json=body)
    assert response.status_code == expect, response.text


def _delete(client, pkey, *guids, expect=200):
    path = f"{PKEYS}/{hex(pkey)}" + (f"/guids/{','.join(guids)}" if guids else "")
    response = client.delete(path)
    assert response.status_code == expect, response.text


def _get(client, pkey):
    """A pkey's {GUID: membership}, or None if there's none"""
    response = client.get(f"{PKEYS}/{hex(pkey)}", params={"guids_data": "true"})
    if response.status_code == 404:
        return None
    assert response.status_code == 200, response.text
    return {m["guid"]: m["membership"] for m in response.json()["guids"]}


def _statuses(manager, object_id):
    """The statuses of a pkey's or member's jobs, oldest first"""
    with manager.sessionmaker() as session:
        query = sa.select(db.Job.status).where(db.Job.object_id == object_id)
        return [s.value for s in session.scalars(query.order_by(db.Job.id))]


def _age_jobs(manager):
    """Put every job past job_timeout"""
    with manager.sessionmaker() as session:
        for job in session.scalars(sa.select(db.Job)):
            job.created_at -= datetime.timedelta(seconds=manager.config.job_timeout + 1)
        session.commit()


def _file(config):
    return pathlib.Path(config.partitions_file).read_text()


def _swept(config):
    return {
        pkey: {f"{guid:016x}": membership for guid, membership in members.items()}
        for pkey, members in partitions.memberships(_file(config)).items()
    }


def test_off_is_a_503_never_a_404(client, manager, config):
    # networking-mlnx takes a 404 as removed, but what it added stays.
    _add(client, SUB, G1)
    manager.reconcile()
    assert not config_mod.Config().native_pkeys
    config.native_pkeys = False
    off = testclient.TestClient(api.create_app(config, manager), headers=AUTH)
    _create(off, SUB, expect=503)
    _add(off, SUB, G1, expect=503)
    _delete(off, SUB, expect=503)
    _delete(off, SUB, G1, expect=503)
    assert off.get(f"{PKEYS}/0x7ff0").status_code == 503
    assert off.get(PKEYS).status_code == 503
    manager.reconcile()
    assert _swept(config)[SUB] == {G1: "full"}


def test_it_needs_the_token(client):
    for method, path in (
        ("POST", "/add"),
        ("POST", "/"),
        ("GET", "/0x7ff0"),
        ("DELETE", "/0x7ff0"),
        ("DELETE", f"/0x7ff0/guids/{G1}"),
    ):
        response = client.request(
            method, PKEYS + path, json={}, headers={"Authorization": "Basic no"}
        )
        assert response.status_code == 401


def test_a_new_pkey_is_listed_at_once(client):
    assert _get(client, SUB) is None
    _create(client, SUB, "net-id")
    body = client.get(f"{PKEYS}/0x7ff0?guids_data=true").json()
    assert body == {"partition": "net-id", "ip_over_ib": True, "guids": []}


def test_a_trunks_guid_is_full_in_its_parents_pkey_and_limited_in_another(
    client, manager, config
):
    _add(client, PARENT, G1, membership="full", index0=True)
    _add(client, SUB, G1, membership="limited")
    _add(client, SUB, G2, membership="full", index0=True)
    # Not applied yet, but never hidden
    assert _get(client, PARENT) == {G1: None}
    assert _get(client, SUB) == {G1: None, G2: None}
    manager.reconcile()
    assert _get(client, PARENT) == {G1: "full"}
    assert _get(client, SUB) == {G1: "limited", G2: "full"}
    swept = _swept(config)
    assert swept[PARENT] == {G1: "full"}
    assert swept[SUB] == {G1: "limited", G2: "full"}
    # Each member has its own index 0 (specs/native-pkeys.md, Index 0).
    lines = _file(config).splitlines()
    flags = "ipoib, rate=3, mtu=4, sl=0"
    assert f"pkey-0x7ff0=0x7ff0, indx0, {flags} : 0x{G2}=full ;" in lines
    assert f"pkey-0x7ff0=0x7ff0 : 0x{G1}=limited ;" in lines


def test_the_list_has_every_pkey_in_use(client, manager):
    def listed():
        return client.get(PKEYS).json()

    reserved = ["0x7ffe", "0x7fff"]
    assert listed() == reserved
    _create(client, SUB)
    manager.put_network(NETWORK_ID, conftest.network(segmentation_id=100))
    everything = ["0x64", "0x7ff0", *reserved]
    assert listed() == everything
    manager.reconcile()
    # Deleted, but OpenSM has them until it sweeps again
    _delete(client, SUB)
    manager.delete_network(NETWORK_ID)
    assert listed() == everything
    manager.reconcile()
    assert listed() == reserved


def test_without_ip_over_ib(client, manager, config):
    _create(client, SUB, ip_over_ib=False)
    manager.reconcile()
    assert "pkey-0x7ff0=0x7ff0 :  ;" in _file(config).splitlines()


def test_many_members_are_split_into_short_lines(client, manager, config):
    guids = [f"02ffee00{n:08x}" for n in range(1, 101)]
    _add(client, SUB, *guids, membership="limited")
    manager.reconcile()
    assert _get(client, SUB) == dict.fromkeys(guids, "limited")
    assert max(map(len, _file(config).splitlines())) <= partitions.MAX_LINE


def test_a_removed_guid_is_listed_until_swept_out(client, manager, config):
    _add(client, SUB, G1, G2, membership="limited")
    manager.reconcile()
    _delete(client, SUB, G1)
    assert _get(client, SUB) == {G1: "limited", G2: "limited"}
    _delete(client, SUB, G1)
    manager.reconcile()
    assert _get(client, SUB) == {G2: "limited"}
    assert G1 not in _file(config)
    _delete(client, SUB, G1, expect=404)


def test_a_guid_removed_before_it_was_applied_never_is(client, manager, config):
    _add(client, SUB, G1)
    _delete(client, SUB, G1)
    assert _get(client, SUB) == {G1: None}
    manager.reconcile()
    assert _get(client, SUB) == {}
    assert G1 not in _file(config)


def test_a_deleted_pkey_is_listed_until_swept_out(client, manager, config):
    _add(client, SUB, G1, membership="limited")
    manager.reconcile()
    _delete(client, SUB)
    assert _get(client, SUB) == {G1: "limited"}
    manager.reconcile()
    assert _get(client, SUB) is None
    assert "0x7ff0" not in _file(config)
    _delete(client, SUB, expect=404)
    with manager.sessionmaker() as session:
        assert not session.scalars(sa.select(db.NativeMember)).all()


def test_a_pkey_created_again_before_it_was_swept_out(client, manager):
    _add(client, SUB, G1, membership="limited")
    manager.reconcile()
    _delete(client, SUB)
    _create(client, SUB, "new")
    _add(client, SUB, G2, membership="limited", partition_name="new")
    assert _get(client, SUB) == {G1: "limited", G2: None}
    manager.reconcile()
    assert _get(client, SUB) == {G2: "limited"}
    assert client.get(f"{PKEYS}/0x7ff0").json()["partition"] == "new"


def test_a_membership_changes(client, manager):
    _add(client, SUB, G1, membership="full")
    manager.reconcile()
    _add(client, SUB, G1, membership="limited")
    assert _get(client, SUB) == {G1: None}
    manager.reconcile()
    assert _get(client, SUB) == {G1: "limited"}


def test_a_removed_member_has_the_last_membership_it_was_known_to(client, manager):
    _add(client, SUB, G1, membership="full")
    manager.reconcile()
    _add(client, SUB, G1, membership="limited")
    _delete(client, SUB, G1)
    assert _get(client, SUB) == {G1: "full"}


def test_the_same_again_changes_nothing(client, manager):
    _add(client, SUB, G1)
    manager.reconcile()
    _add(client, SUB, G1)
    assert _get(client, SUB) == {G1: "full"}


def test_memberships_in_one_request(client, manager):
    _add(client, SUB, G1, "0x" + G2.upper(), memberships=["full", "limited"])
    manager.reconcile()
    assert _get(client, SUB) == {G1: "full", G2: "limited"}


@pytest.mark.parametrize(
    "change",
    [
        {"pkey": "0x7fff"},
        {"pkey": "0xfff0"},
        {"pkey": "0x0"},
        {"pkey": 0x7FF0},
        {"pkey": "0x7ffe"},  # the flat networks'
        {"guids": []},
        {"guids": G1},
        {"guids": ["f" * 16]},
        {"guids": ["0" * 16]},
        {"guids": ["1234"]},
        {"guids": [G1 + "=full, ALL"]},
        {"guids": [G1 + "\n"]},
        {"membership": "both"},
        {"membership": ["full"]},
        {"membership": "full", "memberships": ["full"]},
        {"memberships": ["full", "full"]},
        {"guids": [G1, G1], "memberships": ["full", "limited"]},
        {"index0": "true"},
        {"partition_name": ""},
        {"partition_name": "n" * 41},
    ],
)
def test_what_can_never_succeed_is_a_400(client, manager, config, change):
    body = {"pkey": "0x7ff0", "partition_name": "net", "guids": [G1]}
    response = client.post(f"{PKEYS}/", json={**body, **change})
    assert response.status_code == 400
    manager.reconcile()
    assert G1 not in _file(config)


def test_a_name_never_reaches_the_file(client, manager, config):
    _create(client, SUB, "x=0x1:ALL=full;#")
    manager.reconcile()
    assert "ALL=full" not in _file(config)


def test_another_name_conflicts(client):
    _create(client, SUB, "one")
    _create(client, SUB, "one")
    _create(client, SUB, "two", expect=409)


def test_guids_are_only_added_to_the_pkey_they_name(client, manager):
    # As from a late request, after another network took the pkey
    _add(client, SUB, G1, create=False, expect=409)
    assert _get(client, SUB) is None
    _create(client, SUB, "new")
    _add(client, SUB, G1, partition_name="old", expect=409)
    assert _get(client, SUB) == {}
    # UFM's documentation has the name as optional.
    body = {"pkey": "0x7ff0", "guids": [G1]}
    assert client.post(f"{PKEYS}/", json=body).status_code == 200
    assert _get(client, SUB) == {G1: None}
    _delete(client, SUB)
    _add(client, SUB, G1, partition_name="new", expect=409)
    manager.reconcile()
    assert _get(client, SUB) is None


def test_two_pkeys_at_index_0_conflict_until_one_is_removed(client, manager):
    _add(client, PARENT, G1, index0=True)
    _add(client, SUB, G1, index0=True, expect=409)
    assert _get(client, SUB) == {}
    _delete(client, PARENT, G1)
    _add(client, SUB, G1, index0=True)
    manager.reconcile()
    assert _get(client, SUB) == {G1: "full"}


def test_frozen(config, manager):
    class Coordinator:
        frozen = True

    config.native_pkeys = True
    frozen = testclient.TestClient(
        api.create_app(config, manager, Coordinator()), headers=AUTH
    )
    _create(frozen, SUB, expect=503)
    _add(frozen, SUB, G1, expect=503, create=False)
    _delete(frozen, SUB, expect=503)
    _delete(frozen, SUB, G1, expect=503)


def test_a_later_request_ends_the_jobs_of_the_earlier(client, manager):
    # An open job left behind would hold other ports' grants.
    _add(client, SUB, G1)
    _delete(client, SUB, G1)
    _add(client, SUB, G1, membership="limited")
    _delete(client, SUB)
    _create(client, SUB)
    member = f"0x7ff0/{G1}"
    assert _statuses(manager, member) == ["Failed"] * 3 + ["Pending"]
    assert _statuses(manager, "0x7ff0") == ["Failed"]
    manager.reconcile()
    assert _statuses(manager, member)[-1] == "Completed"


def test_effects_hold_only_with_what_was_asked():
    member = partitions.native_member_id(SUB, G1)
    limited = effects.native_member_present(member, SUB, G1, "limited")
    absent = effects.native_member_absent(member, G1)
    gone = effects.native_pkey_absent("0x7ff0", [G1])
    swept = {
        membership: partitions.attribute(
            f"p=0x7ff0 : 0x{G1}={membership} ;", {}, {}, native={SUB}
        )
        for membership in ("full", "limited")
    }
    empty = partitions.attribute("p=0x7ff0 : ;", {}, {}, native={SUB})
    nothing = partitions.attribute("", {}, {}, native={SUB})
    assert effects.holds(limited, swept["limited"])
    assert not effects.holds(limited, swept["full"])
    assert not effects.holds(limited, empty)
    assert effects.holds(absent, empty)
    assert not effects.holds(absent, swept["limited"])
    assert effects.holds(gone, nothing)
    assert not effects.holds(gone, empty)


# The two APIs apart


def test_what_a_network_holds_conflicts(client, manager):
    manager.put_network(NETWORK_ID, conftest.network(segmentation_id=SUB))
    manager.put_port(PORT_ID, conftest.port())
    _create(client, SUB, expect=409)
    _add(client, SUB, G1, expect=409)
    _add(client, PARENT, f"{GUID:016x}", expect=409)
    assert _get(client, PARENT) == {}


def test_a_networks_pkey_never_looks_empty(client, manager):
    """networking-mlnx takes a 404 as removed, so a pkey that the CloudX API
    has, or had until a sweep that is yet to come, isn't one"""

    def check(expect):
        assert ("0x7ff0" in client.get(PKEYS).json()) == (expect == 409)
        if expect == 409:
            _create(client, SUB, expect=409)
        _delete(client, SUB, expect=expect)
        _delete(client, SUB, f"{GUID:016x}", expect=expect)
        assert client.get(f"{PKEYS}/0x7ff0").status_code == expect

    manager.put_network(NETWORK_ID, conftest.network(segmentation_id=SUB))
    manager.put_port(PORT_ID, conftest.port())
    check(409)
    manager.reconcile()
    check(409)
    manager.delete_network(NETWORK_ID)
    check(409)
    manager.reconcile()
    check(404)


def test_a_network_waits_for_a_native_pkey(client, manager, config):
    _add(client, SUB, G1)
    manager.reconcile()
    job = manager.put_network(NETWORK_ID, conftest.network(segmentation_id=SUB))
    manager.reconcile()
    assert manager.get_job(job).status == db.JobStatus.PENDING
    assert "waiting: " in manager.get_job(job).error
    _delete(client, SUB)
    manager.reconcile()
    manager.reconcile()
    assert manager.get_job(job).status == db.JobStatus.COMPLETED
    assert _swept(config).get(SUB, {}) == {}


def test_a_port_waits_for_a_native_member(client, manager, config):
    text = f"{GUID:016x}"
    _add(client, SUB, text, membership="limited")
    manager.put_network(NETWORK_ID, conftest.network())
    job = manager.put_port(PORT_ID, conftest.port())
    manager.reconcile()
    assert manager.get_job(job).status == db.JobStatus.PENDING
    _delete(client, SUB, text)
    manager.reconcile()
    manager.reconcile()
    assert manager.get_job(job).status == db.JobStatus.COMPLETED
    assert _swept(config)[100] == {text: "full"}
    assert SUB not in _swept(config)


def test_the_cloudx_api_works_beside_it(client, manager):
    _add(client, SUB, G1)
    assert client.post(f"{URL}/Network", json=conftest.network()).status_code == 202
    response = client.post(f"{URL}/Port", json=conftest.port())
    manager.reconcile()
    job = client.get("/ufmRestV3/" + response.json()).json()
    assert job["Status"] == "Completed"


GOOD = "Default=0x7fff : ALL=limited ;\n"


@pytest.mark.parametrize(
    "body, expected, flat",
    [
        (f"p=0x7ff0 : 0x{G1}=full ;", {}, ()),
        ("p=0x7ff0 : ;", {}, ()),
        ("", {}, ()),
        (f"p=0x7ff0 : 0x{G1}=limited, 0x{G2}=limited ;", {}, ()),
        (f"p=0x7ff0 : 0x{G1}=limited, ALL_SWITCHES=limited ;", {}, ()),
        (f"p=0x7ff0 : 0x{G1}=limited ;\nq=0x50 : 0x{G1}=limited ;", {}, ()),
        (
            f"p=0x7ff0 : 0x{G1}=limited ;\nq=0x64 : 0x{G1}=full ;",
            {0x64: {int(G1, 16)}},
            (),
        ),
        (f"p=0x7ff0 : 0x{G1}=limited ;", {}, {int(G1, 16)}),
    ],
)
def test_validate_refuses(body, expected, flat):
    with pytest.raises(partitions.InvalidPartitions):
        partitions.validate(
            GOOD + body,
            expected,
            flat,
            flat_pkey=0x7FFF,
            native={SUB: {int(G1, 16): "limited"}},
        )


def test_validate_accepts_a_guid_in_several_native_pkeys():
    partitions.validate(
        GOOD + f"p=0x7ff0 : 0x{G1}=limited ;\nq=0x7ff1 : 0x{G1}=full ;",
        {},
        native={
            SUB: {int(G1, 16): "limited"},
            PARENT: {int(G1, 16): "full"},
        },
    )


def test_a_template_that_leaves_its_last_definition_open(client, manager):
    for end in ("", " # ;", "\n\n# ;\n"):
        content = partitions.append_native(
            GOOD + "static=0x10 : ALL_SWITCHES=full" + end,
            manager.config,
            [(db.NativePkey(pkey=SUB, name="n", ip_over_ib=True), [])],
        )
        assert partitions.pkeys(content) == {0x7FFF, 0x10, SUB}


# Evidence


@pytest.fixture
def fabric(manager, reloader):
    reloader.fabric_result = Fabric((SWITCH,), ((OWN, 3),), {OWN})
    manager.confirm_fabric()
    return reloader


@pytest.mark.parametrize(
    "report",
    [
        SweepReport(unattributed=True),
        SweepReport(pkey_errors={GUID}),
        ReloadError("timeout"),
    ],
)
def test_a_networks_pkey_is_there_until_its_known_to_be_gone(
    client, manager, fabric, report
):
    manager.put_network(NETWORK_ID, conftest.network(segmentation_id=SUB))
    manager.put_port(PORT_ID, conftest.port())
    if isinstance(report, ReloadError):
        # OpenSM may have read the body, though it was never confirmed.
        reload = fabric.reload

        def failing():
            raise report

        fabric.reload = failing
        manager.reconcile()
        fabric.reload = reload
        manager.delete_network(NETWORK_ID)
    else:
        manager.reconcile()
        manager.delete_network(NETWORK_ID)
        fabric.report = report
        manager.reconcile()
    _create(client, SUB, expect=409)
    _delete(client, SUB, f"{GUID:016x}", expect=409)
    assert client.get(f"{PKEYS}/0x7ff0").status_code == 409
    assert "0x7ff0" in client.get(PKEYS).json()
    fabric.report = None
    manager.reconcile()
    manager.reconcile()
    assert _get(client, SUB) is None
    assert "0x7ff0" not in client.get(PKEYS).json()
    _create(client, SUB)


def test_a_completed_member_missing_from_the_last_body_isnt_applied(client, manager):
    # As after a version that doesn't know the native pkeys led meanwhile
    _add(client, SUB, G1)
    manager.reconcile()
    assert _get(client, SUB) == {G1: "full"}
    with manager.sessionmaker() as session:
        session.get(db.Applied, 1).attribution = "{}"
        session.commit()
    assert _get(client, SUB) == {G1: None}


def test_a_missing_switch_holds_every_native_change(client, manager, fabric):
    _add(client, SUB, G1, membership="limited")
    manager.reconcile()
    assert _get(client, SUB) == {G1: "limited"}
    whole = fabric.fabric_result
    fabric.fabric_result = Fabric((), ((OWN, 3),), {OWN})
    _delete(client, SUB, G1)
    _add(client, SUB, G2, membership="limited")
    manager.reconcile()
    assert _get(client, SUB) == {G1: "limited", G2: None}
    fabric.fabric_result = whole
    manager.reconcile()
    manager.reconcile()
    assert _get(client, SUB) == {G2: "limited"}


def test_a_pkey_error_holds_its_port_and_the_pkeys_deletion(client, manager, fabric):
    _add(client, SUB, G1, G2)
    fabric.report = SweepReport(pkey_errors={int(G1, 16)})
    manager.reconcile()
    assert _get(client, SUB) == {G1: None, G2: "full"}
    fabric.report = None
    manager.reconcile()
    assert _get(client, SUB) == {G1: "full", G2: "full"}
    fabric.report = SweepReport(pkey_errors={int(G1, 16)})
    _delete(client, SUB)
    manager.reconcile()
    assert _get(client, SUB) == {G1: "full"}
    fabric.report = None
    manager.reconcile()
    assert _get(client, SUB) is None


def test_a_change_that_failed_is_made_again_when_resent(client, manager, reloader):
    _add(client, SUB, G1, membership="limited")
    manager.reconcile()

    def rejected():
        raise PartitionsRejected("PARSE ERROR", line=None)

    reload, reloader.reload = reloader.reload, rejected
    _delete(client, SUB, G1)
    _add(client, SUB, G2, membership="limited")
    manager.reconcile()
    reloader.reload = reload
    assert _get(client, SUB) == {G1: "limited", G2: None}
    _add(client, SUB, G2, membership="limited")
    manager.reconcile()
    assert _get(client, SUB) == {G2: "limited"}


def test_a_removal_whose_apply_failed_is_settled_by_a_later_one(
    client, manager, reloader
):
    _add(client, SUB, G1)
    manager.reconcile()

    def rejected():
        raise PartitionsRejected("PARSE ERROR", line=None)

    reload, reloader.reload = reloader.reload, rejected
    _delete(client, SUB)
    manager.reconcile()
    reloader.reload = reload
    _create(client, SUB)
    manager.reconcile()
    assert _get(client, SUB) == {}


def test_a_member_quarantined_after_it_was_applied_isnt_shown(client, manager, config):
    _add(client, SUB, G1)
    manager.reconcile()
    good = manager.template
    manager.template = partitions.load_template("")
    render = manager.template.render
    static = f"static=0x10 : 0x{G1}=limited ;\n"

    class Template:
        def render(self, context):
            return render(context) + static

    # As after a restart with a static partition that has its GUID
    manager.template = Template()
    manager._render()
    assert _get(client, SUB) == {G1: None}
    manager.reconcile()
    assert G1 not in _swept(config).get(SUB, {})
    assert _get(client, SUB) == {G1: None}
    _add(client, SUB, G1)
    assert _get(client, SUB) == {G1: None}
    manager.reconcile()
    assert _get(client, SUB) == {G1: None}
    manager.template = good
    _add(client, SUB, G1)
    assert _get(client, SUB) == {G1: None}
    manager.reconcile()
    assert _get(client, SUB) == {G1: "full"}


def test_a_lasting_pkey_error_doesnt_sweep_for_good(client, manager, fabric):
    _add(client, SUB, G1)
    fabric.report = SweepReport(pkey_errors={int(G1, 16)})
    manager.reconcile()
    manager.reconcile()
    calls = fabric.calls
    assert calls == 2
    _age_jobs(manager)
    for _ in range(3):
        manager.reconcile()
    assert fabric.calls == calls
    assert _get(client, SUB) == {G1: None}
    # Sent again, it's tried again.
    fabric.report = None
    _add(client, SUB, G1)
    manager.reconcile()
    assert _get(client, SUB) == {G1: "full"}


def test_a_pkey_added_to_while_its_rejected_isnt_quarantined(
    client, manager, reloader, config
):
    _add(client, SUB, G1)
    reload = reloader.reload
    added = []

    def rejecting():
        if not added:
            added.append(G2)
            _add(client, SUB, G2)
            for number, line in enumerate(_file(config).splitlines(), 1):
                if G1 in line:
                    raise PartitionsRejected("PARSE ERROR", line=number)
        return reload()

    reloader.reload = rejecting
    manager.reconcile()
    manager.reconcile()
    assert _get(client, SUB) == {G1: None, G2: "full"}


def test_only_a_new_member_is_a_grant(client, manager):
    def grant():
        with manager.sessionmaker() as session:
            job = session.scalars(sa.select(db.Job).order_by(db.Job.id.desc())).first()
            return effects.loads(job.effect)["grant"]

    _add(client, SUB, G1)
    assert grant()
    _add(client, SUB, G1, membership="limited")
    assert not grant()


def test_a_row_another_instance_deleted_is_retried(client, manager, monkeypatch):
    _add(client, SUB, G1)
    commit = db.orm.Session.commit
    failures = [db.orm.exc.StaleDataError("gone")]

    def stale_once(session):
        if failures:
            session.rollback()
            raise failures.pop()
        commit(session)

    monkeypatch.setattr(db.orm.Session, "commit", stale_once)
    _add(client, SUB, G1, membership="limited", create=False)
    assert not failures


def test_a_member_opensm_rejects_is_quarantined_alone(
    client, manager, reloader, config
):
    _add(client, PARENT, G1)
    manager.reconcile()
    reload = reloader.reload

    def rejecting():
        for number, line in enumerate(_file(config).splitlines(), 1):
            if G2 in line:
                raise PartitionsRejected("PARSE ERROR", line=number)
        return reload()

    reloader.reload = rejecting
    _add(client, SUB, G2)
    manager.reconcile()
    assert _get(client, SUB) == {G2: None}
    assert _get(client, PARENT) == {G1: "full"}
    assert _statuses(manager, f"0x7ff0/{G2}") == ["Failed"]
    reloader.reload = reload
    _add(client, SUB, G2)
    manager.reconcile()
    assert _get(client, SUB) == {G2: "full"}


def test_the_configuration_hash_has_it_only_while_on():
    off, on = config_mod.Config(), config_mod.Config(native_pkeys=True)
    assert "native_pkeys" not in config_mod.hashed_settings(off)
    assert config_mod.config_hash(off, "k") != config_mod.config_hash(on, "k")


@pytest.mark.parametrize("seed", range(20))
def test_reading_back_never_misleads(client, manager, config, reloader, seed):
    """Whatever the order of requests, sweeps and failures: a GUID that isn't
    listed is in no swept file and won't be, and one listed with a
    membership that wasn't removed has it in the last swept file"""
    rng = random.Random(seed)  # noqa: S311 - a test's choices
    wanted = {}
    reload = reloader.reload
    swept = {}

    def sweep():
        chance = rng.random()
        if chance < 0.2:
            raise PartitionsRejected("PARSE ERROR", line=None)
        if chance < 0.4:
            lines = _file(config).splitlines()
            raise PartitionsRejected("PARSE ERROR", line=rng.randint(1, len(lines)))
        report = reload()
        if chance < 0.6:
            report = SweepReport(pkey_errors={int(rng.choice((G1, G2, G3)), 16)})
        swept.clear()
        swept.update(_swept(config))
        return report

    reloader.reload = sweep
    for number in (PARENT, SUB):
        _create(client, number)
    for _step in range(60):
        pkey, guid = rng.choice((PARENT, SUB)), rng.choice((G1, G2, G3))
        action = rng.randrange(5)
        if action < 2:
            membership = rng.choice(("full", "limited"))
            _add(client, pkey, guid, membership=membership)
            wanted.setdefault(pkey, {})[guid] = membership
        elif action == 2:
            path = f"{PKEYS}/{hex(pkey)}/guids/{guid}"
            assert client.delete(path).status_code in (200, 404)
            wanted.get(pkey, {}).pop(guid, None)
        elif action == 3 and rng.random() < 0.3:
            client.delete(f"{PKEYS}/{hex(pkey)}")
            wanted.pop(pkey, None)
            _create(client, pkey)
        elif action == 4:
            manager.reconcile()
        for number in (PARENT, SUB):
            listed = _get(client, number) or {}
            held, want = swept.get(number, {}), wanted.get(number, {})
            assert set(held) | set(want) <= set(listed)
            for member, membership in listed.items():
                if member in want and membership is not None:
                    assert held.get(member) == membership == want[member]
    reloader.reload = reload
    for number, want in wanted.items():
        for guid, membership in want.items():
            _add(client, number, guid, membership=membership)
    for number in (PARENT, SUB):
        for guid in set(_get(client, number) or {}) - set(wanted.get(number, {})):
            _delete(client, number, guid)
    manager.reconcile()
    for number in (PARENT, SUB):
        assert (_get(client, number) or {}) == wanted.get(number, {})
