# API and plan format

## CLI

```
hotclone version
hotclone check [--json]
hotclone plan --source 111,112,113 --target 201,202,203 [--out plan.json]
               [--mode baseline|instant] [--storage local] [--node ludus]
               [--name-prefix PREFIX] [--name-suffix SUFFIX]
               [--bridge vmbr1002] [--tag 10] [--description TEXT]
               [--pool ludus-user2] [--keep-macs] [--json]
hotclone clone --plan plan.json [--mode baseline|instant] [--dry-run] [--json]
hotclone cleanup --vmid 201,202,203 [--force] [--json]
```

Exit codes:

- `0` success
- `2` invalid input or plan
- `3` host is not compatible
- `4` clone failed; sources resumed and partial targets removed
- `5` cleanup failed

## Plan format

```json
{
  "version": 1,
  "node": "ludus",
  "atomic": true,
  "mode": "instant",
  "storage": "local",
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
- `storage` must be a snapshot-capable backend.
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
POST   /nodes/{node}/hotclone/check
POST   /nodes/{node}/hotclone/clone
DELETE /nodes/{node}/hotclone/cleanup/{vmid}
```

`GET /nodes/{node}/hotclone` returns the plugin version, the helper path, and
whether instant mode is available.

`clone` accepts:

- `plan` (required): the plan JSON as a string.
- `mode` (optional): `baseline` or `instant`, overriding the plan.
- `dry_run` (optional): validate and print results without cloning.

`clone` and `cleanup` return a Proxmox task UPID. The task log contains the
orchestrator output and per-target timings.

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

`copy_ms` is reserved for a future background copy; `v0.1.0` does not copy disk
data in the background because the target uses a qcow2 overlay.

The exact timings are measured on the test host; they are not promises.
