#!/bin/sh
# check.sh - verify a pve-hotclone installation on this node.
#
# Checks the CLI, the incoming-migration helper, the Perl API module and its
# registration in PVE::API2::Nodes, then asks the API for the plugin status.

set -u

PREFIX=/usr/local/lib/hotclone
BINDIR=/usr/local/bin
PERLDIR=/usr/share/perl5/PVE/API2
NODES_PM=/usr/share/perl5/PVE/API2/Nodes.pm

fail=0
ok() { printf 'ok:   %s\n' "$*"; }
bad() { printf 'FAIL: %s\n' "$*"; fail=1; }

[ -x "$BINDIR/hotclone" ] && ok "CLI $BINDIR/hotclone" || bad "CLI missing or not executable"
[ -x "$PREFIX/start-incoming.pl" ] && ok "helper $PREFIX/start-incoming.pl" || bad "incoming-migration helper missing"
[ -f "$PERLDIR/HotClone.pm" ] && ok "API module $PERLDIR/HotClone.pm" || bad "API module missing"

if grep -q 'use PVE::API2::HotClone;' "$NODES_PM" 2>/dev/null &&
   grep -q 'subclass => "PVE::API2::HotClone"' "$NODES_PM" 2>/dev/null; then
    ok "API module registered in $NODES_PM"
else
    bad "API module not registered in $NODES_PM (run repair.sh)"
fi

if perl -MPVE::API2::HotClone -e1 2>/dev/null; then
    ok "PVE::API2::HotClone loads"
else
    bad "PVE::API2::HotClone does not load"
fi

if [ -x "$BINDIR/hotclone" ]; then
    printf '\nhost check:\n'
    "$BINDIR/hotclone" check || fail=1
fi

NODE=$(hostname 2>/dev/null || echo "")
if [ -n "$NODE" ] && command -v pvesh >/dev/null 2>&1; then
    printf '\nAPI check:\n'
    if pvesh get "/nodes/$NODE/hotclone" --output-format json >/tmp/hotclone-api-check.$$ 2>/tmp/hotclone-api-check.err.$$; then
        cat /tmp/hotclone-api-check.$$
        printf '\n'
        ok "API /nodes/$NODE/hotclone responds"
    else
        cat /tmp/hotclone-api-check.err.$$ >&2
        bad "API /nodes/$NODE/hotclone did not respond"
    fi
    rm -f /tmp/hotclone-api-check.$$ /tmp/hotclone-api-check.err.$$
fi

if [ "$fail" -ne 0 ]; then
    printf '\nhotclone check found problems\n' >&2
    exit 1
fi
printf '\nhotclone installation looks healthy\n'
exit 0
