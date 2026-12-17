# Architecture

## Components

```
CLI / Proxmox API
        │
        ▼
hotclone orchestrator (Python)
        │
        ├─ plan validation and target overrides
        ├─ QMP client (migration, external snapshots)
        ├─ QGA client (guest clock)
        ├─ incoming-migration helper (Perl)
        ├─ source config rewrite
        └─ cleanup and rollback
        │
        ▼
Proxmox host
        ├─ QEMU 11 live migration
        ├─ PVE::API2::HotClone (API surface)
        └─ qm / pvesh / qemu-img (baseline and inspection)
```

The CLI and the Proxmox API module are thin. The orchestrator owns the
transaction. No QEMU patch is required: the clone is built from standard QEMU
migration and external qcow2 snapshots.

## Live-clone sequence

The clone is built from two primitives:

1. **RAM and device state**: a QEMU live migration with
   `pause-before-switchover`. The source pre-copies memory while it runs, then
   pauses for the final switchover.
2. **Disk freeze**: an external qcow2 snapshot via QMP
   `blockdev-snapshot-sync` on the source's format node (qcow2 or raw). The
   active disk is frozen and becomes the target's backing file; the source
   continues on a new qcow2 overlay. The overlay is created before the
   migration starts and opened with `mode=existing`, so the pause only opens a
   file and switches the block graph.

The target is started by `scripts/hotclone-start-incoming.pl`, which calls
`PVE::QemuServer::vm_start` with `statefile => 'unix'` and `type => 'secure'`.
QEMU listens on `/run/qemu-server/<target>.migrate` instead of booting a guest.

The orchestrator:

1. validates the plan and writes a target config whose disks are overlays
   backed by the source's current disks;
2. starts every target in incoming mode;
3. starts every source migration with `pause-before-switchover`;
4. waits until **every** source in the set has reached `pre-switchover`;
5. freezes every source disk with `blockdev-snapshot-sync`;
6. continues every migration and waits for completion;
7. rewrites each source config to its new overlay;
8. resumes the sources and targets;
9. sets the target guest clock through the QGA socket.

Freezing all disks only after every source is paused is the atomicity barrier.
It prevents one source from continuing to write while another source's disk is
being frozen. Sources reach `pre-switchover` at slightly different times; the
barrier bounds the skew to that interval.

## Disk handling

- The target disk is a qcow2 overlay whose backing file is the source's frozen
  disk. The frozen disk may be qcow2 or raw; EFI and TPM state disks must be
  qcow2 because they are not ordinary QEMU block devices.
- The source is rewritten to a new overlay whose backing file is the frozen
  disk. Source and target then diverge independently.
- The source config rewrite is a line edit that preserves comments, `[PENDING]`
  entries, and keys hotclone does not understand.
- The source config is rewritten after `migrate-continue`, outside the guest's
  paused window.
- Non-volume disk entries such as `ide2: none,media=cdrom` are preserved in the
  target config.
- Source disks may be qcow2 or raw on any supported storage. EFI and TPM state
  disks must be qcow2.

Storage specifics live in a backend per Proxmox storage type
(`hotclone.storage.BACKENDS`). A backend says whether a storage can be used,
where overlay files go, and how their volume IDs are written. The orchestrator
asks the backend and does not assume directory storage. Each disk is marked
frozen as soon as its snapshot succeeds, so a failure part-way through the
freeze still rewrites the source config for the disks already moved.

| Storage type | Backend | Overlays |
|---|---|---|
| `dir` | `DirBackend` | `<path>/<images dir>/<vmid>/` |
| `cifs`, `nfs` | `NetworkFileBackend` | `<path or /mnt/pve/<storage>>/<images dir>/<vmid>/` |
| `lvmthin` | `LvmThinBackend` | scratch file storage, then normalized onto thin LVs |
| `lvm` | `LvmBackend` | scratch file storage, then copied onto new thick LVs |

A storage must include VM disk images in its content.

The images directory is `images` unless the storage sets `content-dirs`
(for example `images=vms`), as in Proxmox. Before creating an overlay, the
clone checks that `pvesm path` resolves the overlay's volume ID to the same
file and stops if it does not. An absolute `content-dirs` images value, or one
with `..` or a backslash, makes the storage unusable for live clones.

On CIFS and NFS, QEMU's image locks become SMB or NFS byte-range locks. The
source and every target open the frozen image read-only with shared locks,
which Samba and most NAS servers accept. If a server rejects them (`Failed to
get shared "write" lock` or `ENOLCK`), mount the share with `nobrl` (CIFS
`options nobrl` in `storage.cfg`). Reads that miss an overlay go to the frozen
image over the network, and each clone adds one layer to the source's chain, so
long chains on network storage read more slowly.

## Target identity

The orchestrator rewrites:

- VMID
- Proxmox name
- description (Ludus stores `ansible_groups` there)
- pool and tags
- NIC bridge, VLAN tag, and MAC
- SMBIOS UUID and VM generation ID

The guest hostname and IP are not changed by the plugin. Ludus owns those. The
clone starts with the source's IP; the target range's `assign-ip` step sets the
real IP. The guest agent works over virtio-serial, so it is reachable even before
the NIC is on the target network.

## Clock

After resume, the orchestrator connects to the target's QEMU guest agent socket
(`/var/run/qemu-server/<vmid>.qga`) and calls `guest-set-time`. A clone with a
stale clock is not ready: Windows domain logins fail when clocks differ by more
than five minutes. Some Linux guests lack `/sbin/hwclock`; the agent still sets
the system clock, so that error is treated as benign.

## Concurrent jobs

Two deploys can arrive at the same time, from the same or different sources.
Each clone, cleanup, or normalize is a job that holds an exclusive `flock` lock
on every VMID it touches until it finishes:

- a source has one QMP connection and one migration at a time, and its config
  is rewritten at the freeze;
- a target VMID is created, started, or destroyed by one job at a time.

A job that needs a busy VMID waits instead of failing. Waiters are served in
arrival order among jobs that share a VMID, so a large set cannot be starved by
a stream of small ones. Locks are taken in ascending VMID order, so overlapping
sets cannot deadlock. The host checks run after the locks are taken, so the
target-VMID-free and source-running checks cannot race another job.

Config writes also hold Proxmox's own per-VM config lock
(`/var/lock/qemu-server/lock-<vmid>.conf`) for the duration of the write only,
because `vm_start` takes the same lock.

A small job registry in `/run/hotclone/jobs` records each job's state and
blockers for `hotclone queue` and `GET /nodes/{node}/hotclone/queue`. Entries
from dead processes are dropped when the registry is read.

## LVM-thin

A block storage cannot hold the qcow2 overlays the freeze needs, and the
target's native volume cannot exist before the freeze. A disk on `lvmthin` or
`lvm` is therefore cloned in two phases.

1. Freeze. Both overlays go to a scratch file storage (`scratch_storage`, else
   the plan storage if it holds files, else `local`), backed by the source LV.
   The freeze is the same as on directory storage.
2. Normalize, after the clone, while both VMs run (`hotclone.normalize`):
   - Target: create `vm-<target>-disk-<n>` as a thin snapshot of the frozen
     source LV (`lvcreate --snapshot --setactivationskip n --activate y`),
     `blockdev-add` it as a raw node, and `blockdev-mirror` the target overlay
     onto it with `sync=top` and `copy-mode=write-blocking`. Only the target's
     own writes are copied. The mirror `replaces` the overlay under Proxmox's
     throttle node, so I/O limits stay. Then the target config points at the
     LV, the orphaned overlay node is deleted, and the overlay file is removed.
   - Source, only after its target no longer reads the frozen LV: an active
     `block-commit` of the source overlay into the original LV, then the
     original config entry is restored.

The end state has no backing chains and no scratch files: the source config is
what it was, and the target has an ordinary thin LV that Proxmox can snapshot,
migrate, and destroy. A stopped VM is normalized offline with `qemu-img rebase
-u` and `qemu-img commit`.

Each step checks the VM config and QEMU's block jobs before acting, and adopts a
job left by an interrupted run, so `hotclone normalize` can be repeated. The
work is recorded in `/var/lib/hotclone/normalize/<target>.json` until it is
done. A normalization failure does not fail the clone: both VMs keep running on
their overlays, which stay valid, and the clone result has a warning.

A clone is refused when the thin pool is over 90% full for data or metadata.
The mirror writes into the pool while the guests run.

### Thick LVM

Thick LVs have no cheap snapshot, so on `lvm` the target's LV is newly
allocated (`lvcreate --size`) and the mirror uses `sync=full`: the whole disk is
copied, as `qm clone --full` does, but after the clone and while both VMs run.
The clone is ready as fast as on file storage; the copy costs a full disk of
space and I/O per target. Until it finishes, the source LV stays frozen and the
source writes to its scratch overlay. The task log reports the copy's progress
every 10 seconds, and `copy_ms` in the clone timings is its duration.

LVM rounds an LV up to a whole extent, so the new LV can be a little larger than
the source disk. The mirror target is limited to the source's size, and the
guest sees the extra space only after a restart, as with any disk Proxmox
allocates on LVM. A clone is refused when the volume group cannot hold every new
LV. A block job is cancelled only when it makes no progress for 10 minutes.
Offline, the target's chain is written onto the new LV with `qemu-img convert`.

## Failure handling

If any step fails, the orchestrator:

- cancels any migration that has not completed;
- rewrites any source config whose disk was already frozen;
- resumes every paused source;
- stops and destroys every partial target;
- normalizes the source back onto its LVM volumes when its LVM disk was already
  frozen.

The source's active block node changes at the freeze. The config rewrite is
therefore required even when the clone fails, or a later source restart would
fall back to the frozen backing file.

## Security

- The CLI runs as root on the Proxmox node.
- The Proxmox API module uses the caller's Proxmox permissions.
- Every VMID, storage, bridge, tag, and name is validated before use.
- No shell strings; argument lists only.
- The orchestrator never prints secrets.

## What this does not do

- It does not create a Ludus range.
- It does not set the target guest IP or hostname.
- It does not configure the range router or firewall.
- It does not manage warm sources or decide when to rebuild them.

Those belong to LUX and Ludus. The plugin only clones VMIDs.
