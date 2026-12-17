# Requirements

## Purpose

Clone a set of running Proxmox VMs into new running VMs without booting the
clones. The clone starts on the source's memory and disk state, then becomes
independent. This is the primitive LUX uses to deploy a range in seconds
instead of rebuilding it with Ansible.

`pve-hotclone` is a Proxmox add-on. It does not know about Ludus, LUX, GOAD, or
range configuration. It takes VMIDs and target overrides.

## Goals

- Start a clone from a running source without a guest boot.
- Clone a set atomically enough for Active Directory: the DC database and every
  member machine-account password come from the same source instant.
- Let the caller set the target VMID, name, description, pool, storage, and NIC
  bridge/VLAN/MAC before the clone starts.
- Keep the source pause short and measurable.
- Fail safely: resume every source and destroy every partial target.
- Work on the storage and Proxmox versions used by the test host.

## Non-goals for v0.1.0

- Cross-node clone.
- Live migration of the clone after it starts.
- Ceph-specific snapshot batching.
- EFI and TPM state disks.
- Automatic Ludus range creation or source management.
- LUX UI, source TTL, config hashing.
- Windows hostname changes inside the guest.
- Multi-cluster support.

## Functional requirements

### Clone

- The caller supplies a plan with one or more source/target pairs.
- All sources are paused before any target disk is frozen.
- Every qcow2 source disk is frozen at the barrier.
- Each target gets its own writable qcow2 overlay. The source continues on a
  new overlay backed by the frozen disk.
- Each target gets its own VM config, name, description, VMID, and NIC config.
- The target starts without a guest boot by receiving the source's migration
  stream.
- The source config is rewritten to the new overlay before the source resumes.
- The source resumes after the clone setup completes.
- The guest clock is set after resume through the QEMU guest agent.
- The operation returns per-target timings: pause, freeze, migration, and ready.

### Target overrides

The plan must support, per target:

- `source_vmid`, `target_vmid`
- `name`, `description`, `pool`
- `storage`
- `net`: model, bridge, VLAN tag, MAC
- `onboot`

If a target NIC is omitted, the source NIC is copied. A target NIC override is
required for a range clone: the clone must land on the target range's bridge and
VLAN before Ludus can reach it. `hotclone plan` generates fresh MAC addresses by
default; `--keep-macs` copies the source MACs.

### Safety

- Validate every VMID, storage name, bridge, and tag before any change.
- Refuse to clone if a target VMID already exists.
- Refuse to clone if the storage cannot snapshot.
- Refuse to clone if the source is not running.
- Refuse to clone if the source and target are not on the same node.
- On failure, resume every paused source and destroy every partial target.
- Rewrite the source config for any disk already frozen, even on failure.
- Never run a shell string. Use argument lists.
- Serialize concurrent clones and cleanups that share a source or target VMID.
  A second request waits, with a visible waiting status, and is never rejected
  for contention.

### Compatibility

- Proxmox VE 9.x.
- QEMU 11.x.
- `dir`, `cifs`, `nfs`, `lvmthin`, and `lvm` storage with qcow2 or raw disks
  (v0.2.0; v0.1.0 supported directory storage with qcow2 only).
- `hotclone check` reports the exact versions and supported backends.
- No QEMU patch. `install.sh` installs the incoming-migration helper; `repair.sh`
  re-registers the API module after a Proxmox upgrade.

### Interfaces

- CLI: `check`, `plan`, `clone`, `cleanup`, `queue`, `normalize`, `version`.
- Proxmox API: `POST /nodes/{node}/hotclone/clone`,
  `POST /nodes/{node}/hotclone/check`,
  `DELETE /nodes/{node}/hotclone/cleanup/{vmid}`,
  `GET /nodes/{node}/hotclone/queue`,
  `POST /nodes/{node}/hotclone/normalize/{vmid}`.
- Proxmox task integration: the API returns a task UPID and the task log
  contains per-target timings.
- Stable JSON output and exit codes.

## Acceptance criteria for v0.1.0

- `hotclone check` correctly identifies the test host's Proxmox/QEMU versions
  and qcow2/directory storage.
- `hotclone plan` produces a valid plan from a GOAD-Mini source set.
- `hotclone clone --mode baseline` clones and starts the set.
- `hotclone clone --mode instant` starts the set from the source's memory with
  no guest boot.
- The source and clone disks diverge independently.
- The cloned GOAD-Mini set can be reached by Ludus after `assign-ip` and
  `network`.
- A failed clone leaves every source running and no partial targets.
- The source pause is logged and bounded.
- `install.sh`, `check.sh`, `repair.sh`, and `uninstall.sh` work on a clean
  Proxmox 9 host.
