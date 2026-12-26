# Releasing ADAPT

ADAPT is a Python CLI, not an Android APK or desktop GUI installer. GitHub Releases carry a universal
wheel and a source distribution so users do not need Git or a compiler. Python 3.11+ and pipx are required.
The optional MCP extra adds its Python dependencies. Native receiver source is beta and is not
included as a runnable desktop program in the Python package.

## Release procedure

1. Update the matching versions in `pyproject.toml`, `src/adapt_adb/__init__.py` and `uv.lock`, the install
   links in the README, `docs/clients.md`, `docs/mcp-access.md` and `examples/README.md`, and add a
   `## VERSION` section to `CHANGELOG.md`. The workflow publishes that section as the release notes and stops
   if it is missing. Regenerate the showcase and overview (`scripts/build_showcase.py`,
   `scripts/build_public_overview.py`), which carry the version.
2. Run offline tests, build with `python -m build`, check metadata with `python -m twine check dist/*`,
   and run `python scripts/check_distribution.py dist`. Before the tag exists this build is a dev build,
   so leave out `--tag` here: with `--tag vVERSION` the check also requires a release build (below).
3. Review and commit only intended public files. Tag `vVERSION` and push that tag to this repository.
4. `.github/workflows/release.yml` tests the source, builds the packages on GitHub, verifies package
   contents and checksums, and installs the built wheel on Windows/Linux with Python 3.11 and 3.13.
   It checks base CLI and optional MCP installation without contacting a device. The source archive
   is separately installed on Linux.
5. Only after every gate passes, the workflow attests all files and publishes the complete alpha
   pre-release. A manual run, or a pull request that changes the release setup, tests packaging but does not publish anything. Never replace
   an asset in a published release; fix it in a new version.
6. Download the wheel from the public release without a GitHub login. Check SHA256SUMS.txt and test
   the exact README pipx commands from a clean temporary pipx home before claiming delivery.
7. To correct the notes of the newest release, change its `CHANGELOG.md` section on `main`.
   `.github/workflows/release-notes.yml` then updates the release page. It never changes the tag or files.

Alpha releases are marked pre-release on GitHub. `/releases/latest` excludes pre-releases, so README
download links use a specific published tag and versioned asset URL. Update those links each release.
Do not point users to Actions artifacts: those require sign-in and expire.

## Build provenance

`setup.py` writes `adapt_adb/_build_info.py` into every wheel and source archive (it is never in Git
or in `src/`): the commit, a dirty flag, the build date (`SOURCE_DATE_EPOCH` if set), whether it is a
release, and, for a local dev build only, the source folder with the home folder shortened to `~`.

- A **release build** is a clean checkout at tag `vVERSION`, or one whose `ADAPT_BUILD_RELEASE_TAG`
  names that tag (the release workflow sets it). `adapt --version` prints plain `adapt VERSION`.
- Any other build is a **dev build**: `adapt VERSION (dev, commit abc1234, dirty, built DATE from FOLDER)`.
- No folder is recorded for a release, in CI (`CI` or `GITHUB_ACTIONS` set) or with
  `ADAPT_BUILD_RECORD_SOURCE=0`, so runner paths never reach release files.
- A wheel built from the source archive keeps the archive's record. Running from a checkout without
  a build (an editable install) reads the commit from Git when `--version` runs.
- `adapt --version --json` prints the same fields as JSON.

`scripts/check_distribution.py` requires the file in both archives, the same commit in both, and with
`--tag` a release build from a clean, known commit that records no folder.

## Upgrading

Users who installed with uv upgrade with `adapt upgrade` (`--from PATH` for a checkout or wheel,
`--version X.Y.Z` for a GitHub release; with neither it rebuilds from the folder the install came
from, or takes the newest release). It never installs `adapt-adb` by name from PyPI, where the name
could belong to someone else. A release wheel is installed only if it matches the release's
`SHA256SUMS.txt`, so every release must include that file.

Why not plain `uv tool install --force`: on Windows a running `adapt mcp` keeps the `adapt.exe` shim,
the tool environment's `python.exe` and the environment folder locked. uv deletes the environment
first and then fails on those files, which leaves a shim with no package (`No module named
'adapt_adb'`). `adapt upgrade` therefore:

1. lists processes running from uv's tool folder (`uv tool dir` and `uv tool dir --bin`, so
   `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR` apply) and refuses, naming each with the app that started it,
   unless `--stop-servers` is given, which stops exactly those processes;
2. on Windows, when it runs from the install it replaces, hands the rest to a helper (a copy of
   `upgrade.py` run by the base Python with `-I`) that waits for the command to exit;
3. moves the `adapt` command aside, so nothing can start it halfway, then the environment (if a
   file stays in use for 20 seconds, both go back and nothing has changed), runs
   `uv tool install --force`, then checks `adapt --version` and `import adapt_adb`;
4. deletes the old environment on success, or puts it and the shim back on failure, and prints a
   rollback command.

`--dry-run` prints the plan without changing anything. With a handed-off upgrade the shell prompt
returns before the helper finishes; its output follows in the same terminal and in a log file.

## Verification

```text
gh attestation verify adapt_adb-VERSION-py3-none-any.whl --repo primary-null/ADAPT
```

Checksums detect an altered file relative to the published checksum list. GitHub's attestation additionally
ties the artifact to this repository's build workflow. Neither establishes Android device/runtime acceptance.
No PyPI account or publication is required for this distribution path. If PyPI is added later, use PyPA's
Trusted Publishing, reserve/verify the package identity first, and keep GitHub and registry versions aligned.

## Official guidance

- [PyPA packaging projects](https://packaging.python.org/en/latest/tutorials/packaging-projects/)
- [pipx installation and direct URL requirements](https://pipx.pypa.io/stable/how-to/install-pipx.html)
- [GitHub linking to releases](https://docs.github.com/en/repositories/releasing-projects-on-github/linking-to-releases)
- [GitHub artifact attestations](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations)
