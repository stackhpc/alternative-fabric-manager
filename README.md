# Alternative fabric manager

The alternative fabric manager (AFM) gives OpenStack tenants isolated
InfiniBand networks. It stands in for NVIDIA UFM as the SDN controller of
[networking-mlnx](https://opendev.org/x/networking-mlnx): it serves the
part of UFM's REST API that networking-mlnx's `mlnx_sdn_assist` mechanism
driver uses, and drives an [OpenSM](https://github.com/linux-rdma/opensm)
subnet manager to match.

In short:

- **Each Neutron VLAN network gets its own InfiniBand partition.** The
  partition key (pkey) is the network's VLAN ID.
- **Each port joins its network's partition.** The port's GUID, its
  64-bit InfiniBand identifier, is read from its DHCP client ID.
- **A port is reported up only once OpenSM has applied it.** Until then,
  networking-mlnx holds it `DOWN`.
- **OpenSM is hardened by default** for a fabric shared by tenants who
  don't trust each other.

It runs on a single node (with SQLite by default), or highly available on
every OpenSM node with Galera (see [High availability](#high-availability)).

## How it works

networking-mlnx sends each network and port to AFM as it changes:

| Request | Effect |
| --- | --- |
| `POST <url>/<domain>/Network`, `PUT` / `DELETE …/Network/<id>` | Creates or removes the network's partition, whose pkey is the network's VLAN ID (`provider:segmentation_id`) |
| `POST <url>/<domain>/Port`, `PUT` / `DELETE …/Port/<id>` | Adds or removes the port's GUID, the last 8 octets of its DHCP client ID, as a full member of its network's partition |

AFM records each change in its database and answers with a **job**, which
networking-mlnx polls with `GET <url>/app/jobs/<id>`. A single thread then
applies the recorded state:

1. It writes the whole partitions file, atomically.
2. It sends OpenSM `SIGHUP`. When only the partitions file has changed,
   OpenSM runs a pkey sweep, a pass over the fabric that updates the
   ports' pkey tables, without restarting.
3. It waits for OpenSM to log the end of the sweep. Only then does it
   complete the jobs that the file covers.

**The database is the source of truth.** Every `[opensm] check_interval`
seconds, AFM checks that OpenSM is running, and that the partitions file
is the one it last applied and the one the recorded state renders to.
If the file was edited by hand, or an apply failed, AFM writes it again and
has OpenSM apply it. A failed job's change stays in the recorded state, so
the next apply includes it.

**A 400 is final.** networking-mlnx sets the port to `ERROR` and doesn't
retry, so AFM answers 400 only to requests that can never succeed:

- a port without a usable client ID;
- a port on a network that has no partition and isn't waiting for one;
- a network whose VLAN ID is a reserved or static partition's pkey;
- a late request: a create or update of a network that was deleted, or a
  request whose Neutron revision is older than one AFM already has for the
  same object, applied or waiting.

A request that may succeed later waits instead. A network whose VLAN ID is
still another network's partition key, or a port whose GUID is still
another port's, waits until that other object is deleted: a port's GUID
can be in only one network's partition.

**Flat networks** share one partition, `[opensm] flat_pkey` (0x7ffe by
default, outside the VLAN range). networking-mlnx only tells AFM about a
new flat network once it includes
[Send flat network creation to the SDN controller](https://review.opendev.org/c/x/networking-mlnx/+/1014376).
Until then, ports on flat networks are rejected.

To create InfiniBand networks and boot virtualised and bare metal
instances on them, see
[docs/infiniband-networks.md](docs/infiniband-networks.md).

## Running it

These steps run AFM on a single node. AFM starts OpenSM itself, in a
container of its own (`[opensm] driver = managed`, the default). It writes
`opensm.conf` and `partitions.conf` before starting OpenSM, and starts it
again if it stops.

Treat AFM as root on its host: the container mounts the Docker socket, to
start OpenSM's container and read its log, and whatever can use that
socket controls the host.

1. **Stop any other subnet manager.** Stop the host's own, such as a
   distribution's `opensm` service, and make sure none runs elsewhere on
   the fabric. AFM's OpenSM runs in a container named by
   `[opensm] container` (`opensm` by default), and replaces any existing
   container of that name.

2. **Write the configuration.** Copy
   [etc/afm.conf.sample](etc/afm.conf.sample) to
   `/etc/alternative-fabric-manager/afm.conf`, and set a token. OpenSM's
   own options go in `[opensm_conf]`, for example `sm_priority = 15`.

   Before each start, AFM chooses the port OpenSM uses: the host's first
   physical InfiniBand port that isn't down, by device name, never a virtual
   function's. Its fabric checks use the same one. On a host with ports on
   more than one fabric, set `guid` in `[opensm_conf]` to the GUID of the
   right one; AFM then uses only that port.

3. **Build and start the container:**

   ```sh
   docker build --build-arg UV_VERSION="$(<.uv-version)" -t alternative-fabric-manager .
   docker run -d --init --name alternative-fabric-manager --restart unless-stopped \
     --network host \
     -v /etc/alternative-fabric-manager:/etc/alternative-fabric-manager:ro \
     -v /etc/opensm:/etc/opensm \
     -v /var/run/docker.sock:/var/run/docker.sock \
     -v afm_data:/var/lib/alternative-fabric-manager \
     alternative-fabric-manager
   ```

   Keep the container's name as `[opensm] manager_container` says
   (`alternative-fabric-manager` by default). OpenSM's container joins
   this container's PID namespace, so OpenSM stops whenever AFM does, and
   never runs with partitions that nothing keeps up to date. `--init`
   gives the container an init process, which reaps OpenSM's processes
   when OpenSM stops, since they belong to this container's namespace.

4. **Point networking-mlnx at it,** in `ml2_conf.ini`:

   ```ini
   [ml2]
   mechanism_drivers = ...,mlnx_infiniband,mlnx_sdn_assist

   [sdn]
   sync_enabled = True
   url = http://127.0.0.1:8090/ufmRestV3
   domain = cloudx
   token = <token>
   physical_networks = <InfiniBand physical networks>
   ```

5. **Wait about a minute.** On a new database, AFM records the fabric's
   switches by itself, once its checks have seen the same switches
   `[opensm] confirm_checks` times in a row. No job completes until then,
   and the check says "No expected switches yet". See
   [Expected switches](#expected-switches).

### Changing the configuration

AFM reads `afm.conf` only when it starts, and OpenSM reads `opensm.conf`
only when it starts. So every change below takes the same three steps on
a single node. In HA mode, change one node at a time instead, as
[docs/kayobe.md](docs/kayobe.md) describes.

1. **Edit** `/etc/alternative-fabric-manager/afm.conf`. The examples in
   this README show each option under its section header, such as
   `[opensm]`: set the option in that existing section. A second copy of
   a section header stops AFM starting.
2. **Restart AFM.** This restarts OpenSM too, so the fabric has no subnet
   manager until the new OpenSM is up, usually within a minute.
   Established traffic keeps flowing meanwhile, but nothing new is
   configured, and new connections and multicast joins wait for OpenSM.
   On a deployment that names `m_key_per_port`, a restart also applies a
   pending per-port M_Key target, which re-keys every port.

   ```sh
   docker restart -t 30 alternative-fabric-manager
   ```

   `-t 30` gives AFM 30 seconds to stop OpenSM cleanly before Docker
   kills it.
3. **Check that OpenSM came back.** Within a minute, the log should show
   OpenSM's "SUBNET UP", and no `ERROR` lines. The `grep -vi "key 0x"`
   keeps any key out of your terminal:

   ```sh
   docker logs --since 5m alternative-fabric-manager 2>&1 \
     | grep -E "SUBNET UP|ERROR" | grep -vi "key 0x"
   ```

### Other ways to run OpenSM

With `[opensm] driver = docker`, something else runs OpenSM, and AFM only
sends it `SIGHUP`. That OpenSM must read its partitions from `config_dir`,
bind mounted into its container. Mount the directory, not the file, so
that AFM's atomic rename reaches it. For an OpenSM container named
`opensm` that reads `/etc/opensm/partitions.conf`:

```ini
[opensm]
driver = docker
# The OpenSM container AFM signals
container = opensm
# The directory AFM writes partitions.conf into, which is bind mounted
# into OpenSM's container
config_dir = /etc/opensm
```

With `driver = none`, AFM only writes the files.

Neither of these writes `opensm.conf`, so none of AFM's hardening
applies: configure OpenSM's protection yourself. With `docker`, AFM's
fabric checks still need OpenSM's port: if you gave OpenSM one, with `-g` or
`guid`, set `guid` in `[opensm_conf]` to the same.

### UFM's native pkey API

**Experimental.** networking-mlnx normally uses UFM's CloudX API, in which
a port is a full member of one network's partition. With `[sdn] api =
ufm_pkey` it uses UFM's own pkey API instead, in which a GUID can be in
several partitions, as a full or limited member. To serve that too:

```ini
[api]
native_pkeys = true
```

In HA mode, turn it on only once every instance runs a version that has it,
and change networking-mlnx only once every instance has it on.
The two APIs can't share a pkey or a GUID: remove a network's ports and the
network before its pkey is set through the other API.
[specs/native-pkeys.md](specs/native-pkeys.md) has the details.

### Expected switches

AFM checks that OpenSM sees every switch it expects, so that an OpenSM
cut off on part of the fabric can't report it as the whole. AFM learns
the list by itself, and adds new switches the same way.

**While an expected switch is missing,** the check fails and raises an
alarm, but not every job waits:

| Job | While a switch is missing |
| --- | --- |
| A grant (a port joins a partition) that the missing switch can't affect | Completes |
| A grant on a pkey that a port may still hold stale ("tainted"), or, except for a virtual function, on a tainted host or one with another port's revocation open | Waits |
| Any port's grant, after an upgrade, until a sweep of the whole fabric | Waits |
| A revocation (a port leaves a partition, or is deleted) | Waits |

A grant can't be affected when its port is outside the missing switch's
reach, both before and after its sweep. A virtual function that
OpenSM doesn't list yet is judged by its host's physical ports, which
AFM learns at passing checks. When the switch returns, AFM sweeps again,
and the waiting jobs complete, unless they reached `[opensm]
job_timeout` meanwhile and failed. With per-port M_Keys, a switch that
doesn't answer behind a link that's up counts as hung, and holds every
job. [specs/ha.md](specs/ha.md), While a
switch is missing, has the full rules.

To see what a missing switch holds:

```sh
docker exec alternative-fabric-manager alternative-fabric-manager \
  --config-file /etc/alternative-fabric-manager/afm.conf --status
```

It shows the last fabric check, and while switches are missing, the open
jobs, tainted pkeys and tainted hosts they hold.

**To drop a switch that was removed or replaced:**

1. **Check which switches are missing,** with `--status` as above.
   The next step drops every missing switch, so make sure they are all
   ones you removed.
2. **Unplug or wipe each of them.** A hung switch can keep forwarding
   with its old partitions.
3. **Record the switches OpenSM sees now,** and reset what ports may
   still hold stale, which untaints their pkeys and hosts:

   ```sh
   docker exec alternative-fabric-manager alternative-fabric-manager \
     --config-file /etc/alternative-fabric-manager/afm.conf --confirm-fabric --reset-held
   ```

   It prints the switches it kept and those it dropped. It records
   only the switches, whatever the hardening groups. If it says the
   latest partitions haven't been swept yet, the switches are recorded:
   run `--reset-held` on its own once AFM's sweep has finished. The
   waiting jobs then complete after AFM's next sweep. With per-port
   M_Keys, the removed switch's adapter ports also need
   `--release-port <guid> ...`, which takes every GUID in one run, or
   their jobs wait (see [specs/zero-touch.md](specs/zero-touch.md), What
   stays manual).

> [!WARNING]
> Naming the experimental `m_key_per_port` group in `[opensm] hardening`
> turns per-port M_Keys on: once the fabric is ready, AFM arms the turn-on
> and restarts OpenSM by itself, which re-keys every port. Agree it with
> whoever shares the fabric before naming the group. See
> [docs/opensm-hardening.md](docs/opensm-hardening.md), Per-port M_Keys.

### High availability

With `[ha] ha = true`, an AFM instance runs on every OpenSM node, behind
HAProxy, and the instances share the deployment's Galera database. One
leader at a time runs OpenSM; the others serve the API and stand by to
take over. HA mode needs a server database and more mounts:

- [specs/ha.md](specs/ha.md) is the design, with its known limitations;
- [docs/kayobe.md](docs/kayobe.md) deploys it with Kayobe.

In HA mode, `--status` shows who holds the lease, its term, and any
freeze, including an unfreeze still pending and which manager to check.

## Hardening

AFM configures OpenSM for a fabric shared by tenants who don't trust each
other. [docs/opensm-hardening.md](docs/opensm-hardening.md) explains each
option, why it's there, and what it costs.

`[opensm] hardening` chooses groups of options in one line:

| Setting | Meaning |
| --- | --- |
| `all` (the default) | Every group that isn't experimental |
| `-sa_trust` | Everything but the named group |
| `m_key, enforcement` | Only the named groups |
| `all, m_key_per_port` | Everything, plus an experimental group |

By default AFM sets up:
- M_Key protection: the M_Key is the key that protects each port's
  settings from other subnet managers and tools;
- secret keys for the subnet manager (SM) and the subnet administrator
  (SA, OpenSM's query service), kept in AFM's database;
- the SA's enhanced trust model;
- enforcement of partitions at switch ports, and protection against
  babbling ports;
- a default partition in which every port is only a limited member
  (`[opensm] default_partition`; see [The default partition](#the-default-partition)).

**Diagnostic tools need the M_Key.** With M_Key protection on, SMP tools,
which send subnet management packets, such as `ibnetdiscover` and
`smpquery`, need `-y $KEY`. Read the key into a variable, and never print
it:

```sh
KEY=$(docker exec alternative-fabric-manager alternative-fabric-manager \
  --show-keys | awk '$1 == "m_key" {print $2}')
```

**Keys on ports have a lease.** If no subnet manager holding the key
reaches a port for an hour (the default), the port drops its protection.
So ports keyed with a lost key are expected to recover by waiting, though
that hasn't been shown on hardware yet. `[opensm] key_lease_period = 0`
makes the keys permanent instead (see docs/opensm-hardening.md, Permanent
keys).

### Experimental groups

These groups are untested on hardware, in single-node and HA mode alike.
Name them beside `all` or in a list of groups, for example
`hardening = all, allowed_sm`:

| Group | What it does | Requires | Read first |
| --- | --- | --- | --- |
| `m_key_per_port` | Gives each port an M_Key of its own, so that a key read from one port no longer opens every switch. Naming it turns per-port M_Keys on by itself, re-keying every port. It leaves keys on ports. A tool's `-y` then needs that port's own key: `KEY=$(docker exec alternative-fabric-manager alternative-fabric-manager --port-m-key <guid>)` | The managed driver and the `m_key` group | Per-port M_Keys |
| `allowed_sm` | Makes OpenSM ignore every subnet manager outside this host's physical ports, so a tenant's can't win the election. An ignored one on a port whose host may hold the fabric's keys (`--record-sm-port`) fails the fabric check | The managed driver, and the `m_key` and `sm_key` groups | Allowed subnet managers, and its Before enabling checklist |
| `class_keys` | Keys every port's vendor-specific, congestion control and node-to-node classes from a stored seed. It leaves keys on ports; turn it off by disabling first | | Class keys, and its Before enabling checklist |
| `sa_rate` | Limits each port's SA requests | | SA request rate |

The sections in the last column are in
[docs/opensm-hardening.md](docs/opensm-hardening.md). Every hardening
group, these included, takes effect only with the managed driver, which
writes `opensm.conf`.

## The partitions file

### Your own template

AFM renders `partitions.conf` from a Jinja template, in a sandbox. Use
your own template to add static partitions or multicast groups, for
example a storage partition for servers outside OpenStack.

1. **Start from AFM's default template.** This copies it out of the
   running image into AFM's configuration directory, which the container
   already mounts:

   ```sh
   docker exec alternative-fabric-manager python -c \
     'from alternative_fabric_manager.partitions import DEFAULT_TEMPLATE; print(DEFAULT_TEMPLATE, end="")' \
     | sudo tee /etc/alternative-fabric-manager/partitions.conf.j2 > /dev/null
   ```

   The template gets `default_partition`, `networks` (each with `id`,
   `name`, `pkey`, `pkey_hex` and `guids`), `flat` (the flat networks'
   partition, with `name`, `pkey`, `pkey_hex` and `guids`), `ipoib`
   (`rate`, `mtu`, `sl`, and `flags`, as the default template writes them)
   and `generation`. Keep the default template's loop over the networks as it
   is: it writes `indx0`, without which a guest's IPoIB interface lands in
   the default partition, and splits big partitions over several lines,
   since OpenSM reads each line into a fixed buffer.

2. **Add your partitions** at the end of the file, in OpenSM's
   `partitions.conf` syntax. For example, a storage partition with two
   servers' port GUIDs as full members:

   ```
   storage=0x0100, ipoib : 0x0002c90300a1b2c3=full, 0x0002c90300a1b2c4=full ;
   ```

   Choose a pkey that no network uses as its VLAN ID: from then on, AFM
   rejects a network whose VLAN ID is a static partition's pkey (0x0100 is
   VLAN 256). The GUIDs must not be OpenStack ports' (see the checks
   below).

3. **Point AFM at it,** in `afm.conf`:

   ```ini
   [opensm]
   partitions_template = /etc/alternative-fabric-manager/partitions.conf.j2
   ```

4. **Restart AFM and check it,** as in
   [Changing the configuration](#changing-the-configuration). Then read
   the file OpenSM now uses, which holds GUIDs and pkeys but no keys:

   ```sh
   docker exec alternative-fabric-manager cat /etc/opensm/partitions.conf
   ```

To go back to the default, empty `partitions_template` and restart.

AFM checks whatever the template renders before writing it:

- the default partition must be defined;
- each network's partition, and the flat networks' partition, must have
  exactly its ports as full members;
- a port may be in only one of those, and in no other partition;
- `ALL`, `ALL_CAS` and `ALL_VCAS` can't be full members of any partition
  but a network's.

A file that fails the check isn't written, and its jobs fail. A network
whose VLAN ID is a static partition's pkey is rejected when it is sent.

### The default partition

`[opensm] default_partition` is written to the file as it is. By default
every port is only a limited member, so tenants can't reach each other
there:

```ini
[opensm]
default_partition = Default=0x7fff, ipoib : ALL=limited, SELF=full ;
```

**On a fabric that already runs IPoIB,** give the default partition's
broadcast group the rate and MTU it has now. Otherwise OpenSM recreates
the group, which disrupts IPoIB on the default partition across the
fabric.

1. Read the group's rate and MTU, before AFM takes over the fabric. The
   default partition's IPv4 broadcast group has the MGID
   `ff12:401b:ffff::ffff:ffff`:

   ```sh
   saquery -g | grep -A12 "MGID.*ff12:401b:ffff::ffff:ffff" | grep -E "Mtu|Rate"
   ```

   The values include two selector bits: take the low 6 bits. For
   example `Mtu.....0x84` is `mtu=4`, and `Rate.....0x82` is `rate=2`.

2. Write the values you read into the line, in the existing `[opensm]`
   section, for example for a rate of 2 and an MTU of 4:

   ```ini
   [opensm]
   default_partition = Default=0x7fff, ipoib, rate=2, mtu=4, sl=0 : ALL=limited, SELF=full ;
   ```

**If ports on your fabric rely on full membership** of the default
partition (`ALL=full`), the check refuses it unless you allow it as well.
That lets every port, other tenants' included, reach every other in the
default partition, so read
[docs/opensm-hardening.md](docs/opensm-hardening.md), The default
partition, first:

```ini
[opensm]
default_partition = Default=0x7fff, ipoib : ALL=full ;
shared_default_partition = true
```

If you run the networking-mlnx tempest plugin, tell it too, or its test
that guests on different networks can't reach each other in the default
partition fails, since they now can. In `tempest.conf`:

```ini
[networking_mlnx]
shared_default_partition = True
```

Restart AFM after either change, as in
[Changing the configuration](#changing-the-configuration).

## When a switch port stops enforcing partitions

A switch port enforces partitions with a table of the pkeys it lets
through. If the host behind it has ports in more networks than that table
holds, OpenSM logs `ERR 0507` or `ERR 0513` and **clears the port's
enforcement bit**. The switch then lets any pkey through that port, so the
host behind it can reach other tenants' partitions.

AFM can't fix that by itself, so it fails closed. It records the switch
port, logs "OpenSM cleared a switch port's enforcement", and **no job
completes, for any port on the fabric**, until an operator has dealt with
it. New ports stay `DOWN` meanwhile, and Nova's wait for them fails.

To deal with it (in a container, prefix each command with
`docker exec alternative-fabric-manager`):

1. **List the ports**, as `<switch GUID>:<port>`:

   ```sh
   alternative-fabric-manager --config-file /etc/alternative-fabric-manager/afm.conf \
     --show-enforcement-errors
   ```

   `unattributed` means OpenSM's message named no switch port. Read
   OpenSM's log around its "Clearing Enforcement bit" message to find it.
2. **Find the host behind each port,** with `ibnetdiscover -y $KEY`, or
   with `smpquery -y $KEY -D nodeinfo <directed route>` if LIDs aren't
   assigned. `KEY` is the M_Key (see [Hardening](#hardening)).
3. **Bring the port's pkeys within its table.** Move that host's ports onto
   fewer networks, or take the host out of service. Until then, treat that
   host as able to reach any partition.
4. **Check that the port enforces again** after OpenSM's next sweep:
   `smpquery -y $KEY portinfo -G 0x<switch GUID> <port>` shows
   `PartEnforceInb` and `PartEnforceOutb` set.
5. **Clear the errors,** so that jobs complete again:

   ```sh
   alternative-fabric-manager --config-file /etc/alternative-fabric-manager/afm.conf \
     --clear-enforcement-errors
   ```

   Clear only ports you checked in step 4. Clearing doesn't wait for
   proof: OpenSM may not log the error again for a port it still can't
   enforce, so a port cleared too early can go unnoticed.

## Development

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

CI also runs the tests inside the image, against the installed package,
on SQLite and on MariaDB, and smoke-tests the runtime image. To do the
same locally:

```sh
docker build --build-arg UV_VERSION="$(<.uv-version)" --target test -t afm-test .
docker run --rm afm-test -q
docker build --build-arg UV_VERSION="$(<.uv-version)" -t afm .
.github/scripts/smoke-test.sh afm
```

The uv version is recorded in `.uv-version`; pass it to local Docker
builds as above.

## Container images

GitHub Actions publishes multi-architecture images to
`ghcr.io/stackhpc/alternative-fabric-manager`:

- **Releases** are tagged `<major>.<minor>.<patch>`, for example `0.1.0`,
  from immutable Git tags. The **Release** workflow bumps the version,
  tags it, drafts the release and builds its image; see
  [docs/releasing.md](docs/releasing.md).
- **Every build** also gets an immutable `sha-<commit>` tag, and a
  `build-<run-id>-<attempt>` tag that tells rebuilds of the same commit
  apart.

An image is published only once its amd64 build passes the image tests.
Pin deployments to a release image's digest, never to a mutable
convenience tag.

The weekly dependency workflow opens a fresh pull request when updates are
available. It updates the uv image's version and digest, the Python base
image's digest, and every dependency in `uv.lock`, then runs the full test
suite and the image tests on the proposed commit.
