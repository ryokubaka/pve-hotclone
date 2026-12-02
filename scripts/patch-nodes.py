#!/usr/bin/env python3
"""Register or unregister PVE::API2::HotClone in PVE::API2::Nodes.

Proxmox has no plugin hook for node-level API subclasses, so the module is
added to Nodes.pm. This script is idempotent and leaves marker comments so an
upgrade can be repaired and an uninstall can remove only our changes.

Usage: patch-nodes.py [--unpatch] [NODES_PM]
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

DEFAULT_NODES = Path("/usr/share/perl5/PVE/API2/Nodes.pm")
BACKUP_SUFFIX = ".hotclone.orig"

USE_BEGIN = "# BEGIN hotclone-use\n"
USE_END = "# END hotclone-use\n"
API_BEGIN = "# BEGIN hotclone-api\n"
API_END = "# END hotclone-api\n"

USE_BLOCK = (
    USE_BEGIN
    + "use PVE::API2::HotClone;\n"
    + USE_END
)

API_BLOCK = (
    API_BEGIN
    + "__PACKAGE__->register_method({\n"
    + '    subclass => "PVE::API2::HotClone",\n'
    + "    path => 'hotclone',\n"
    + "});\n"
    + API_END
)

USE_ANCHOR = "use PVE::API2::Hardware;\n"
USE_FALLBACK = "use PVE::API2::Qemu;\n"
INDEX_ANCHOR_RE = re.compile(r"__PACKAGE__->register_method\(\{\n    name => 'index',")


def remove_block(text: str, begin: str, end: str) -> str:
    while True:
        start = text.find(begin)
        if start < 0:
            return text
        stop = text.find(end, start)
        if stop < 0:
            raise SystemExit(f"unterminated marker block starting with {begin!r}")
        text = text[:start] + text[stop + len(end):]


def patch(text: str) -> str:
    if "use PVE::API2::HotClone;" not in text:
        if USE_ANCHOR in text:
            text = text.replace(USE_ANCHOR, USE_ANCHOR + USE_BLOCK, 1)
        elif USE_FALLBACK in text:
            text = text.replace(USE_FALLBACK, USE_BLOCK + USE_FALLBACK, 1)
        else:
            raise SystemExit("could not find an anchor for the use statement")

    if 'subclass => "PVE::API2::HotClone"' not in text:
        match = INDEX_ANCHOR_RE.search(text)
        if match:
            text = text[: match.start()] + API_BLOCK + text[match.start():]
        else:
            # Fallback: register before the first method registration.
            anchor = "__PACKAGE__->register_method({"
            index = text.find(anchor)
            if index < 0:
                raise SystemExit("could not find an anchor for the API subclass")
            text = text[:index] + API_BLOCK + text[index:]

    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unpatch", action="store_true", help="remove the hotclone registration")
    parser.add_argument("path", nargs="?", default=str(DEFAULT_NODES))
    args = parser.parse_args(argv)

    path = Path(args.path)
    if not path.is_file():
        print(f"error: {path} does not exist", file=sys.stderr)
        return 1

    original = path.read_text(encoding="utf-8")

    if args.unpatch:
        patched = remove_block(original, USE_BEGIN, USE_END)
        patched = remove_block(patched, API_BEGIN, API_END)
        if patched == original:
            print(f"{path}: hotclone registration not present")
            return 0
        _write(path, patched)
        print(f"{path}: removed hotclone registration")
        return 0

    if USE_BEGIN in original and API_BEGIN in original:
        print(f"{path}: hotclone registration already present")
        return 0

    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if not backup.exists():
        shutil.copy2(path, backup)

    patched = patch(original)
    _write(path, patched)
    print(f"{path}: registered hotclone API (backup: {backup})")
    return 0


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.hotclone.tmp")
    tmp.write_text(text, encoding="utf-8")
    shutil.copymode(path, tmp)
    tmp.replace(path)


if __name__ == "__main__":
    sys.exit(main())
