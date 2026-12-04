#!/usr/bin/env bash
# Validate CHANGELOG.md format, version alignment, and PR changelog requirement.
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

base="$(hc_diff_base)"
hc_step "check-changelog"
if [[ -n "$base" ]]; then
  HC_CI_DIFF_BASE="$base" python3 scripts/check-changelog.py
else
  python3 scripts/check-changelog.py
fi
