# Release checklist

## Supported release profile

- Host: Windows 11 x64, Docker Desktop 4.34 or newer, Linux containers, and Docker Desktop host networking enabled.
- Board: Heltec Wireless Paper V1.1.
- Paper V1.1.1/V1.2 and Wireless Tracker: build targets only; do not advertise them as supported until each is flashed and checked on its hardware.

## Prepare a release

1. Update `host/pyproject.toml`, `host/paper_agent/__init__.py`, and the image tags in `host/compose.yaml` together when changing the version.
2. Record user-facing changes and known limits in `CHANGELOG.md`.
3. Review the dependency locks and Python base image digest. Refresh them deliberately and rebuild before updating them.
4. Confirm the GitHub Actions workflow is green on both Ubuntu and Windows, then complete a board check on a Wireless Paper V1.1.
5. From a clean checkout, run `python tools/package_release.py` and inspect the resulting ZIP. It should contain source, documentation, tests, and licenses, but no credentials, local configuration, compiled binaries, caches, or previous archives.
6. Publish the versioned ZIP and its SHA-256 checksum with the matching Git tag. Enable GitHub private vulnerability reporting before making the repository public.

## Current workspace note

This source copy has no Git metadata or configured remote. It can produce the release ZIP, but tagging, publishing, and observing hosted CI must be done from the actual GitHub repository after these files are placed there.
