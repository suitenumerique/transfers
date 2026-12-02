#!/usr/bin/env python3
"""Release script for transfers, adapted from suitenumerique/file-scanner.

``make release`` (this script, no arguments):

- checks that the working tree is clean and on ``main``;
- asks for the release kind and the version, and suggests the next version;
- creates the ``release/X.Y.Z`` branch, moves the CHANGELOG ``[Unreleased]``
  entries under ``## [X.Y.Z] - <date>``, sets the version in the backend and
  frontend manifests and lockfiles, commits and pushes.

After the release PR is merged, the tag carries the CHANGELOG section as its
message::

    bin/release.py --notes X.Y.Z > /tmp/notes && git tag -s vX.Y.Z -F /tmp/notes

The ``vX.Y.Z`` tag publishes the backend and frontend images.
"""

from __future__ import annotations

import argparse
import datetime
import re
import subprocess
import sys
from pathlib import Path
from typing import Literal

REPO_URL = "https://github.com/suitenumerique/transfers"
CHANGELOG = Path("CHANGELOG.md")
PYPROJECT = Path("src/backend/pyproject.toml")
UV_LOCK = Path("src/backend/uv.lock")
PACKAGE_JSON = Path("src/frontend/package.json")
PACKAGE_LOCK = Path("src/frontend/package-lock.json")
VERSION_FILES = (PYPROJECT, UV_LOCK, PACKAGE_JSON, PACKAGE_LOCK)

RELEASE_KINDS = {"p": "patch", "m": "minor", "mj": "major"}
ReleaseKind = Literal["p", "m", "mj"]
SEMVER_PATTERN = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
UNRELEASED_PATTERN = re.compile(
    r"## \[Unreleased\][ \t]*\n(.*?)(?=\n## \[|\n\[unreleased\]:|\Z)", re.DOTALL
)


def run(cmd: list[str], capture: bool = False) -> str:
    """Run a command without a shell. Return its stdout if captured."""
    result = subprocess.run(cmd, check=True, capture_output=capture, text=True)  # noqa: S603
    return result.stdout.strip() if capture else ""


def check_git_status() -> str | None:
    """Return an error message if the tree is dirty or not on main."""
    if run(["git", "status", "--porcelain"], capture=True):
        return "Working directory has uncommitted changes"
    branch = run(["git", "branch", "--show-current"], capture=True)
    if branch != "main":
        return f"Not on main branch (currently on '{branch}')"
    run(["git", "fetch", "--quiet", "--tags", "origin"])
    if run(["git", "rev-parse", "HEAD"], capture=True) != run(
        ["git", "rev-parse", "origin/main"], capture=True
    ):
        return "Local main differs from origin/main"
    return None


def get_current_version() -> str | None:
    """Return the version in the backend pyproject.toml."""
    match = re.search(r'^version\s*=\s*"([^"]+)"', PYPROJECT.read_text(), re.M)
    return match.group(1) if match else None


def get_latest_tag() -> str | None:
    """Return the highest vX.Y.Z tag, without the v."""
    tags = run(["git", "tag", "--list", "v*"], capture=True).split()
    versions = [t[1:] for t in tags if SEMVER_PATTERN.match(t[1:])]
    return max(versions, key=semver_key, default=None)


def semver_key(version: str) -> tuple[int, int, int]:
    """Return a sort key for an X.Y.Z version."""
    match = SEMVER_PATTERN.match(version)
    if not match:
        raise ValueError(f"Version '{version}' is not valid semver")
    major, minor, patch = map(int, match.groups())
    return major, minor, patch


def calculate_next_version(current: str, kind: ReleaseKind) -> str:
    """Return the next version for a release ``kind``."""
    major, minor, patch = semver_key(current)
    if kind == "mj":
        return f"{major + 1}.0.0"
    if kind == "m":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def unreleased_entries() -> str:
    """Return the body of the CHANGELOG ``[Unreleased]`` section."""
    match = UNRELEASED_PATTERN.search(CHANGELOG.read_text())
    return match.group(1).strip() if match else ""


def release_notes(version: str) -> str:
    """Return the CHANGELOG section of ``version`` as a tag message.

    The message is ``vX.Y.Z``, a blank line, then the section. The ``###``
    headings become plain lines.
    """
    match = re.search(
        rf"## \[{re.escape(version)}\][^\n]*\n(.*?)(?=\n## \[|\n\[unreleased\]:|\Z)",
        CHANGELOG.read_text(),
        re.DOTALL,
    )
    if not match:
        raise SystemExit(f"No '## [{version}]' section in {CHANGELOG}")
    body = re.sub(r"^### ", "", match.group(1).strip(), flags=re.M)
    return f"v{version}\n\n{body}\n"


def update_changelog(version: str) -> None:
    """Open ``## [version] - <today>`` under ``[Unreleased]`` and add its
    comparison link at the bottom."""
    lines = CHANGELOG.read_text().splitlines(keepends=True)
    today = datetime.date.today()
    out = []
    for i, line in enumerate(lines):
        out.append(line)
        if line.startswith("## [Unreleased]"):
            out.append(f"\n## [{version}] - {today}\n")
        if line.startswith("[unreleased]:"):
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            last = re.match(r"\[(\d+\.\d+\.\d+)\]", nxt)
            out[-1] = f"[unreleased]: {REPO_URL}/compare/v{version}...main\n"
            if last:
                out.append(
                    f"[{version}]: {REPO_URL}/compare/v{last.group(1)}...v{version}\n"
                )
    CHANGELOG.write_text("".join(out))


def replace_once(path: Path, pattern: str, repl: str, count: int = 1) -> None:
    """Apply a regex substitution to ``path``. Fail if it does not match."""
    content, found = re.subn(pattern, repl, path.read_text(), count=count, flags=re.M)
    if found != count:
        raise SystemExit(f"Expected {count} version line(s) in {path}, found {found}")
    path.write_text(content)


def update_version_files(version: str) -> None:
    """Set ``version`` in the backend and frontend manifests and lockfiles."""
    replace_once(PYPROJECT, r'^(version\s*=\s*)"[^"]+"', rf'\g<1>"{version}"')
    # A regex edit keeps uv.lock in sync without a network access to `uv lock`.
    replace_once(
        UV_LOCK,
        r'^(name = "transfers-backend"\nversion = )"[^"]+"',
        rf'\g<1>"{version}"',
    )
    replace_once(PACKAGE_JSON, r'^(  "version": )"[^"]+"', rf'\g<1>"{version}"')
    # The first two "version" lines are the root and the packages[""] entry.
    replace_once(
        PACKAGE_LOCK, r'^(\s*"version": )"[^"]+"', rf'\g<1>"{version}"', count=2
    )


def create_release(version: str, kind: ReleaseKind, dry_run: bool) -> None:
    """Create, commit and (after confirmation) push the release branch."""
    branch = f"release/{version}"
    if dry_run:
        sys.stdout.write(
            f"\n[DRY-RUN] Would create {branch}, move [Unreleased] under "
            f"[{version}], set the version files and push.\n\n"
            "[DRY-RUN] Entries that would be released:\n\n"
            f"{unreleased_entries()}\n"
        )
        return

    run(["git", "checkout", "-b", branch])
    run(["git", "pull", "--rebase", "origin", "main"])
    update_changelog(version)
    update_version_files(version)
    run(["git", "add", str(CHANGELOG), *map(str, VERSION_FILES)])
    run(
        [
            "git",
            "commit",
            "-m",
            f"🔖({RELEASE_KINDS[kind]}) release version {version}\n\n"
            f"Update the version files and the changelog for the "
            f"{RELEASE_KINDS[kind]} release.",
        ]
    )

    answer = input(f"\nPush branch '{branch}' to origin? (y/n): ").strip().lower()
    if answer == "y":
        run(["git", "push", "origin", branch])
        sys.stdout.write("✅ Release branch pushed.\n")
    else:
        sys.stdout.write(f"⚠️  Not pushed. Push it with:  git push origin {branch}\n")
    sys.stdout.write(
        f"""
Next steps:
- Open the PR: {REPO_URL}/compare/{branch}
- After the merge, tag main with the changelog section as the message:
    git switch main && git pull --ff-only origin main \\
      && test "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" \\
      && bin/release.py --notes {version} > /tmp/notes-{version} \\
      && git tag -s v{version} -F /tmp/notes-{version} \\
      && git push origin v{version}
  The tag publishes the backend and frontend images.
"""
    )


def main() -> None:
    """Entry point."""
    parser = argparse.ArgumentParser(description="Create a transfers release")
    parser.add_argument("--version", "-v", help="Release version (X.Y.Z)")
    parser.add_argument("--kind", "-k", choices=RELEASE_KINDS, help="Release kind")
    parser.add_argument("--dry-run", "-n", action="store_true")
    parser.add_argument("--skip-checks", action="store_true", help="Skip git checks")
    parser.add_argument(
        "--notes", metavar="X.Y.Z", help="Print the tag message of a release and exit"
    )
    args = parser.parse_args()

    if args.notes:
        sys.stdout.write(release_notes(args.notes))
        return

    if not args.skip_checks and (error := check_git_status()):
        sys.exit(f"❌ {error}\nUse --skip-checks to bypass this check.")

    current = get_current_version()
    sys.stdout.write(f"Current version: {current}\n")
    latest = get_latest_tag()
    if latest and latest != current:
        sys.stdout.write(
            f"⚠️  pyproject.toml says {current} but the latest tag is v{latest}\n"
        )
    # Tags before this script did not set the version files.
    base = max(filter(None, (current, latest)), key=semver_key, default=None)

    kind = args.kind
    while kind not in RELEASE_KINDS:
        kind = input("Release kind (p=patch, m=minor, mj=major): ").strip()

    version = args.version
    if not version and base:
        suggested = calculate_next_version(base, kind)
        version = input(f"Version [{suggested}]: ").strip() or suggested
    while not version or not SEMVER_PATTERN.match(version):
        if version:
            sys.stdout.write(f"❌ Invalid version '{version}' (expected X.Y.Z)\n")
        version = input("Release version (X.Y.Z): ").strip()
    if base and semver_key(version) <= semver_key(base):
        sys.exit(f"❌ Version {version} is not greater than {base}")

    if not unreleased_entries():
        sys.stdout.write("⚠️  The CHANGELOG [Unreleased] section is empty\n")
        if input("Continue anyway? (y/n): ").strip().lower() != "y":
            sys.exit(0)

    sys.stdout.write(f"\n📦 Preparing {RELEASE_KINDS[kind]} release v{version}\n")
    create_release(version, kind, args.dry_run)


if __name__ == "__main__":
    main()
