# Test plan

## Current test host

- Proxmox VE 9.2.3, kernel 7.0.12-1-pve.
- QEMU 11.0.0 (pve-qemu-kvm 11.0.0-4).
- Node `ludus`.
- Storage `local`, type `dir`, ext4, qcow2 VM disks.
- Running GOAD range `updawg-GOAD-HNUEHK-*` (router, DC01, DC02, DC03, SRV02)
  with qcow2 disks and `vmbr1001`/VLAN 10 networking.

The first source will be a normally deployed GOAD-Mini range owned by a Ludus
user named `hotclone`.

## Phase 1: primitive validation

The live-clone primitive is validated on throwaway VMs on the real host, not in
a nested Proxmox. No QEMU patch is required.

- Verify the incoming-migration helper starts a target that waits for migration
  instead of booting a guest.
- Verify `pause-before-switchover` reaches `pre-switchover` and holds the source.
- Verify `blockdev-snapshot-sync` on the qcow2 child node creates a plain-file
  backing chain.
- Verify `migrate-continue` completes and both source and target resume.
- Verify source and target disks diverge independently.
- Verify the source config rewrite survives a source restart.
- Verify clock sync through the guest agent.
- Verify failure rollback.

Measured on the test host: 25 ms pause, 5 ms disk freeze, about 3 seconds total
for a 2 GB test VM.

## Phase 2: GOAD-Mini source

1. Create the `hotclone` Ludus user.
2. Deploy GOAD-Mini normally and leave it running.
3. Record:
   - VMIDs, node, storage, disk formats
   - TPM/EFI/cloud-init presence
   - NIC bridges, VLAN tags, MACs
   - guest-agent status, AD domain, IP plan, router VM
   - Ludus, Proxmox, and QEMU versions
4. Do not put the source range into testing mode.

## Phase 3: clone the set

1. Run `hotclone plan` against the GOAD-Mini source VMIDs.
2. Edit the plan: target VMIDs, names, descriptions, target bridge/VLAN, and
   MAC addresses.
3. Run `hotclone clone --mode baseline` first to validate orchestration.
4. Run `hotclone clone --mode instant`.
5. Verify:
   - all targets are running
   - AD login works
   - DNS resolves
   - the clock is correct
   - the source is still running and healthy
   - the source and target disks are independent

## Phase 4: Ludus network pass

1. Create the target Ludus range.
2. Set the same GOAD-Mini config with the target range ID.
3. Reboot Linux clones once so their guest MAC matches the clone plan; Ludus'
   Linux `assign-ip` matches interfaces by that MAC.
4. Set AD DNS in the range config: the DC uses itself (`127.0.0.1`) and domain
   members use the DC. The default router DNS does not resolve AD SRV records.
5. Run only `network,assign-ip,dns-rewrites`.
6. Verify the target IP plan, router, firewall, and AD login.

This is the deployment methodology test: the plugin supplies the configured
VMs, Ludus supplies the per-range network identity.

## Phase 5: measurements

Record, per target and for the set:

- source pause
- disk freeze
- migration
- ready
- network configuration
- AD login

Compare with a normal GOAD-Mini deploy.

## Phase 6: failure injection

- Unsupported storage.
- Target VMID collision.
- Source not running.
- Missing incoming-migration helper.
- Clone process death before and after the disk freeze.
- Pause timeout.
- Proxmox upgrade then `hotclone check` / `hotclone repair`.

Every failure must leave the source running and no partial targets. If a source
disk was frozen, the source config must point at its new overlay.

Tested on the GOAD-Mini host: a five-target instant plan with a file placed at
the fifth target's image directory (`/var/lib/vz/images/315`) makes preparation
fail after the first four targets are prepared. The rollback removed all four
partial targets, left the `hcclone` pool unchanged, and left every source
running.

## Phase 7: API and installation

- Run `install.sh` on a clean Proxmox 9 host.
- Run `check.sh` and confirm the CLI, helper, Perl module, Nodes.pm
  registration, and `/nodes/{node}/hotclone` endpoint.
- Run a dry-run clone through `pvesh` and confirm the task log.
- Run an instant clone through the API and confirm the task UPID and timings.
- Run `uninstall.sh` and confirm the Nodes.pm registration is removed.

## Phase 8: concurrency

Five to ten simultaneous clones from one source. Measure pause serialization
and decide whether per-source queuing is required.
