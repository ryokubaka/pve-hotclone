#!/usr/bin/env bash
# Static security checks and hygiene for Python, shell, and Perl sources.
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

hc_step "hygiene: no CRLF in scripts or Python/Perl files"
python3 - <<'PY'
from pathlib import Path
import sys

root = Path(".")
bad = []
for pattern in ("*.sh", "scripts/**/*.sh", "scripts/**/*.pl", "scripts/**/*.py", "src/**/*.py", "tests/**/*.py", "perl/**/*.pm"):
    for p in sorted(root.glob(pattern)):
        if p.is_file() and b"\r\n" in p.read_bytes():
            bad.append(str(p))
if bad:
    print("CRLF line endings found in:", *bad, sep="\n  ", file=sys.stderr)
    sys.exit(1)
print("Line endings: ok")
PY

hc_step "hygiene: no subprocess shell=True"
if grep -rnE --include='*.py' 'shell\s*=\s*True' src/ scripts/; then
  echo "subprocess with shell=True is disallowed" >&2
  exit 1
fi

if hc_have ruff; then
  hc_step "ruff"
  ruff check src tests scripts
fi

if hc_have bandit; then
  hc_step "bandit"
  # Skip B404/B603 (subprocess import / list-argv invocation without shell=True),
  # since pve-hotclone intentionally invokes Proxmox CLI tools via list argv.
  bandit -r src scripts -ll --skip B404,B603
fi
