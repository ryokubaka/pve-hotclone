#!/usr/bin/env bash
# Build release artifacts (Python wheel/sdist + SHA256SUMS.txt) into dist/.
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

rm -rf dist build
mkdir -p dist

hc_step "build python sdist and wheel"
python3 -m build --outdir dist

hc_step "generate SHA256SUMS.txt"
(
  cd dist || exit 1
  sha256sum -- * > SHA256SUMS.txt
)
cat dist/SHA256SUMS.txt
