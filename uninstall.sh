#!/bin/sh
# uninstall.sh - remove pve-hotclone from this node.
#
# Removes the CLI, helper, API module and the registration in Nodes.pm. VM
# configs and disk overlays are left untouched. Refuses while a clone on LVM
# still waits for 'hotclone normalize'.

set -eu

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
PREFIX=/usr/local/lib/hotclone
BINDIR=/usr/local/bin
PERLDIR=/usr/share/perl5/PVE/API2
NODES_PM=/usr/share/perl5/PVE/API2/Nodes.pm

log() { printf 'hotclone: %s\n' "$*"; }
die() { printf 'hotclone: error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "uninstall.sh must run as root"

for state in /var/lib/hotclone/normalize/*.json; do
    [ -e "$state" ] || continue
    die "clone $(basename "$state" .json) is still on temporary overlays; run 'hotclone normalize' first"
done

log "removing pve-hotclone"

rm -f "$BINDIR/hotclone"
rm -rf "$PREFIX"
rm -f "$PERLDIR/HotClone.pm"

if [ -f "$NODES_PM" ]; then
    python3 "$ROOT/scripts/patch-nodes.py" --unpatch "$NODES_PM"
    perl -c "$NODES_PM" >/dev/null || die "Nodes.pm failed perl -c after unpatching"
fi

if command -v systemctl >/dev/null 2>&1; then
    systemctl restart pvedaemon pveproxy || die "could not restart pvedaemon/pveproxy"
    log "restarted pvedaemon and pveproxy"
fi

log "done"
