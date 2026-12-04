## Summary

<!-- hc-pr-summary -->

## Checklist

- [ ] `CHANGELOG.md` has one tagged entry per change under `## Unreleased` (or `## [X.Y.Z] - YYYY-MM-DD` when cutting a release).
- [ ] `pyproject.toml` and `src/hotclone/__init__.py` match the newest versioned release in `CHANGELOG.md`.
- [ ] `bash scripts/ci/unit.sh` and `bash scripts/ci/shell-perl.sh` pass locally.
