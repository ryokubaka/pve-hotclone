# Changelog

All notable changes to `pve-hotclone` are documented in this file.

Each bullet uses a single tag:

- **[Add]** — New capability
- **[Fix]** — Bug or wrong behavior
- **[Improve]** — Polish or refactor without a new feature
- **[Perf]** — Performance improvement
- **[Security]** — Security fix
- **[Docs]** — Documentation improvement
- **[Remove]** — Removed capability
- **[Breaking]** — Breaking change

## [0.2.0] - 2026-12-16

- [Security] **VM config temp files** — config writes create their temporary file owner-only, exclusively, and without following symlinks, and set its owner and final mode before writing. Previously it was created with the default umask (usually world-readable) and tightened only afterwards. New configs still get Proxmox's `root:www-data` `0640`, which pveproxy needs to read them. Resolves CodeQL alert `py/overly-permissive-file`.
- [Add] **Concurrent deploy queue** — clones and cleanups that share a source or target VMID now wait for each other in arrival order instead of failing or colliding on QMP, migration state, and VM configs. Jobs that share no VMID still run at the same time. A waiting job prints what it is waiting for to the task log.
- [Add] **Job queue view** — `hotclone queue` and `GET /nodes/{node}/hotclone/queue` list running and waiting jobs with their owner, Proxmox task, VMIDs, and blockers. The API passes the caller and task UPID to the CLI with `--owner` and `--task`.
- [Add] **Opt-in lock timeout** — `--lock-timeout SECONDS` on `clone` and `cleanup` gives up after waiting that long (exit code 6). By default a job waits until the conflicting jobs finish.
- [Add] **CIFS and NFS storage** — the live clone runs on `cifs` and `nfs` storages whose content includes VM disk images, the same way as on directory storage. Overlays go under the storage's mount (`/mnt/pve/<storage>` unless `path` is set), and the source, target, and plan storages can be any mix of `dir`, `cifs`, and `nfs`.
- [Add] **LVM-thin storage** — the live clone runs on `lvmthin` storage. The freeze puts the overlays on a scratch file storage (`--scratch-storage`, else the plan storage if it holds files, else `local`). After the clone, while both VMs run, the target gets its own thin LV (a thin snapshot of the frozen source LV) and `blockdev-mirror` moves its writes onto it; then an active `block-commit` puts the source back on its original LV. Neither VM keeps a backing chain. A stopped VM is moved offline with `qemu-img`. A clone into a pool over 90% full (data or metadata) is refused.
- [Add] **Thick LVM storage** — the live clone runs on `lvm` storage. The freeze is the same as on LVM-thin. Normalization then allocates a new LV for each target disk and copies the whole disk onto it with `blockdev-mirror` `sync=full` while both VMs run, as `qm clone --full` would, and reports progress to the task log; the time is `copy_ms` in the clone timings. A clone whose copies would not fit in the volume group is refused. A block job is cancelled only when it makes no progress for 10 minutes, so long copies are not cut off.
- [Add] **Normalize command** — `hotclone normalize [--vmid ...]` and `POST /nodes/{node}/hotclone/normalize/{vmid}` finish a normalization that failed or was interrupted. Each step checks the VM config and QEMU's block jobs first, so it can be repeated. `hotclone check` lists clones still on scratch overlays, and a clone whose normalization fails still succeeds with a warning in its result (exit code 7 from `normalize`).
- [Add] **Raw source disks** — the live clone accepts raw as well as qcow2 source disks. The target overlay and the source's new overlay are qcow2 files backed by the raw image. EFI and TPM state disks still need qcow2.
- [Fix] **Storage `content-dirs`** — overlays on `dir`, CIFS and NFS storages go in the storage's `content-dirs` images directory (for example `vms`) instead of always `images`, so Proxmox finds them. Before this, a CIFS scratch storage with `content-dirs images=vms` failed with "volume ... does not exist" and left a stray `images` directory. The clone checks each overlay path against `pvesm path` before creating it. Rollback removes overlay directories it created. Unsafe `content-dirs` values (absolute, `..`, backslash) are reported by `hotclone check`.
- [Fix] **Race-free host checks** — the target-VMID-free and source-running checks now run inside the job lock, so two deploys can no longer both pass them and then collide.
- [Fix] **Proxmox config lock** — target config creation and the source config rewrite hold Proxmox's per-VM config lock, so they no longer interleave with `qm set` and other Proxmox config writes.
- [Fix] **Partial freeze rollback** — if the freeze fails after some of a source's disks were snapshotted, rollback now rewrites the source config for those disks, so a later restart does not fall back to the frozen image. Pre-created overlays that were not used are deleted.
- [Fix] **Source disk storage check** — instant clones now check the storages that hold the source disks, not only the target storage, and report why a storage cannot be used.
- [Improve] **Storage backend interface** — where overlay files go and how their volume IDs are written now comes from a per-storage-type backend (`hotclone.storage`), so new storage types do not touch the orchestrator. `hotclone check` shows why each unsupported storage is unsupported.
- [Improve] **Uninstall guard** — `uninstall.sh` refuses to run while a clone on LVM still waits for `hotclone normalize`.
- [Improve] **In-progress release in the changelog check** — an undated newest release that is newer than the package version is accepted while the release is being built, and the release workflow publishes nothing for it, so merging part of a release does not tag it early.
- [Perf] **Shorter freeze** — the source overlays are created before the migration starts, and the freeze opens them with `blockdev-snapshot-sync` `mode=existing`, so the pause no longer includes creating image files. This matters most on network storage.
- [Docs] **Storage support** — the README, requirements, architecture, and API docs describe the v0.2.0 storages and disk formats instead of v0.1.0's directory-and-qcow2-only support, and the test plan adds concurrency and storage phases.

## [0.1.0] - 2026-12-02

- [Add] **Host check** — `hotclone check` reports Proxmox/QEMU versions, storage backends, running VMs, and whether the live-clone path is available.
- [Add] **Clone plan** — `hotclone plan` reads source VM configs and writes a JSON plan with target VMIDs, names, descriptions, and per-NIC bridge/VLAN/MAC overrides. Fresh target MACs are generated by default. A target Proxmox pool can be set with `--pool`; the pool must exist.
- [Add] **Baseline clone** — `hotclone clone --mode baseline` clones a set with `qm clone` and starts it, so orchestration and cleanup can be tested independently of the live-clone path.
- [Add] **Instant clone** — `hotclone clone --mode instant` uses QEMU live migration with `pause-before-switchover` and external qcow2 snapshots. No QEMU patch is required.
- [Add] **Incoming-migration helper** — `scripts/hotclone-start-incoming.pl` starts a target with `statefile => 'unix'` so it waits for the source's migration stream instead of booting.
- [Add] **Atomic set barrier** — all sources reach `pre-switchover` before any disk is frozen; source configs are rewritten to their new overlays after `migrate-continue`.
- [Add] **Cleanup** — `hotclone cleanup` stops and destroys target VMIDs.
- [Add] **Proxmox API** — `PVE::API2::HotClone` exposes check, clone, and cleanup under `/nodes/{node}/hotclone` and returns a task UPID.
- [Add] **Install/repair/uninstall** — host scripts install the CLI, helper, and API module, register the module in `PVE::API2::Nodes`, and re-apply the registration after a Proxmox upgrade.
- [Add] **Guest clock sync** — after resume, the target clock is set through the QEMU guest agent socket.
- [Fix] **Source config rewrite** — line-based edit preserves comments and `[PENDING]` entries.
- [Fix] **Non-volume disks** — target configs preserve entries such as `ide2: none,media=cdrom`.
- [Fix] **VM descriptions** — descriptions are decoded when read and written as Proxmox comment lines, so cloned VMs keep the range group tags that Ludus' dynamic inventory uses.
