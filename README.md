# pve-hotclone

Live clone of running Proxmox VMs.

`pve-hotclone` is a Proxmox VE add-on that starts a new VM from a running
source's memory and disk without booting it. It is the clone primitive behind
LUX's instant range deploy, but it knows nothing about Ludus or LUX: it clones
VMIDs on one Proxmox node.

## Status

`v0.2.0` adds a queue for concurrent deploys and live clones on CIFS, NFS,
LVM-thin, and thick LVM storage. `v0.1.0` was validated on a GOAD-Mini source.

- Target: Proxmox VE 9.x, QEMU 11.x.
- Storage: `dir`, `cifs`, `nfs`, `lvmthin`, and `lvm`, with qcow2 or raw disks.
- Scope: same-node clone of a set of running VMs.
- No QEMU patch: the clone uses QEMU live migration with
  `pause-before-switchover` plus external qcow2 snapshots.
- The first test source is a normally deployed GOAD-Mini range on a Ludus host.

The baseline `qm clone` path remains available for comparison and for hosts
where the incoming-migration helper is not installed.

## Why

A normal Proxmox clone copies a powered-off template, then the guest boots and
configuration runs. For a cyber range that is minutes per lab. A live clone
copies the running source's memory and disk with copy-on-write, so the clone is
already up, with its services running, seconds after the request.

The trade-off is explicit: a live clone does not save memory. Every warm source
stays running and holds its own RAM.

## How it works

1. The target VM config is written with qcow2 overlays backed by the source's
   current disks.
2. A small Perl helper starts the target with `statefile => 'unix'`, so QEMU
   listens for an incoming migration instead of booting the guest.
3. The source migrates its RAM and device state to the target with
   `pause-before-switchover`.
4. When every source in the set has reached `pre-switchover`, the orchestrator
   freezes each source disk with `blockdev-snapshot-sync`. The frozen disk
   becomes the target's backing file; the source continues on a new overlay.
5. The orchestrator continues the migrations, rewrites the source configs to
   the new overlays, and resumes both source and target.
6. The guest clock is set through the QEMU guest agent.

On the test host (2 GB RAM test VM, QEMU 11.0.0, Proxmox 9.2.3) the source pause
was about 25 ms, the disk freeze about 5 ms, and the complete clone was ready in
about 3 seconds. The four-VM GOAD-Mini set cloned in about 57 seconds; a
baseline `qm clone` of the same set took about 5m20s. The pre-copy migration time
grows with source RAM.

## Requirements

- Proxmox VE 9.x with QEMU 11.x.
- Root on the Proxmox node (the CLI uses `qm`, `pvesh`, and `qemu-img`).
- Source disks on `dir`, `cifs`, `nfs`, `lvmthin`, or `lvm` storage. Disks on
  LVM need a file storage for temporary overlays (`local` by default); see
  [architecture](docs/architecture.md#lvm-thin).
- The source VMs are running on the same node as the clones.
- qcow2 or raw VM disks. EFI and TPM state disks must be qcow2.

## Install

```bash
sudo ./install.sh
sudo hotclone check
```

`install.sh` installs the Python CLI, the incoming-migration helper, and the
Proxmox API module, then registers the module under
`/nodes/{node}/hotclone`. `repair.sh` re-applies the registration after a
Proxmox upgrade. `uninstall.sh` removes the plugin.

## CLI

```bash
hotclone version
hotclone check --json
hotclone plan --source 111,112,113 --target 201,202,203 --out plan.json
hotclone clone --plan plan.json --mode baseline
hotclone clone --plan plan.json --mode instant
hotclone cleanup --vmid 201,202,203
hotclone queue
hotclone normalize
```

Concurrent clones and cleanups that share a source or target VMID wait for
each other in arrival order; none is rejected for contention. `hotclone queue`
shows who is running and who is waiting. See [docs/api.md](docs/api.md).

`hotclone plan` reads the source VM configs and writes a clone plan. The plan
is JSON and can be edited before cloning: target VMIDs, names, descriptions,
pools, and per-NIC bridge/VLAN/MAC overrides. By default the planner generates
fresh MAC addresses for the target NICs; use `--keep-macs` to copy the source
MACs.

## Docs

- [Requirements](docs/requirements.md)
- [Architecture](docs/architecture.md)
- [API and plan format](docs/api.md)
- [Test plan](docs/test-plan.md)
- [v0.1.0 scope](docs/v0.1.0.md)

## Credits

Inspired by [Rogue Labs' write-up on Proxmox Instant Clone](https://go.roguelabs.io/post/proxmox-instant-clone).

## License

Apache-2.0.
