#!/usr/bin/env python3
"""Lint CHANGELOG.md and keep package versions aligned.

Checks:
- Every release header is `## [X.Y.Z] - YYYY-MM-DD` (newest first) or `## Unreleased`.
- Every bullet starts with a single known tag (`- [Tag] **Title** — ...`).
- Newest versioned release enforces documented tag order, unique titles, and no
  bullets copied from older releases.
- `pyproject.toml` (`version`) and `src/hotclone/__init__.py` (`__version__`)
  match the newest versioned release in `CHANGELOG.md`.
- An undated newest release that is newer than the package version is a release
  in progress: it needs no date yet, and the package versions must match the
  newest dated release instead. Dating it and bumping the versions finishes it.
- When `HC_CI_DIFF_BASE` is set (PRs), any product code edit must also add a
  tagged bullet to `CHANGELOG.md`.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

TAGS = ["Breaking", "Security", "Add", "Fix", "Improve", "Perf", "Remove", "Docs"]
TAG_ORDER = {tag: i for i, tag in enumerate(TAGS)}
RELEASE_RE = re.compile(r"^## \[(\d+\.\d+\.\d+)\](?: [-—] (\d{4}-\d{2}-\d{2}))?\s*$")
UNRELEASED_RE = re.compile(r"^## Unreleased\s*$")
BULLET_RE = re.compile(r"^- \[(\w+)\] (?:\*\*(.+?)\*\*)?")
ALL_TAGS_RE = re.compile(r"\[(\w+)\]")


def semver(version: str) -> tuple[int, int, int]:
    parts = [int(p) for p in version.split(".")]
    return (parts[0], parts[1], parts[2])


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    changelog_path = root / "CHANGELOG.md"
    if not changelog_path.is_file():
        print("Changelog: CHANGELOG.md not found", file=sys.stderr)
        return 1

    problems: list[str] = []
    releases: list[dict] = []
    unreleased: dict | None = None
    current: dict | None = None

    for idx, line in enumerate(read_text(changelog_path).split("\n"), start=1):
        m = RELEASE_RE.match(line)
        if m:
            current = {
                "version": m.group(1),
                "date": m.group(2),
                "line": idx,
                "bullets": [],
            }
            releases.append(current)
            continue
        if UNRELEASED_RE.match(line):
            unreleased = {"version": "", "line": idx, "bullets": []}
            current = unreleased
            continue
        if line.startswith("## "):
            problems.append(
                f"CHANGELOG.md:{idx}: header must be '## [X.Y.Z] - YYYY-MM-DD' or '## Unreleased'"
            )
            current = None
            continue
        if current is not None and line.startswith("- "):
            current["bullets"].append({"text": line, "line": idx})

    if not releases:
        problems.append("CHANGELOG.md: no versioned release headers found")

    pyproject_text = read_text(root / "pyproject.toml")
    m_py = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject_text)
    init_text = read_text(root / "src" / "hotclone" / "__init__.py")
    m_init = re.search(r'(?m)^__version__\s*=\s*"([^"]+)"', init_text)
    versions = {
        "pyproject.toml": m_py.group(1) if m_py else None,
        "src/hotclone/__init__.py": m_init.group(1) if m_init else None,
    }
    package_version = versions["pyproject.toml"]
    in_progress = bool(
        len(releases) > 1
        and not releases[0]["date"]
        and package_version
        and re.fullmatch(r"\d+\.\d+\.\d+", package_version)
        and semver(releases[0]["version"]) > semver(package_version)
    )

    seen_versions: set[str] = set()
    for index, release in enumerate(releases):
        ver = release["version"]
        if ver in seen_versions:
            problems.append(f"CHANGELOG.md:{release['line']}: {ver} appears twice")
        seen_versions.add(ver)
        if index + 1 < len(releases):
            nxt = releases[index + 1]["version"]
            if semver(ver) <= semver(nxt):
                problems.append(
                    f"CHANGELOG.md:{release['line']}: {ver} must be newer than {nxt} (newest first)"
                )
        if not release["date"] and not (index == 0 and in_progress):
            problems.append(f"CHANGELOG.md:{release['line']}: {ver} is missing YYYY-MM-DD date")

        strict = index == 0
        titles: dict[str, int] = {}
        texts: set[str] = set()
        last_tag = -1
        for bullet in release["bullets"]:
            at = f"CHANGELOG.md:{bullet['line']}"
            text = bullet["text"]
            m = BULLET_RE.match(text)
            if not m or (strict and not m.group(2)):
                fmt = '"- [Tag] **Title**"' if strict else '"- [Tag]"'
                problems.append(f"{at}: bullet must start with {fmt}")
                continue
            tag, title = m.group(1), m.group(2)
            if tag not in TAG_ORDER:
                problems.append(f"{at}: unknown tag [{tag}] (use {', '.join(TAGS)})")
            found_tags = [t for t in ALL_TAGS_RE.findall(text) if t in TAG_ORDER]
            if len(found_tags) > 1:
                problems.append(f"{at}: more than one tag")
            if text in texts:
                problems.append(f"{at}: repeats an earlier bullet in {ver}")
            texts.add(text)
            if not strict:
                continue
            order = TAG_ORDER.get(tag, -1)
            if order >= 0 and order < last_tag:
                problems.append(
                    f"{at}: [{tag}] comes after [{TAGS[last_tag]}]; order is {', '.join(TAGS)}"
                )
            if order >= 0:
                last_tag = max(last_tag, order)
            if title:
                key = title.lower()
                if key in titles:
                    problems.append(f'{at}: title "{title}" already used on line {titles[key]}')
                titles[key] = bullet["line"]

    if releases:
        newest = releases[0]
        older = {b["text"] for r in releases[1:] for b in r["bullets"]}
        for bullet in newest["bullets"]:
            if bullet["text"] in older:
                problems.append(f"CHANGELOG.md:{bullet['line']}: copied from an older release")

        expected = releases[1]["version"] if in_progress else newest["version"]
        for where, found in versions.items():
            if found != expected:
                problems.append(
                    f"{where}: version {found or '(missing)'} does not match CHANGELOG {expected}"
                )

    if unreleased is not None:
        for bullet in unreleased["bullets"]:
            at = f"CHANGELOG.md:{bullet['line']}"
            text = bullet["text"]
            m = BULLET_RE.match(text)
            if not m or not m.group(2):
                problems.append(f'{at}: bullet must start with "- [Tag] **Title**"')
            elif m.group(1) not in TAG_ORDER:
                problems.append(f"{at}: unknown tag [{m.group(1)}] (use {', '.join(TAGS)})")
            found_tags = [t for t in ALL_TAGS_RE.findall(text) if t in TAG_ORDER]
            if len(found_tags) > 1:
                problems.append(f"{at}: more than one tag")

    diff_base = os.environ.get("HC_CI_DIFF_BASE", "").strip()
    if diff_base:
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", diff_base):
            problems.append("HC_CI_DIFF_BASE is not a valid commit sha")
        else:
            changed = subprocess.check_output(
                ["git", "-C", str(root), "diff", "--name-only", f"{diff_base}...HEAD"],
                text=True,
            ).splitlines()
            product = [
                f
                for f in (line.strip() for line in changed)
                if f
                and (
                    f.startswith(("src/", "perl/", "docs/"))
                    or f in {"install.sh", "repair.sh", "uninstall.sh", "check.sh", "pyproject.toml", "README.md"}
                    or (f.startswith("scripts/") and not f.startswith("scripts/ci/"))
                )
            ]
            if product:
                diff = subprocess.check_output(
                    ["git", "-C", str(root), "diff", "-U0", f"{diff_base}...HEAD", "--", "CHANGELOG.md"],
                    text=True,
                )
                added = [
                    line
                    for line in diff.splitlines()
                    if line.startswith("+") and not line.startswith("+++")
                ]
                bullets = [
                    line
                    for line in added
                    if re.match(
                        r"^\+\s*- \[(?:Breaking|Security|Add|Fix|Improve|Perf|Remove|Docs)\] \*\*",
                        line,
                    )
                ]
                if not bullets:
                    problems.append(
                        "this change edits the product and adds no tagged CHANGELOG.md bullet"
                    )

    if problems:
        print(f"Changelog: {len(problems)} problem(s)\n", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1

    state = " in progress" if in_progress else ""
    print(f"Changelog: ok ({len(releases)} release(s), newest {releases[0]['version']}{state})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
