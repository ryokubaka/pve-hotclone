#!/bin/sh
# repair.sh - reinstall pve-hotclone after a Proxmox upgrade.
#
# Proxmox package upgrades replace /usr/share/perl5/PVE/API2/Nodes.pm, which
# drops the hotclone registration. This is a thin wrapper around install.sh;
# it also refreshes the Perl module and helper.

set -eu

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec "$ROOT/install.sh" "$@"
