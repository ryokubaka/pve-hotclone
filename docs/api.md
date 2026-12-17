# API and plan format

## CLI

```
hotclone version
hotclone check [--json]
hotclone plan --source 111,112,113 --target 201,202,203 [--out plan.json]
               [--mode baseline|instant] [--storage local] [--scratch-storage local]
               [--node ludus]
               [--name-prefix PREFIX] [--name-suffix SUFFIX]
               [--bridge vmbr1002] [--tag 10] [--description TEXT]
               [--pool ludus-user2] [--keep-macs] [--json]
hotclone clone --plan plan.json [--mode baseline|instant] [--dry-run] [--json]
               [--owner USER] [--task UPID] [--lock-timeout SECONDS]
hotclone cleanup --vmid 201,202,203 [--force] [--json]
               [--owner USER] [--task UPID] [--lock-timeout SECONDS]
hotclone queue [--json]
hotclone normalize [--vmid 201,202] [--json]
               [--owner USER] [--task UPID] [--lock-timeout SECONDS]
```

Exit codes:

- `0` success
- `2` invalid input or plan
- `3` host is not compatible
- `4` clone failed; sources resumed and partial targets removed
- `5` cleanup failed
- `6` `--lock-timeout` expired while waiting for another job
- `7` `normalize` could not move a clone onto its LVM volumes; both VMs keep
  running on their scratch overlays

## Concurrent jobs

`clone`, `cleanup`, and `normalize` run as jobs that lock every VMID they touch: the sources
and the targets. A job that shares a VMID with a running or earlier job waits
for it and is never rejected for contention. Waiting jobs start in arrival
order. Jobs that share no VMID run at the same time. `--dry-run` takes no lock.

While a job waits, it prints a line such as
`hotclone: job 3f2a9c1b7d0e clone-instant by bob@pam is waiting for job 9b1c0e2f4a6d clone-instant by alice@pam (task UPID:...) [running] on VM 111`
to stderr, which the Proxmox task log shows. It prints the line again every
10 seconds and when the blocker changes.

The host checks (target VMID free, source running) run after the locks are
taken. If an earlier job created the same target VMID, the waiting job then
fails with the usual "target VMID already exists" error.

`hotclone queue` lists the live jobs in queue order with their state
(`waiting` or `running`), owner, Proxmox task, VMIDs, and blockers. Locks are
`flock` locks under `/run/lock/hotclone`, and the job registry is
`/run/hotclone/jobs`, so a crashed job releases its locks and its registry
entry is dropped. Locks are node-local: a plan always runs on the node that owns
its sources.

## Normalization

A disk on LVM-thin storage is frozen onto qcow2 overlays in a scratch file
storage, then normalized: the target moves onto its own thin LV and the source
moves back onto its original LV (see [architecture](architecture.md#lvm-thin)).
`clone` normalizes before it returns. If that fails, the clone still succeeds,
its result has a `warnings` entry, and the work is kept in
`/var/lib/hotclone/normalize/<target>.json`. `hotclone normalize` (every pending
clone, or `--vmid`) finishes it; each step is safe to repeat. `hotclone check`
warns about every clone still pending.

## Plan format

```json
{
  "version": 1,
  "node": "ludus",
  "atomic": true,
  "mode": "instant",
  "storage": "local",
  "scratch_storage": "local",
  "targets": [
    {
      "source_vmid": 111,
      "target_vmid": 201,
      "name": "range2-GOAD-DC01",
      "description": "{ \"groups\": [\"range2-GOAD\"] }",
      "pool": "ludus-user2",
      "storage": "local",
      "net": [
        {
          "model": "virtio",
          "bridge": "vmbr1002",
          "tag": 10,
          "mac": "BC:24:11:00:00:01"
        }
      ],
      "onboot": 0
    }
  ]
}
```

Rules:

- `version` must be `1`.
- `node` must match the host's node name.
- `atomic` must be `true` for a set clone.
- `source_vmid` and `target_vmid` must be positive integers and must not
  collide.
- `target_vmid` must not already exist.
- `storage`, and every storage that holds a source disk, must be a supported
  backend. `hotclone check` lists each storage with the reason it is not
  supported.
- Source disks must be qcow2 or raw. EFI and TPM state disks must be qcow2.
- `scratch_storage` is optional and used only for disks on LVM-thin. It must be
  a file storage (`dir`, `cifs`, `nfs`) with VM disk images in its content. When
  omitted, hotclone uses `storage` if it holds files, else `local`, else the
  first other active file storage.
- A disk on LVM-thin gets its native LV in the source disk's storage, whatever
  `storage` says: a thin snapshot cannot leave its pool. The LV
  (`vm-<target>-disk-<n>`) must not exist, and the pool must be under 90% full
  for data and metadata.
- `net` entries replace the source NICs in order. Omitted NICs are copied.
- `name` must be a valid Proxmox VM name.
- `description` is passed through as-is. It is written as a Proxmox comment line
  with the same URL encoding Proxmox uses, so the API and Ludus' dynamic
  inventory see the decoded text.

`hotclone plan` reads the source configs and fills in source-derived defaults.
By default it generates a fresh MAC address for every target NIC. Use
`--keep-macs` to copy the source MACs. The user can edit the JSON before
`hotclone clone`.

`pool` is optional. When set, the target is added to that Proxmox pool; the pool
must already exist. Ludus uses a per-range pool, so set it when cloning for a
Ludus range.

## Proxmox API

```
GET    /nodes/{node}/hotclone
GET    /nodes/{node}/hotclone/queue
POST   /nodes/{node}/hotclone/check
POST   /nodes/{node}/hotclone/clone
DELETE /nodes/{node}/hotclone/cleanup/{vmid}
POST   /nodes/{node}/hotclone/normalize/{vmid}
```

`GET /nodes/{node}/hotclone` returns the plugin version, the helper path, and
whether instant mode is available.

`clone` accepts:

- `plan` (required): the plan JSON as a string.
- `mode` (optional): `baseline` or `instant`, overriding the plan.
- `dry_run` (optional): validate and print results without cloning.

`clone`, `cleanup`, and `normalize` return a Proxmox task UPID. The task log contains the
orchestrator output and per-target timings. A task that waits for another job
stays running and logs what it is waiting for; see Concurrent jobs. The API
passes the caller as `--owner` and the task UPID as `--task`.

`queue` returns the `hotclone queue --json` array: `id`, `seq`, `kind`
(`clone-instant`, `clone-baseline`, `cleanup`, `normalize`), `owner`, `task`, `sources`,
`targets`, `state`, `pid`, `created_at`, `started_at`, and `waiting_on`.

The API module is registered under `/nodes/{node}/hotclone` by adding
`PVE::API2::HotClone` to `PVE::API2::Nodes`. `install.sh` patches the file
idempotently with marker comments; `repair.sh` re-applies the patch after a
Proxmox upgrade; `uninstall.sh` removes it.

## Task output

The orchestrator prints a freeze line and a JSON result array to the task log:

```
  freeze 111 virtio0: snapshot=5ms
  111 -> 201 pause=25ms freeze=25ms migrate=3129ms ready=3187ms
[
  {
    "target_vmid": 201,
    "source_vmid": 111,
    "name": "range2-GOAD-DC01",
    "ok": true,
    "elapsed_ms": 3187,
    "error": null,
    "timings": {
      "pause_ms": 25,
      "freeze_ms": 25,
      "migrate_ms": 3129,
      "ready_ms": 3187,
      "copy_ms": 0
    }
  }
]
```

`copy_ms` is the time spent moving disks on LVM onto their own volumes after the
clone (see Normalization). It is `0` on file storage, where the target keeps
its qcow2 overlay.

The exact timings are measured on the test host; they are not promises.
