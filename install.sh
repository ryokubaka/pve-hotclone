#!/bin/sh
# install.sh - install pve-hotclone on a Proxmox VE 9.x node.
#
# Installs the Python CLI, the incoming-migration helper, the Perl API module,
# and registers the module under /nodes/{node}/hotclone. Idempotent: run it
# again (or repair.sh) after a Proxmox upgrade.

set -eu

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
PREFIX=/usr/local/lib/hotclone
PYDIR="$PREFIX/python"
BINDIR=/usr/local/bin
PERLDIR=/usr/share/perl5/PVE/API2
NODES_PM=/usr/share/perl5/PVE/API2/Nodes.pm

log() { printf 'hotclone: %s\n' "$*"; }
die() { printf 'hotclone: error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "install.sh must run as root"
[ -d /etc/pve ] || die "/etc/pve not found; is this a Proxmox VE node?"
command -v python3 >/dev/null 2>&1 || die "python3 not found"
command -v perl >/dev/null 2>&1 || die "perl not found"

VERSION=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$ROOT/src/hotclone/__init__.py")
[ -n "$VERSION" ] || die "could not read the package version"

log "installing pve-hotclone $VERSION"

install -d -m 0755 "$PREFIX" "$PYDIR" "$BINDIR" "$PERLDIR"

# Python package. No third-party dependencies; install the tree directly so
# the node does not need pip or a virtualenv.
rm -rf "$PYDIR/hotclone"
cp -a "$ROOT/src/hotclone" "$PYDIR/hotclone"
find "$PYDIR/hotclone" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$PYDIR/hotclone" -name '*.pyc' -delete
printf '%s\n' "$VERSION" > "$PREFIX/VERSION"

# CLI wrapper. Absolute PYTHONPATH so pvedaemon can invoke it from a worker.
cat > "$BINDIR/hotclone" <<'EOF'
#!/bin/sh
PYTHONPATH=/usr/local/lib/hotclone/python${PYTHONPATH:+:$PYTHONPATH}
export PYTHONPATH
exec python3 -m hotclone "$@"
EOF
chmod 0755 "$BINDIR/hotclone"

# Incoming-migration helper, invoked by the orchestrator.
install -m 0755 "$ROOT/scripts/hotclone-start-incoming.pl" "$PREFIX/start-incoming.pl"

# Proxmox API module.
install -m 0644 "$ROOT/perl/PVE/API2/HotClone.pm" "$PERLDIR/HotClone.pm"
python3 "$ROOT/scripts/patch-nodes.py" "$NODES_PM"

# Fail early on a broken module or patch.
perl -c "$PERLDIR/HotClone.pm" >/dev/null || die "HotClone.pm failed perl -c"
perl -c "$NODES_PM" >/dev/null || die "Nodes.pm failed perl -c after patching"

log "CLI:    $BINDIR/hotclone"
log "helper: $PREFIX/start-incoming.pl"
log "API:    /nodes/{node}/hotclone"

# pvedaemon and pveproxy load API handlers at startup.
if command -v systemctl >/dev/null 2>&1; then
    systemctl restart pvedaemon pveproxy || die "could not restart pvedaemon/pveproxy"
    log "restarted pvedaemon and pveproxy"
fi

log "done"
