#!/usr/bin/env bash
# Python unit tests, bytecode compile check, and CLI smoke test.
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

hc_step "python compileall"
python3 -m compileall -q src tests scripts

hc_step "unittest"
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_*.py' -v

hc_step "cli version smoke"
ver="$(PYTHONPATH=src python3 -m hotclone version)"
printf 'hotclone version: %s\n' "$ver"
test -n "$ver"
