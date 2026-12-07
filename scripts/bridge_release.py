"""The bridge installer: built only from the verified Go release, drafted (never published) in the Electron updater's repository.

The Go app's Windows archive and its receipt are fetched from the app's release draft (the publishing credential reads it), then
checked against the release's own checksum list before any private source is present. The private engine is checked out at the
exact tag, and scripts/package-bridge.ps1 builds the installer from that archive and receipt: the engine's bridge-pack verifies the
receipt and extracts the payload with the updater's own policy. This module then checks the three outputs against each other and
against the electron-updater format, and the draft is created with --draft and verified as a draft. Nothing is published, tagged
or made the latest release.

The destination is named here, not read from a variable: the Go app's pipeline refuses this repository (app_release_identity), so
only this module can address it, and only as a draft.

Mac (darwin-arm64) needs no build: the Go release's own Developer-ID-signed, notarised and stapled zip is copied byte for byte
into the bridge, with a latest-mac.yml in electron-updater's format. Its commands are the -mac ones below; the Mac bridge is a draft
under its own tag (mac-bridge-v<version>) and reaches the feed only when attach-mac puts it into the current latest release.

Commands (each runs inside run_sealed.py; the cause goes to the sealed log, never to the public one):
    bridge_release.py fetch   TAG APP_RELEASE_REPOSITORY  -> BRIDGE_INPUT_DIR (archive, receipt, checksum list)
    bridge_release.py build                              -> BRIDGE_OUT_DIR (installer, blockmap, latest.yml)
    bridge_release.py draft                              -> a draft release in BRIDGE_DESTINATION
    bridge_release.py fetch-mac  TAG APP_RELEASE_REPOSITORY  -> BRIDGE_INPUT_DIR (Mac archive, receipt, checksum list)
    bridge_release.py mac-pack                           -> BRIDGE_OUT_DIR (Companion-<v>-arm64-mac.zip, latest-mac.yml); no network
    bridge_release.py draft-mac                          -> a draft mac-bridge-v<v> release in BRIDGE_DESTINATION
    bridge_release.py attach-mac TAG TARGET_TAG          -> the two Mac assets added to TARGET_TAG (owner-gated workflow only)
    bridge_release.py replace-mac TAG TARGET_TAG         -> a new Mac zip added, and the feed replaced with --clobber (owner-gated)
    bridge_release.py detach-mac TAG TARGET_TAG          -> those two assets removed again (owner-gated workflow only)
"""
import base64
import gzip
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app_release_publish import api, releases_for, single_draft
from app_release_artifacts import RECEIPTS, digest, version as tag_version

BRIDGE_DESTINATION = "AIOSCompanion/aios-companion-releases"
GO_PLATFORM = "windows-amd64"
GO_ARCHIVE = "Companion_{v}_windows_amd64.zip"
GO_CHECKSUMS = "SHA256SUMS-windows-amd64.txt"
BRIDGE_ASSETS = ("Companion-Setup-x64-{v}.exe", "Companion-Setup-x64-{v}.exe.blockmap", "latest.yml")
MAC_PLATFORM = "darwin-arm64"
MAC_ARCHIVE = "Companion_{v}_darwin_arm64.zip"
MAC_CHECKSUMS = "SHA256SUMS-darwin-arm64.txt"
MAC_ASSETS = ("Companion-{v}-arm64-mac.zip", "latest-mac.yml")
# The value the 0.18.0 feed carried. The old updater compares it with the Darwin version of the Mac it runs on.
MAC_MINIMUM_SYSTEM = "21.0.0"
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
REPOSITORY = re.compile(r"AIOSCompanion/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
TARGET_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
MAC_ZIP = re.compile(r"Companion-([0-9]+\.[0-9]+\.[0-9]+)-arm64-mac\.zip")
NOTES = ("Bridge installer for the Go app, drafted by the release builder. Not published: the owner publishes it, and the "
         "electron-updater feed only serves a published release.")
MAC_NOTES = ("Mac bridge for the Go app: the Go release's signed, notarised zip with a latest-mac.yml, drafted by the release "
             "builder. Not published, and not the latest release. The owner attaches it to the current latest release. "
             "Old conversation history stays on disk (~/Library/Application Support/Companion) and is imported in a later "
             "release; keep that folder.")


class Platform(NamedTuple):
    """One bridge's names. Windows and Mac differ only here; every check that can be shared is shared."""
    archive: str
    checksums: str
    bridge: tuple
    signing: object  # None: no signing requirement on the receipt; otherwise the receipt's signing value
    draft_tag: str
    title: str
    notes: str


PLATFORMS = {
    GO_PLATFORM: Platform(GO_ARCHIVE, GO_CHECKSUMS, BRIDGE_ASSETS, None, "v{v}", "{v}", NOTES),
    MAC_PLATFORM: Platform(MAC_ARCHIVE, MAC_CHECKSUMS, MAC_ASSETS, "signed-notarized", "mac-bridge-v{v}", "Mac bridge {v}",
                           MAC_NOTES),
}


def bridge_version(tag):
    """The Go app's tag as the bridge version. Only a plain x.y.z is a bridge release; a pre-release tag is refused."""
    value = tag_version(tag)
    if not VERSION.fullmatch(value):
        raise ValueError("The bridge is built only for a plain x.y.z release tag")
    return value


def expected_names(value, names):
    return [name.format(v=value) for name in names]


def _raw_download(repository, asset_id, path):
    """The asset's bytes, streamed to path with the publishing credential (the API serves drafts' assets to it)."""
    with open(path, "wb") as target:
        result = subprocess.run(["gh", "api", "-H", "Accept: application/octet-stream",
                                 f"repos/{repository}/releases/assets/{asset_id}"],
                                stdout=target, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError(f"asset download failed with exit {result.returncode}")


def receipt_candidates(platform=GO_PLATFORM):
    """The receipt names for the platform, highest generation first. A release publishes one per generation. The bridge takes the
    first of these that names the release it is built from (select_receipt), so a newer release's older-generation copy never wins."""
    return [RECEIPTS[platform][generation] for generation in sorted(RECEIPTS[platform], reverse=True)]


def _candidates(platform):
    # Windows keeps the zero-argument call: the receipt tests hook receipt_candidates() with exactly that shape.
    return receipt_candidates() if platform == GO_PLATFORM else receipt_candidates(platform)


def _select(folder, tag, platform):
    # Windows keeps the two-argument call the receipt tests hook; the other platforms name their platform.
    return select_receipt(folder, tag) if platform == GO_PLATFORM else select_receipt(folder, tag, platform)


def select_receipt(folder, tag, platform=GO_PLATFORM):
    """The receipt in folder that names this release by its tag and version, checked from the highest generation down. A receipt
    that does not read is refused, and a release that no receipt names is refused. Receipts of other releases never match.
    A Mac receipt must also name its platform and be signed and notarised: an unsigned or other-platform receipt is refused."""
    value = bridge_version(tag)
    for name in _candidates(platform):
        path = Path(folder) / name
        if not path.is_file():
            continue
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError(f"{name} is not a readable receipt") from None
        if isinstance(receipt, dict) and receipt.get("tag") == "v" + value and receipt.get("version") == value:
            signing = PLATFORMS[platform].signing
            if signing is not None and (receipt.get("platform") != platform or receipt.get("signing") != signing):
                raise ValueError(f"{name} does not name a {platform} release that is {signing}")
            return name
    raise ValueError(f"No Go release receipt names {tag}")


def checksum_entries(path):
    """The name -> sha256 pairs of a SHA256SUMS list, as the Go pipeline writes it."""
    listed = {}
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        match = re.fullmatch(r"([a-fA-F0-9]{64}) [ *]([^/\\]+)", line)
        if match:
            listed[match[2]] = match[1].lower()
    return listed


def fetch(tag, repository, out, request=api, download=_raw_download, platform=GO_PLATFORM):
    """Downloads the Go release's archive for the platform, its checksum list and every receipt it publishes, and checks each
    against GitHub's digest. The archive is checked against the checksum list. Returns [archive, the receipt that names this
    release, checksum list]; a release that no receipt names is refused."""
    value = bridge_version(tag)
    if not REPOSITORY.fullmatch(repository or ""):
        raise ValueError("The Go release repository is not configured")
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise ValueError("The bridge input folder must be empty")
    out.mkdir(parents=True, exist_ok=True)
    release = single_draft_or_published(repository, tag, request)
    assets = {item.get("name"): item for item in release.get("assets", []) if isinstance(item, dict)}
    archive, checksums = expected_names(value, (PLATFORMS[platform].archive, PLATFORMS[platform].checksums))
    for name in (archive, checksums):
        if name not in assets:
            raise ValueError(f"The Go release has no {name}")
    receipts = [name for name in _candidates(platform) if name in assets]
    for name in [archive, checksums, *receipts]:
        download(repository, assets[name]["id"], out / name)
        if assets[name].get("digest") != "sha256:" + digest(out / name):
            raise ValueError(f"{name} does not match the digest GitHub recorded for it")
    if checksum_entries(out / checksums).get(archive) != digest(out / archive):
        raise ValueError("The archive does not match the Go release's checksum list")
    return [archive, _select(out, tag, platform), checksums]


def single_draft_or_published(repository, tag, request):
    """The one release (draft or published) that carries the Go tag. A second match is refused."""
    matches = releases_for(repository, tag, request)
    if len(matches) != 1:
        raise ValueError("The Go release must be exactly one release for this tag")
    return matches[0]


def sha512_b64(path):
    with open(path, "rb") as source:
        return base64.b64encode(hashlib.file_digest(source, "sha512").digest()).decode("ascii")


def parse_latest(text, extra=()):
    """The electron-updater feed the bridge writes: a version, one file (url, sha512, size), a path, a sha512 and a date.
    extra names further top-level keys the feed must carry (the Mac feed's minimumSystemVersion); each is returned as read."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    fields = {}
    files = []
    for line in lines:
        if line == "files:":
            continue
        if line.startswith("  - url: "):
            files.append({"url": line[len("  - url: "):]})
        elif line.startswith("    ") and files and ":" in line:
            key, _, value = line.strip().partition(": ")
            files[-1][key] = value
        else:
            key, _, value = line.partition(": ")
            fields[key] = value
    if len(files) != 1 or set(fields) != {"version", "path", "sha512", "releaseDate", *extra}:
        raise ValueError("latest.yml does not have the electron-updater shape")
    parsed = {"version": fields["version"], "path": fields["path"], "sha512": fields["sha512"],
              "releaseDate": fields["releaseDate"], "file": files[0]}
    parsed.update({key: fields[key] for key in extra})
    return parsed


def latest_mac_yml(value, name, sha, size, stamp):
    """The Mac feed in electron-updater's format: one relative url, its sha512 and size, the path, and the minimum macOS."""
    return (f"version: {value}\nfiles:\n  - url: {name}\n    sha512: {sha}\n    size: {size}\n"
            f"path: {name}\nsha512: {sha}\nreleaseDate: '{stamp}'\nminimumSystemVersion: {MAC_MINIMUM_SYSTEM}\n")


def _verify_mac_outputs(out, value):
    """The Mac pair agrees with itself and with electron-updater's format: exactly the zip and the feed, the zip is a zip, and
    the feed names it by a relative url with its sha512 and size."""
    out = Path(out)
    zip_name, feed_name = expected_names(value, PLATFORMS[MAC_PLATFORM].bridge)
    present = sorted(p.name for p in out.iterdir())
    if present != sorted([zip_name, feed_name]):
        raise ValueError(f"The Mac bridge output must be exactly {sorted([zip_name, feed_name])}, not {present}")
    archive = out / zip_name
    if archive.is_symlink() or archive.stat().st_size == 0 or not zipfile.is_zipfile(archive):
        raise ValueError("The Mac bridge archive is not a zip")
    feed = parse_latest((out / feed_name).read_text(encoding="utf-8"), extra=("minimumSystemVersion",))
    if feed["version"] != value or feed["path"] != zip_name or feed["file"]["url"] != zip_name:
        raise ValueError("latest-mac.yml names another version or file")
    if feed["sha512"] != sha512_b64(archive) or feed["file"]["sha512"] != feed["sha512"]:
        raise ValueError("latest-mac.yml does not carry the archive's sha512")
    if feed["file"].get("size") != str(archive.stat().st_size):
        raise ValueError("latest-mac.yml does not carry the archive's size")
    if feed["minimumSystemVersion"] != MAC_MINIMUM_SYSTEM:
        raise ValueError("latest-mac.yml does not carry the minimum system version")
    return {name: out / name for name in (zip_name, feed_name)}


def _download_verified(repository, assets, names, out, download):
    """Downloads the named assets into out, and checks each against GitHub's recorded sha256 digest. Shared by attach and carry-over."""
    for name in names:
        download(repository, assets[name]["id"], Path(out) / name)
        if assets[name].get("digest") != "sha256:" + digest(Path(out) / name):
            raise ValueError(f"{name} does not match the digest GitHub recorded for it")


def feed_entries(text):
    """The feed's version, path, optional top-level sha512, and each listed file's url, sha512 and size.

    It reads both shapes: the bridge's own indented one-file feed, and the 0.18.0 feed (unindented '- url:' entries, two files,
    the zip and a dmg). Other keys are ignored. A field a caller needs that is missing or malformed raises."""
    version = path = top = None
    files = []
    current = None
    top_keys = set()
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line == "files:":
            continue
        stripped = line.lstrip()
        if stripped.startswith("- url: "):
            current = {"url": stripped[len("- url: "):]}
            files.append(current)
        elif current is not None and line.startswith(" ") and ": " in stripped:
            key, _, value = stripped.partition(": ")
            if key in current:
                raise ValueError(f"latest-mac.yml repeats the key {key} in one entry")
            current[key] = value
        else:
            current = None
            key, _, value = line.partition(": ")
            if key in top_keys:
                raise ValueError(f"latest-mac.yml repeats the top-level key {key}")
            top_keys.add(key)
            if key == "version":
                version = value
            elif key == "path":
                path = value
            elif key == "sha512":
                top = value
    if not VERSION.fullmatch(version or "") or not path or not files:
        raise ValueError("latest-mac.yml is not a readable feed")
    for item in files:
        if not all(key in item for key in ("url", "sha512", "size")) or not re.fullmatch(r"[0-9]+", item["size"]):
            raise ValueError("latest-mac.yml is not a readable feed")
    return {"version": version, "path": path, "sha512": top, "files": files}


def _entry_for(feed, name):
    """The one feed entry for name. A feed that lists it twice, or not at all, is refused."""
    entries = [item for item in feed["files"] if item["url"] == name]
    if len(entries) != 1:
        raise ValueError("latest-mac.yml does not list its archive exactly once")
    return entries[0]


def mac_feed_carryover(latest, carry, windows_names, download=_raw_download):
    """The Mac feed the current latest release holds, copied and verified into carry, so that a new Windows draft carries it over.

    Returns [zip, feed] (zip first, feed last), or [] when the latest release has no latest-mac.yml: then nothing changes. The
    feed is copied as the release has it (read with feed_entries, which also takes the 0.18.0 shape); only the zip it names is
    taken. Both are checked against GitHub's digests, and the zip against the feed's sha512 and size. Anything that fails raises,
    so the caller creates no draft (fail closed)."""
    assets = {item["name"]: item for item in latest.get("assets", []) if isinstance(item, dict) and isinstance(item.get("name"), str)}
    feed_name = MAC_ASSETS[1]
    if feed_name not in assets:
        return []
    _download_verified(BRIDGE_DESTINATION, assets, [feed_name], carry, download)
    feed = feed_entries((Path(carry) / feed_name).read_text(encoding="utf-8"))
    zip_name = feed["path"]
    match = MAC_ZIP.fullmatch(zip_name)
    if not match or match[1] != feed["version"]:
        raise ValueError("The latest release's latest-mac.yml does not name a Mac bridge archive of its own version")
    entry = _entry_for(feed, zip_name)
    if feed["sha512"] not in (None, entry["sha512"]):
        raise ValueError("The latest release's latest-mac.yml does not carry the archive's sha512 and size")
    if zip_name not in assets:
        raise ValueError("The latest release's latest-mac.yml names an archive the release does not hold")
    names = [zip_name, feed_name]
    if set(names) & set(windows_names):
        raise ValueError("The Mac carry-over would collide with a Windows output")
    if str(assets[zip_name].get("size")) != entry["size"]:
        raise ValueError("The latest release's latest-mac.yml does not carry the archive's sha512 and size")
    _download_verified(BRIDGE_DESTINATION, assets, [zip_name], carry, download)
    zip_path = Path(carry) / zip_name
    if zip_path.is_symlink() or not zipfile.is_zipfile(zip_path):
        raise ValueError("The latest release's Mac archive is not a zip")
    if sha512_b64(zip_path) != entry["sha512"] or str(zip_path.stat().st_size) != entry["size"]:
        raise ValueError("The latest release's latest-mac.yml does not carry the archive's sha512 and size")
    # The carried feed is re-read from the folder it is copied from, so the bytes that go up are the bytes that parse.
    feed_entries((Path(carry) / feed_name).read_text(encoding="utf-8"))
    return names


def verify_outputs(out, value, platform=GO_PLATFORM):
    """The outputs agree with each other and with electron-updater's format; any other file is refused."""
    if platform == MAC_PLATFORM:
        return _verify_mac_outputs(out, value)
    out = Path(out)
    names = expected_names(value, BRIDGE_ASSETS)
    present = sorted(p.name for p in out.iterdir())
    if present != sorted(names):
        raise ValueError(f"The bridge output must be exactly {sorted(names)}, not {present}")
    installer = out / names[0]
    if installer.stat().st_size == 0:
        raise ValueError("The installer is empty")
    feed = parse_latest((out / "latest.yml").read_text(encoding="utf-8"))
    if feed["version"] != value or feed["path"] != names[0] or feed["file"]["url"] != names[0]:
        raise ValueError("latest.yml names another version or file")
    if feed["sha512"] != sha512_b64(installer) or feed["file"]["sha512"] != feed["sha512"]:
        raise ValueError("latest.yml does not carry the installer's sha512")
    if feed["file"].get("size") != str(installer.stat().st_size):
        raise ValueError("latest.yml does not carry the installer's size")
    blockmap = json.loads(gzip.decompress((out / names[1]).read_bytes()).decode("utf-8"))
    if str(blockmap.get("version")) != "2":
        raise ValueError("The blockmap is not the electron-updater format")
    if not blockmap.get("files") or blockmap["files"][0].get("name") != "file":
        raise ValueError("The blockmap does not describe the installer")
    return {name: out / name for name in names}


def _child_env(env):
    """The build's environment: no publishing or source credential reaches the private build."""
    keep = {key: value for key, value in env.items() if "TOKEN" not in key.upper()}
    keep.update(GOTOOLCHAIN="local", GIT_TERMINAL_PROMPT="0")
    return keep


def build(env, run=subprocess.run):
    """Runs the engine's package-bridge.ps1 on the verified archive, from the private checkout at the exact tag."""
    from app_release import source_identity
    tag = env.get("TAG", "")
    value = bridge_version(tag)
    if env.get("GH_TOKEN") or env.get("PUBLISH_RELEASES_TOKEN"):
        raise ValueError("The build must not hold a credential")
    source, _, _ = source_identity(env)
    inp = Path(env["BRIDGE_INPUT_DIR"]).resolve(strict=True)
    archive = expected_names(value, (GO_ARCHIVE,))[0]
    receipt = select_receipt(inp, tag)
    out = Path(env["BRIDGE_OUT_DIR"])
    if out.exists() and any(out.iterdir()):
        raise ValueError("The bridge output folder must be empty")
    out.mkdir(parents=True, exist_ok=True)
    script = source / "scripts" / "package-bridge.ps1"
    if script.is_symlink() or not script.is_file():
        raise ValueError("The reviewed bridge script is missing")
    args = ["pwsh", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script),
            "-Version", value, "-Archive", str(inp / archive), "-Receipt", str(inp / receipt), "-OutDir", str(out.resolve())]
    result = run(args, cwd=source, env=_child_env(env), check=False)
    if result.returncode:
        raise RuntimeError(f"package-bridge.ps1 failed with exit {result.returncode}")
    return verify_outputs(out, value)


def _check_destination(request):
    """The bridge destination is the updater's repository, public, not archived or disabled, owned by the organisation."""
    meta = request("GET", "repos/" + BRIDGE_DESTINATION)
    if (meta.get("full_name") != BRIDGE_DESTINATION or meta.get("private") is not False or meta.get("archived") is not False
            or meta.get("disabled") is not False or (meta.get("owner") or {}).get("login") != "AIOSCompanion"):
        raise ValueError("The bridge destination identity or visibility changed")


def _bridge_tag_names(tag, platform):
    """The release names that count as this bridge's. Windows keeps the Electron tag and its bare version; the Mac bridge's own
    tag is used alone, so a Windows draft for the same version can neither block it nor be blocked by it."""
    if platform == GO_PLATFORM:
        return None
    return {PLATFORMS[platform].draft_tag.format(v=bridge_version(tag))}


def _leftover(plan, value, found):
    """Names the draft this run created, by tag and id, so that the owner can delete it. The refusal text goes to the sealed log."""
    tag = plan.draft_tag.format(v=value)
    if found is None:
        return f"The draft {tag} may have been created but was not found; check the destination's releases page for it"
    if found.get("draft") is False:
        return f"The release {tag} (id {found.get('id')}) is published; do NOT delete it"
    return f"The draft {tag} (id {found.get('id')}) was created and can be deleted in the destination's releases page"


def draft(tag, out, request=api, create=subprocess.run, platform=GO_PLATFORM, download=_raw_download):
    """Creates the bridge draft. Refused when the destination already has this tag (draft or published) or is not the expected repo.

    A Windows draft also carries over the Mac feed of the current latest release, when it has one (mac_feed_carryover), so that
    publishing it does not remove latest-mac.yml from the feed. Any failure in that carry-over refuses the draft."""
    value = bridge_version(tag)
    plan = PLATFORMS[platform]
    _check_destination(request)
    latest_release = request("GET", f"repos/{BRIDGE_DESTINATION}/releases/latest")
    latest_before = latest_release.get("tag_name")
    if releases_for(BRIDGE_DESTINATION, tag, request, names=_bridge_tag_names(tag, platform)):
        raise ValueError("The bridge destination already has a release for this version; delete that draft first")
    files = verify_outputs(out, value, platform=platform)
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        raise ValueError("The publishing credential is required to create the draft")
    with tempfile.TemporaryDirectory() as carry_dir:
        carried = mac_feed_carryover(latest_release, carry_dir, set(files), download) if platform == GO_PLATFORM else []
        shipped = {**files, **{name: Path(carry_dir) / name for name in carried}}
        args = ["gh", "release", "create", plan.draft_tag.format(v=value), "--draft", "--repo", BRIDGE_DESTINATION,
                "--title", plan.title.format(v=value), "--notes", plan.notes, *[str(path) for path in shipped.values()]]
        result = create(args, env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
        if result.returncode:
            # gh can fail after it has made the draft: look for one, and name it, so that the owner can delete it.
            tail = (result.stderr or b"")[-500:].decode("utf-8", errors="replace")
            try:
                partial = releases_for(BRIDGE_DESTINATION, tag, request, names=_bridge_tag_names(tag, platform))
            except Exception:
                # The query error is dropped on purpose: it can carry GitHub's response. The tag is named so the owner can check.
                raise RuntimeError(f"gh release create failed with exit {result.returncode}; the destination could not be checked "
                                   f"for a leftover draft (tag {plan.draft_tag.format(v=value)}). gh's stderr, last 500 bytes: "
                                   f"{tail}") from None
            if len(partial) == 1:
                note = _leftover(plan, value, partial[0])
            elif partial:
                note = "More than one release carries the tag; check the destination's releases page"
            else:
                note = "No draft was left behind."
            raise RuntimeError(f"gh release create failed with exit {result.returncode}. {note}. gh's stderr, last 500 bytes: {tail}")
        found = single_draft(releases_for(BRIDGE_DESTINATION, tag, request, names=_bridge_tag_names(tag, platform)))
        if found is None or found.get("draft") is not True or found.get("prerelease") is not False:
            raise ValueError("The created release is not an unpublished draft. " + _leftover(plan, value, found))
        assets = {item["name"]: item for item in found.get("assets", [])}
        for name, path in shipped.items():
            if name not in assets or assets[name].get("size") != path.stat().st_size or assets[name].get("digest") != "sha256:" + digest(path):
                raise ValueError(f"Draft asset {name} does not match the verified output. " + _leftover(plan, value, found))
        if request("GET", f"repos/{BRIDGE_DESTINATION}/releases/latest").get("tag_name") != latest_before:
            raise ValueError("The latest published release changed during the draft. " + _leftover(plan, value, found))
        return {"draft_id": found.get("id"), "assets": sorted(assets)}


def mac_pack(env, now=None):
    """The Mac bridge from the verified Go archive: a byte-identical copy of the zip and a latest-mac.yml. No network, no build,
    and no credential. The archive is checked against the checksum list and the receipt's own digest before it is copied."""
    tag = env.get("TAG", "")
    value = bridge_version(tag)
    if env.get("GH_TOKEN") or env.get("PUBLISH_RELEASES_TOKEN"):
        raise ValueError("The Mac pack must not hold a credential")
    plan = PLATFORMS[MAC_PLATFORM]
    inp = Path(env["BRIDGE_INPUT_DIR"]).resolve(strict=True)
    archive, checksums = expected_names(value, (plan.archive, plan.checksums))
    receipt = _select(inp, tag, MAC_PLATFORM)
    source = inp / archive
    if checksum_entries(inp / checksums).get(archive) != digest(source):
        raise ValueError("The archive does not match the Go release's checksum list")
    recorded = json.loads((inp / receipt).read_text(encoding="utf-8")).get("assets", {})
    if not isinstance(recorded, dict) or recorded.get(archive) != digest(source):
        raise ValueError("The archive does not match the digest its release receipt records")
    out = Path(env["BRIDGE_OUT_DIR"])
    if out.exists() and any(out.iterdir()):
        raise ValueError("The bridge output folder must be empty")
    out.mkdir(parents=True, exist_ok=True)
    zip_name, feed_name = expected_names(value, plan.bridge)
    shutil.copyfile(source, out / zip_name)
    if digest(out / zip_name) != digest(source):
        raise ValueError("The copied archive is not byte-identical to the verified archive")
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    feed = latest_mac_yml(value, zip_name, sha512_b64(out / zip_name), (out / zip_name).stat().st_size, stamp)
    (out / feed_name).write_text(feed, encoding="utf-8", newline="\n")
    return verify_outputs(out, value, platform=MAC_PLATFORM)


def _published_release(target_tag, request):
    """The one published release (not a draft) that carries target_tag, wherever it sits among the releases."""
    if not TARGET_TAG.fullmatch(target_tag or ""):
        raise ValueError("The target must be a plain vX.Y.Z release tag")
    matches = releases_for(BRIDGE_DESTINATION, target_tag, request, names={target_tag})
    if len(matches) != 1 or matches[0].get("draft") is not False:
        raise ValueError("The target must be exactly one published release")
    return matches[0]


def _published_latest(target_tag, request):
    """The feed repository's current latest release, which must be the named target and must be published, not a draft."""
    target = _published_release(target_tag, request)
    if request("GET", f"repos/{BRIDGE_DESTINATION}/releases/latest").get("tag_name") != target_tag:
        raise ValueError("The target is not the repository's current latest published release")
    return target


def _asset_digests(release):
    """Every asset's name -> digest. An asset without a sha256 digest cannot be checked for drift, so it is refused."""
    result = {}
    for item in release.get("assets", []):
        name, recorded = item.get("name"), item.get("digest")
        if not isinstance(name, str) or not isinstance(recorded, str) or not recorded.startswith("sha256:") or name in result:
            raise ValueError("A release asset has no usable sha256 digest; attach and detach refuse to proceed")
        result[name] = recorded
    return result


def _gh_upload(repository, tag, path, clobber=False):
    args = ["gh", "release", "upload", tag, str(path), "--repo", repository]
    if clobber:
        args.append("--clobber")
    result = subprocess.run(args, env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError(f"gh release upload failed with exit {result.returncode}")


CLEANUP = ("To remove them, run the bridge-mac-feed workflow with action detach and this target_tag: it removes the feed first, "
           "then the archive, and nothing else.")


class FeedLeftBehind(ValueError):
    """Raised once a write to the target has started, or the target has moved: the message names every asset this run left there."""


def _left(target_tag, uploaded, message):
    left = ", ".join(uploaded) if uploaded else "none"
    return FeedLeftBehind(f"{message}. Assets this run left on {target_tag}: {left}. {CLEANUP}")


def _after_failure(target_tag, request, names, uploaded, message):
    """The error for a failed write. gh can fail after it has written, so the target is read back and the bridge names actually
    there are listed. If the target cannot be read, the uploads this run started are listed, marked unverified."""
    try:
        release = _published_release(target_tag, request)
        present = {item.get("name") for item in release.get("assets", [])}
        listing = ", ".join(name for name in names if name in present) or "none"
    except Exception:
        listing = f"unverified (the target could not be re-read; this run started {', '.join(uploaded) or 'none'})"
    return FeedLeftBehind(f"{message}. Bridge assets on {target_tag} now: {listing}. {CLEANUP}")


def _still_latest(target_tag, request, uploaded):
    """Re-checks, immediately before a write, that the target is still the latest published release."""
    try:
        return _published_latest(target_tag, request)
    except ValueError as moved:
        raise _left(target_tag, uploaded, str(moved)) from None


def attach_mac(tag, target_tag, out, request=api, download=_raw_download, upload=_gh_upload, replace=False):
    """Puts this version's Mac bridge assets on the target, which must be the current latest published release.

    attach (default): refuses any name the target already holds.

    replace: the target must hold a latest-mac.yml, and this version's archive must not be on it yet. The new archive is uploaded,
    then the new feed with --clobber. gh's --clobber removes the old feed before it uploads, so an upload that fails leaves the
    target with no feed. Recovery: when this version's archive is already on the target with the draft's digest, replace uploads
    the feed alone, whether or not a feed is there. The old archive is kept, but no command re-points the feed back to it. The
    replaced feed's archive, sha512 and size are returned so the owner can restore that feed by hand (its text is not kept).

    Either way the draft's assets are downloaded and checked against GitHub's digests first. The archive goes up before the feed,
    and the latest release is re-checked before each upload, so a move aborts before the feed. After the uploads, every
    pre-existing asset (the feed, in replace mode, excepted) must keep its digest. Any failure after a write starts raises
    FeedLeftBehind, which names what was left on the target. A change to the target between a read and a write cannot be prevented;
    the post-upload check detects a changed pre-existing asset digest, and reports it."""
    value = bridge_version(tag)
    zip_name, feed_name = expected_names(value, PLATFORMS[MAC_PLATFORM].bridge)
    names = [zip_name, feed_name]
    _check_destination(request)
    target = _published_latest(target_tag, request)
    before = _asset_digests(target)
    items = {item["name"]: item for item in target.get("assets", [])}
    found = single_draft(releases_for(BRIDGE_DESTINATION, tag, request, names=_bridge_tag_names(tag, MAC_PLATFORM)))
    if found is None or found.get("draft") is not True:
        raise ValueError("No Mac bridge draft exists for this version")
    draft_assets = {item["name"]: item for item in found.get("assets", [])}
    if sorted(draft_assets) != sorted(names):
        raise ValueError(f"The Mac bridge draft must carry exactly {sorted(names)}")
    draft_zip_digest = draft_assets.get(zip_name, {}).get("digest")
    recovering = False
    if replace:
        if zip_name in before:
            if not isinstance(draft_zip_digest, str) or not draft_zip_digest.startswith("sha256:"):
                raise ValueError("The Mac bridge draft's archive has no sha256 digest to compare with; nothing uploaded")
            if before[zip_name] != draft_zip_digest:
                raise ValueError("The target holds an archive with this version's name that is not the draft's; nothing uploaded")
            recovering = True
        elif feed_name not in before:
            raise ValueError("replace needs an existing latest-mac.yml on the target; use attach for the first Mac bridge")
    elif set(names) & set(before):
        raise ValueError("The target already has an asset with one of the Mac bridge's names; use replace to change the feed")
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise ValueError("The attach folder must be empty")
    out.mkdir(parents=True, exist_ok=True)
    replaced = None
    with tempfile.TemporaryDirectory() as prior:
        if replace and feed_name in before:
            _download_verified(BRIDGE_DESTINATION, items, [feed_name], prior, download)
            previous = feed_entries((Path(prior) / feed_name).read_text(encoding="utf-8"))
            entry = _entry_for(previous, previous["path"])
            replaced = {"archive": previous["path"], "sha512": entry["sha512"], "size": entry["size"]}
        _download_verified(BRIDGE_DESTINATION, draft_assets, names, out, download)
        verify_outputs(out, value, platform=MAC_PLATFORM)
    to_upload = [feed_name] if recovering else names
    clobber_feed = replace and feed_name in before
    uploaded = []
    try:
        for name in to_upload:
            current = _asset_digests(_still_latest(target_tag, request, uploaded))
            if name == feed_name and current.get(zip_name) != draft_zip_digest:
                # The last look before the feed: the archive the feed will name must still be the draft's.
                raise _left(target_tag, uploaded, f"{zip_name} on the target is missing or is not the draft's before the feed "
                                                  "upload, so the feed was not uploaded")
            try:
                upload(BRIDGE_DESTINATION, target_tag, out / name, clobber=clobber_feed and name == feed_name)
            except Exception as error:
                if name == feed_name and clobber_feed:
                    raise _after_failure(
                        target_tag, request, names, uploaded,
                        f"The feed upload failed ({type(error).__name__}). The feed may be live or missing: gh may have failed "
                        f"before it removed the old feed, or after the new one landed. Re-run replace-mac with the same TAG and "
                        f"TARGET_TAG; it recovers either way") from None
                raise _after_failure(target_tag, request, names, uploaded, f"An upload failed ({type(error).__name__})") from None
            uploaded.append(name)
        after = _asset_digests(_still_latest(target_tag, request, uploaded))
        for name, recorded in before.items():
            if replace and name == feed_name:
                continue
            if after.get(name) != recorded:
                raise _left(target_tag, uploaded, f"A pre-existing asset changed during the attach: {name}")
        for name in names:
            if after.get(name) != "sha256:" + digest(out / name):
                raise _left(target_tag, uploaded, f"{name} on the target is not the verified asset")
    except FeedLeftBehind:
        raise
    except Exception as error:
        raise _left(target_tag, uploaded, f"A check around the uploads failed ({type(error).__name__}: {error})") from None
    return {"attached": to_upload, "kept": sorted(before), "replaced": replaced, "recovered": recovering}


def detach_mac(tag, target_tag, request=api, download=_raw_download):
    """Removes this version's Mac bridge assets from the target: the feed first, then the archive.

    The target may be any published release: an orphan of a raced attach sits on a release that is no longer the latest. The feed
    is removed only when it names this version's archive, and that archive's size (GitHub's record, checked before the download)
    and sha512 match the feed. A feed that names another archive is left alone, and so is every asset other than these two. A
    failed delete says which assets were already removed."""
    value = bridge_version(tag)
    zip_name, feed_name = expected_names(value, PLATFORMS[MAC_PLATFORM].bridge)
    _check_destination(request)
    target = _published_release(target_tag, request)
    before = _asset_digests(target)
    items = {item["name"]: item for item in target.get("assets", [])}
    with tempfile.TemporaryDirectory() as work:
        feed_goes = False
        if feed_name in before:
            _download_verified(BRIDGE_DESTINATION, items, [feed_name], work, download)
            feed = feed_entries((Path(work) / feed_name).read_text(encoding="utf-8"))
            if feed["path"] == zip_name:
                if zip_name not in before:
                    raise ValueError("The feed names this version's archive, which the target does not hold; nothing removed")
                entry = _entry_for(feed, zip_name)
                if str(items[zip_name].get("size")) != entry["size"]:
                    raise ValueError("The feed does not match the archive it names (size); nothing removed")
                _download_verified(BRIDGE_DESTINATION, items, [zip_name], work, download)
                zip_path = Path(work) / zip_name
                if sha512_b64(zip_path) != entry["sha512"] or str(zip_path.stat().st_size) != entry["size"]:
                    raise ValueError("The feed does not match the archive it names; nothing removed")
                feed_goes = True
    steps = ([feed_name] if feed_goes else []) + ([zip_name] if zip_name in before else [])
    if not steps:
        raise ValueError("The target holds nothing for this Mac bridge version; nothing to detach")
    removed = []
    for name in steps:
        try:
            request("DELETE", f"repos/{BRIDGE_DESTINATION}/releases/assets/{items[name]['id']}")
        except Exception as error:
            done = ", ".join(removed) if removed else "none"
            raise ValueError(f"Deleting {name} failed ({type(error).__name__}); already removed: {done}. Nothing else was touched") \
                from None
        removed.append(name)
    after = _asset_digests(_published_release(target_tag, request))
    if any(name in after for name in removed):
        raise ValueError("A detached asset is still on the target")
    for name, recorded in before.items():
        if name not in removed and after.get(name) != recorded:
            raise ValueError(f"A pre-existing asset changed during the detach: {name}")
    return {"detached": removed}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("usage: bridge_release.py fetch|build|draft|fetch-mac|mac-pack|draft-mac|attach-mac|replace-mac|detach-mac", file=sys.stderr)
        return 2
    env = dict(os.environ)
    try:
        command = argv[0]
        if command == "fetch":
            names = fetch(env.get("TAG", ""), env.get("APP_RELEASE_REPOSITORY", ""), env["BRIDGE_INPUT_DIR"])
            print("Verified Go release inputs: " + ", ".join(names))
        elif command == "build":
            files = build(env)
            print("Built bridge outputs: " + ", ".join(sorted(p.name for p in files.values())))
        elif command == "draft":
            result = draft(env.get("TAG", ""), env["BRIDGE_OUT_DIR"])
            print(f"Draft created in the bridge destination: {result['assets']}")
        elif command == "fetch-mac":
            names = fetch(env.get("TAG", ""), env.get("APP_RELEASE_REPOSITORY", ""), env["BRIDGE_INPUT_DIR"], platform=MAC_PLATFORM)
            print("Verified Go release inputs: " + ", ".join(names))
        elif command == "mac-pack":
            files = mac_pack(env)
            print("Packed Mac bridge outputs: " + ", ".join(sorted(p.name for p in files.values())))
        elif command == "draft-mac":
            result = draft(env.get("TAG", ""), env["BRIDGE_OUT_DIR"], platform=MAC_PLATFORM)
            print(f"Mac draft created in the bridge destination: {result['assets']}")
        elif command == "attach-mac":
            result = attach_mac(env.get("TAG", ""), env.get("TARGET_TAG", ""), env["BRIDGE_ATTACH_DIR"])
            print(f"Attached Mac bridge assets: {result['attached']}; kept {len(result['kept'])} existing asset(s) unchanged")
        elif command == "replace-mac":
            result = attach_mac(env.get("TAG", ""), env.get("TARGET_TAG", ""), env["BRIDGE_ATTACH_DIR"], replace=True)
            replaced = result["replaced"]
            if replaced:
                detail = (f"the replaced feed named {replaced['archive']} (sha512 {replaced['sha512']}, size {replaced['size']}); "
                          "that archive is kept")
            else:
                detail = "no feed was on the target (recovery: the archive was already there)"
            print(f"Replaced the Mac feed: uploaded {result['attached']}; {detail}")
        elif command == "detach-mac":
            result = detach_mac(env.get("TAG", ""), env.get("TARGET_TAG", ""))
            print(f"Detached Mac bridge assets: {result['detached']}")
        else:
            raise ValueError("unknown command")
        return 0
    except Exception as error:
        import traceback
        traceback.print_exc()
        print(f"Bridge release gate failed: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
