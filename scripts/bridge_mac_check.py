"""Credential-free checks of the Mac bridge, run on the macOS runner before its draft is created.

The bridge's zip is the Go app's own Developer-ID-signed, notarised and stapled archive, copied byte for byte. What an old Mac
needs from it is that Squirrel.Mac will accept the swap: the app inside must satisfy the designated requirement of the public
0.18.0 app that those Macs run today, carry the same bundle identifier, pass Gatekeeper, and carry a stapled ticket.

The public 0.18.0 zip is read with this job's read-only token; no signing or publishing credential is used here. Only PASS/FAIL
lines and the designated requirement text are printed. The requirement is public information, not a secret. Tool output is
captured and never printed, so a failure names the check and nothing else.

    python -I -B scripts/bridge_mac_check.py --bridge-dir DIR --version X.Y.Z [--work DIR]
"""
import argparse
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

OLD_REPOSITORY = "AIOSCompanion/aios-companion-releases"
OLD_TAG = "v0.18.0"
OLD_ZIP = "Companion-0.18.0-arm64-mac.zip"
DESIGNATED = re.compile(r"^designated => (.+)$", re.MULTILINE)


def run(args):
    """The tool's result with its output captured; the caller decides what, if anything, to show."""
    return subprocess.run(args, capture_output=True, text=True, check=False)


def download_old(work, runner=run):
    """The public 0.18.0 arm64 zip, from the release's own asset, with the job's read-only token (GH_TOKEN)."""
    folder = Path(work) / "old-download"
    folder.mkdir(parents=True, exist_ok=True)
    result = runner(["gh", "release", "download", OLD_TAG, "--repo", OLD_REPOSITORY, "--pattern", OLD_ZIP,
                     "--dir", str(folder), "--clobber"])
    if result.returncode or not (folder / OLD_ZIP).is_file():
        raise RuntimeError("the public 0.18.0 zip could not be downloaded")
    return folder / OLD_ZIP


def extract_app(archive, work, name, runner=run):
    """Unpacks the zip with ditto and returns the single top-level .app it holds."""
    folder = Path(work) / name
    folder.mkdir(parents=True, exist_ok=True)
    result = runner(["ditto", "-x", "-k", str(archive), str(folder)])
    if result.returncode:
        raise RuntimeError("the archive could not be unpacked")
    apps = sorted(p for p in folder.iterdir() if p.is_dir() and p.suffix == ".app")
    if len(apps) != 1:
        raise RuntimeError("the archive must hold exactly one top-level .app")
    return apps[0]


def designated_requirement(app, runner=run):
    """The app's designated requirement, as codesign prints it (codesign writes it to stderr)."""
    result = runner(["codesign", "-d", "-r-", str(app)])
    found = DESIGNATED.findall((result.stdout or "") + (result.stderr or ""))
    if result.returncode or len(found) != 1:
        raise RuntimeError("the designated requirement could not be read")
    return found[0].strip()


def bundle_info(app):
    """(CFBundleIdentifier, CFBundleShortVersionString) from the app's Info.plist."""
    with open(app / "Contents" / "Info.plist", "rb") as source:
        info = plistlib.load(source)
    return info.get("CFBundleIdentifier"), info.get("CFBundleShortVersionString")


def feed_version(bridge_dir):
    """The version the bridge's own latest-mac.yml names, read as the feed writes it."""
    match = re.search(r"^version: ([0-9]+\.[0-9]+\.[0-9]+)$", (Path(bridge_dir) / "latest-mac.yml").read_text(encoding="utf-8"),
                      re.MULTILINE)
    if not match:
        raise RuntimeError("the bridge feed names no version")
    return match[1]


def check(bridge_dir, version, work=None, runner=run, download=download_old, extract=extract_app):
    """Runs every check in order and returns (label, passed) pairs plus the requirement text. A missing prerequisite stops the run."""
    owned = work is None
    work = Path(work or tempfile.mkdtemp(prefix="bridge-mac-check-"))
    results = []
    try:
        old_zip = download(work, runner)
        results.append(("public 0.18.0 zip downloaded", True))
        old_app = extract(old_zip, work, "old", runner)
        requirement = designated_requirement(old_app, runner)
        results.append(("designated requirement read from 0.18.0", True))
        new_zip = Path(bridge_dir) / f"Companion-{version}-arm64-mac.zip"
        new_app = extract(new_zip, work, "new", runner)
        new_identifier, new_short = bundle_info(new_app)
        old_identifier, _ = bundle_info(old_app)
        results.append(("bridge bundle identifier matches 0.18.0", bool(new_identifier) and new_identifier == old_identifier))
        results.append(("bridge app version matches the feed version",
                        bool(new_short) and new_short == feed_version(bridge_dir) == version))
        results.append(("bridge app satisfies 0.18.0's designated requirement",
                        runner(["codesign", "--verify", "--strict", "--deep", "-R=" + requirement, str(new_app)]).returncode == 0))
        results.append(("bridge app code signature verifies (strict, deep)",
                        runner(["codesign", "--verify", "--strict", "--deep", str(new_app)]).returncode == 0))
        results.append(("Gatekeeper accepts the bridge app",
                        runner(["spctl", "--assess", "--type", "execute", "-vv", str(new_app)]).returncode == 0))
        results.append(("notarisation ticket is stapled to the bridge app",
                        runner(["xcrun", "stapler", "validate", str(new_app)]).returncode == 0))
        return results, requirement
    finally:
        if owned:
            shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bridge-dir", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--work")
    args = parser.parse_args(argv)
    try:
        results, requirement = check(args.bridge_dir, args.version, args.work)
    except Exception:
        # Fixed text only: a path, a tool's output or an exception message is never printed.
        print("FAIL the Mac bridge check could not run to the end")
        return 1
    print(f"Designated requirement of {OLD_TAG} (public): {requirement}")
    for label, passed in results:
        print(("PASS " if passed else "FAIL ") + label)
    return 0 if results and all(passed for _, passed in results) else 1


if __name__ == "__main__":
    sys.exit(main())
