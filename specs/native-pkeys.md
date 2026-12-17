# UFM's native pkey API

Experimental, and off unless `[api] native_pkeys` is true.

## Why

networking-mlnx manages partitions through UFM's CloudX API, in which a
port is on one network, as a full member. A trunk needs more: its port is a
full member of the parent network's partition, and a limited member of each
subport's. UFM's own API, `/resources/pkeys`, can say that, since it knows
only pkeys, GUIDs and memberships. networking-mlnx's `[sdn] api = ufm_pkey`
uses it, and this lets AFM serve it.

## Requests

All under `url_prefix`, with the same token as the CloudX API:

| Request | Does |
| --- | --- |
| `POST /resources/pkeys/add` | Creates an empty pkey: `pkey`, `partition_name`, `ip_over_ib` |
| `POST /resources/pkeys/` | Adds `guids` to `pkey`, which must exist, and have the name `partition_name` if given, with one `membership` or a list of `memberships`, and `index0`. A GUID already there gets the new membership |
| `DELETE /resources/pkeys/<pkey>/guids/<guid>[,<guid>...]` | Removes GUIDs |
| `DELETE /resources/pkeys/<pkey>` | Removes a pkey and its members |
| `GET /resources/pkeys/<pkey>?guids_data=true` | Reads a pkey back |
| `GET /resources/pkeys` | Lists every pkey in use, as `["0x1", ...]`, the CloudX API's and the template's too. networking-mlnx confirms a 404 by it |

UFM may create a missing pkey for `POST /resources/pkeys/`; AFM doesn't, so that a
late request can't bring back a deleted network's pkey.

There is no PUT, which replaces a pkey's whole membership in UFM.

| Answer | When |
| --- | --- |
| 200 | Recorded, not yet applied |
| 400 | It can never succeed: malformed, or a reserved pkey |
| 404 | No such pkey, or none of the GUIDs is in it. Only once OpenSM has swept it out, so it is safe to take as done. Never because AFM can't tell |
| 409 | It clashes with something that may go away, or, for a GET or DELETE too, the CloudX API holds the pkey. networking-mlnx sends it again |
| 503 | The option is off, or frozen, or not serving, as for CloudX |

A 409 also ends that run of networking-mlnx's journal, so a lasting clash
delays the rows behind it.

## Reading back

A change is answered without a job, so the client reads the pkey back. The
answer must be as good as a completed job, and must never hide a membership
that a port has or is about to have: a client that deletes a port whose GUID
isn't listed takes it as already gone, and it would stay in the partition.

| Member | Listed as |
| --- | --- |
| Applied | Its membership |
| Recorded, or changed, but not applied | `"membership": null` |
| Removed, but maybe still held | The last membership it was known to have, or null |
| Removed, and swept out | Not listed |

"Applied" means exactly what it means for a job (specs/ha.md, Job
completion): each change to a member, and each pkey's deletion, has a job
inside AFM, with an effect, which completes on the same evidence. The last
swept body must still have the membership too, so that one that a
quarantine later took out isn't shown as applied.

These jobs have no deadline, as nobody polls one: the client decides when to
give up, and a removal stays open until it is swept. After `job_timeout`
such a job no longer makes AFM sweep again for a port whose pkey table
OpenSM can't set, which would sweep a shared fabric for good. The same
request sent again has it swept once more, and replaces a job that failed.

A new pkey is listed at once. It has no members, so it grants nothing.

## The two APIs apart

The CloudX API's rule, that a GUID is in only one network's partition as a
full member, is unchanged. Only the native API can put a GUID in several
pkeys, or make it a limited member. Neither can touch what the other holds:

- a CloudX request for a pkey or GUID that the native API holds waits, as it
  would for another network or port (specs/ha.md, Requests that wait), and
  fails at its deadline;
- a native request for one that the CloudX API holds gets 409.

A pkey that the CloudX API gave up gets 409 too, for a GET, a DELETE or an
add, while the last swept body has it or some port may still hold it, by the
possibly held memberships (specs/ha.md): otherwise a GUID that OpenSM still
has would be missing from an answer. After `--confirm-fabric` drops a switch,
that can last until `--reset-held`.

The native API holds a pkey or GUID until its removal is swept. The CloudX
API holds one until its deletion arrives, as between its own objects.

`validate()` checks both before any file is written: each native pkey has
exactly its members, with their memberships, and no GUID of one API is in a
partition of the other, or in a static partition of the template.

## Index 0

A GUID has one pkey at index 0 of its port's table, which its own IPoIB
interface uses. Adding it with `index0` to a second pkey gets 409, since
OpenSM would choose between them by the order of the file. `indx0` applies to
a definition's members, not to the whole pkey, so one pkey can have it for
some members only: AFM writes those in a definition of their own. Tested on
ConnectX-5 virtual functions, whatever the order of the definitions.

The native partitions follow the template's, which doesn't see them.

## While a switch is missing

The native API names no host, so the rules for completing a grant on a
partial check (specs/ha.md, While a switch is missing) can't judge its
changes. Each waits for the whole fabric. A change that may take a
membership away is a revocation on an unknown host: while one is open, so
do grants to CloudX ports other than virtual functions. A new member takes
nothing away, so holds up no one. A removal that OpenSM can't apply holds
them for as long as that lasts, with no deadline.

## Storage

`native_pkeys` holds each pkey's name, `ip_over_ib` and whether it is being
removed. `native_members` holds each (pkey, GUID), its membership, `index0`,
whether it is being removed, the last membership it was known to have, and
its latest job.

Turning the option off stops the API only: every request gets 503, never a
404, which would read as a removal. What it recorded stays in force, as
removing it would cut ports off.

**Upgrades.** A previous version doesn't render these tables, and answers 404
for the API, so:

1. turn the option on only once every instance has this version;
2. set networking-mlnx's `api` only once every instance has the option on;
3. before a downgrade, set it back, and remove every native pkey while this
   version still runs.

In HA mode the option is part of
the configuration hash while it is on, so that instances must agree on it
(specs/ha.md, Configuration epochs).

## Where UFM may differ

A client that works with AFM may still fail with UFM. UFM's documentation
(6.15 to 6.27) leaves these open, or says otherwise:

| Point | AFM | UFM's documentation |
| --- | --- | --- |
| GET of a missing pkey | 404 | Doesn't say |
| A pkey's name | Returned as sent; another name gets 409 | Names only since 6.21; doesn't say that one is kept as sent, and suggests that a POST may change it |
| `/add` of a pkey that exists | 200 with the same name, changing nothing | Doesn't say |
| DELETE of a GUID that isn't in the pkey | 404 | 200 or 400 |
| `index0` in two pkeys | 409 | Doesn't say |
| A null `membership` | Not applied yet | Has one in an example, unexplained |
| Whether a pkey read back is what OpenSM has | Yes | Doesn't say |
| `mtu_limit`, `rate_limit`, `service_level` | Ignored: `[opensm] ipoib_*` applies to every pkey | Sets them; defaults of 2K and 2.5 Gb/s |
| `qos_conf`, `last_updated` | Not supported | Supported |

## Known limitations

- The native API carries no revision, so not every late request can be
  refused (specs/ha.md, Late requests). One for a pkey that another network
  has since taken gets 409, by its name. One that adds a GUID that left the
  same network since is accepted, and one that creates a deleted network's
  pkey again leaves an empty one, which grants nothing.
- Pkeys created through the CloudX API can't be adopted: remove them first.
