"""The Mac bridge: the copy-and-feed pack, the receipt gate, the draft guards, the attach/detach guards and the owner-gated workflows.

The Windows bridge's tests are in test_bridge_release.py and are not changed by this module. Everything here runs on fakes: no
network, no gh, no macOS tool. The runner check (bridge_mac_check.py) is exercised through its injected runner.
"""
import base64
import contextlib
import copy
import datetime as dt
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import bridge_mac_check
import bridge_release
from app_release_artifacts import RECEIPTS
from bridge_release import (BRIDGE_DESTINATION, MAC_PLATFORM, attach_mac, detach_mac, draft, feed_entries, fetch,
                            latest_mac_yml, mac_pack, parse_latest, verify_outputs)

TAG = "v0.20.6"
TAG_TARGET = "v0.18.0"
VALUE = "0.20.6"
ZIP = "Companion_0.20.6_darwin_arm64.zip"
SUMS = "SHA256SUMS-darwin-arm64.txt"
RECEIPT = RECEIPTS["darwin-arm64"][1]
BRIDGE_ZIP = "Companion-0.20.6-arm64-mac.zip"
BRIDGE_FEED = "latest-mac.yml"
MAC_TAG = "mac-bridge-v0.20.6"
STAMP = dt.datetime(2026, 12, 7, 9, 30, 0, tzinfo=dt.timezone.utc)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def app_zip_bytes(payload=b"signed-app-binary"):
    """A zip holding one .app, the shape the Go pipeline's Mac archive has."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("Companion.app/Contents/Info.plist", "<plist/>")
        archive.writestr("Companion.app/Contents/MacOS/Companion", payload)
    return buffer.getvalue()


def receipt_json(tag=TAG, platform="darwin-arm64", signing="signed-notarized", version=None, assets=None):
    value = version or tag[1:]
    return json.dumps({"schema": 1, "platform": platform, "tag": tag, "version": value, "signing": signing,
                       "source_sha": "a" * 40, "assets": assets or {}}, indent=2).encode()


def mac_go_release(receipts, zip_bytes):
    """The Go release's draft as GitHub serves it, with GitHub's digests, for a fetch on the Mac platform."""
    contents = {ZIP: zip_bytes, SUMS: f"{sha256(zip_bytes)}  {ZIP}\n".encode(), **receipts}
    assets = [{"name": n, "id": i, "digest": "sha256:" + sha256(c)} for i, (n, c) in enumerate(contents.items(), start=10)]
    release = {"tag_name": TAG, "draft": True, "assets": assets}

    def request(method, path):
        if "releases?" in path:
            return [release]
        raise AssertionError(path)

    def download(repository, asset_id, path):
        name = next(a["name"] for a in assets if a["id"] == asset_id)
        Path(path).write_bytes(contents[name])

    return request, download


def stage_mac_input(folder, zip_bytes=None, receipt=None, sums=None):
    """The fetch's output for a Mac release, written as the pack reads it."""
    zip_bytes = zip_bytes if zip_bytes is not None else app_zip_bytes()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ZIP).write_bytes(zip_bytes)
    (folder / SUMS).write_text(sums if sums is not None else f"{sha256(zip_bytes)}  {ZIP}\n", encoding="utf-8")
    (folder / RECEIPT).write_bytes(receipt if receipt is not None else
                                   receipt_json(assets={ZIP: sha256(zip_bytes), SUMS: "0" * 64}))
    return folder


class FakeFeed:
    """The feed repository's API: its metadata, the release listing, the latest release, and asset deletion."""

    def __init__(self, releases=(), latest="v0.18.0", repo=BRIDGE_DESTINATION):
        self.releases = copy.deepcopy(list(releases))
        self.latest = latest
        self.repo = repo
        self.calls = []

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path))
        if method == "DELETE" and path.startswith(f"repos/{self.repo}/releases/assets/"):
            asset_id = int(path.rsplit("/", 1)[1])
            for release in self.releases:
                release["assets"] = [a for a in release["assets"] if a["id"] != asset_id]
            return None
        if method != "GET":
            raise AssertionError(f"unexpected {method} {path}")
        if path == "repos/" + self.repo:
            return {"full_name": self.repo, "id": 1, "private": False, "archived": False, "disabled": False,
                    "owner": {"login": "AIOSCompanion"}, "visibility": "public", "permissions": {"push": True}}
        if path.startswith(f"repos/{self.repo}/releases/latest"):
            current = next((r for r in self.releases if r["tag_name"] == self.latest), None)
            return {"tag_name": self.latest, **({"assets": copy.deepcopy(current["assets"])} if current else {})}
        if path.startswith(f"repos/{self.repo}/releases?"):
            return copy.deepcopy(self.releases)
        raise AssertionError(f"unexpected GET {path}")

    def release(self, tag):
        return next(r for r in self.releases if r["tag_name"] == tag)

    def add_asset(self, tag, name, data, asset_id):
        self.release(tag)["assets"].append({"id": asset_id, "name": name, "digest": "sha256:" + sha256(data), "size": len(data)})


def published(tag, assets=(), release_id=1):
    return {"id": release_id, "tag_name": tag, "draft": False, "prerelease": False, "assets": list(assets)}


def asset(name, data, asset_id):
    return {"id": asset_id, "name": name, "digest": "sha256:" + sha256(data), "size": len(data)}


class MacPackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def pack(self, inp=None, out=None, extra=None):
        env = {"TAG": TAG, "BRIDGE_INPUT_DIR": str(inp or self.folder / "in"), "BRIDGE_OUT_DIR": str(out or self.folder / "out")}
        env.update(extra or {})
        return mac_pack(env, now=STAMP)

    def test_the_output_is_exactly_the_zip_and_the_feed(self):
        stage_mac_input(self.folder / "in")
        files = self.pack()
        self.assertEqual(sorted(p.name for p in (self.folder / "out").iterdir()), sorted([BRIDGE_ZIP, BRIDGE_FEED]))
        self.assertEqual(sorted(files), sorted([BRIDGE_ZIP, BRIDGE_FEED]))

    def test_the_zip_is_a_byte_identical_copy_of_the_verified_archive(self):
        zip_bytes = app_zip_bytes(b"the Go release's own signed bytes")
        stage_mac_input(self.folder / "in", zip_bytes=zip_bytes)
        self.pack()
        self.assertEqual((self.folder / "out" / BRIDGE_ZIP).read_bytes(), zip_bytes)

    def test_the_feed_is_the_electron_updater_format_with_a_relative_url(self):
        zip_bytes = app_zip_bytes()
        stage_mac_input(self.folder / "in", zip_bytes=zip_bytes)
        self.pack()
        text = (self.folder / "out" / BRIDGE_FEED).read_text(encoding="utf-8")
        loaded = yaml.safe_load(text)
        self.assertEqual(loaded["version"], VALUE)
        self.assertEqual(loaded["files"], [{"url": BRIDGE_ZIP, "sha512": loaded["sha512"], "size": len(zip_bytes)}])
        self.assertEqual(loaded["path"], BRIDGE_ZIP)
        self.assertEqual(loaded["sha512"], base64.b64encode(hashlib.sha512(zip_bytes).digest()).decode("ascii"))
        self.assertEqual(loaded["minimumSystemVersion"], "21.0.0")
        self.assertEqual(loaded["releaseDate"], "2026-12-07T09:30:00.000Z")
        self.assertNotIn("/", loaded["files"][0]["url"])
        self.assertEqual(parse_latest(text, extra=("minimumSystemVersion",))["minimumSystemVersion"], "21.0.0")

    def test_an_archive_the_checksum_list_does_not_name_is_refused(self):
        stage_mac_input(self.folder / "in", sums=f"{'0' * 64}  {ZIP}\n")
        with self.assertRaisesRegex(ValueError, "checksum list"):
            self.pack()

    def test_an_archive_that_the_receipt_digest_does_not_match_is_refused(self):
        zip_bytes = app_zip_bytes()
        stage_mac_input(self.folder / "in", zip_bytes=zip_bytes, receipt=receipt_json(assets={ZIP: "1" * 64}))
        with self.assertRaisesRegex(ValueError, "receipt records"):
            self.pack()

    def test_a_pack_that_holds_a_credential_is_refused(self):
        stage_mac_input(self.folder / "in")
        with self.assertRaises(ValueError):
            self.pack(extra={"PUBLISH_RELEASES_TOKEN": "x"})

    def test_a_pack_makes_no_network_call_and_runs_no_process(self):
        stage_mac_input(self.folder / "in")
        with patch.object(bridge_release, "api", side_effect=AssertionError("network")), \
                patch.object(subprocess, "run", side_effect=AssertionError("process")):
            self.pack()

    def test_a_non_empty_output_folder_is_refused(self):
        stage_mac_input(self.folder / "in")
        (self.folder / "out").mkdir()
        (self.folder / "out" / "left-over.txt").write_text("x")
        with self.assertRaises(ValueError):
            self.pack()

    def test_the_mac_output_rejects_an_extra_file(self):
        stage_mac_input(self.folder / "in")
        self.pack()
        (self.folder / "out" / "payload.zip").write_bytes(b"x")
        with self.assertRaises(ValueError):
            verify_outputs(self.folder / "out", VALUE, platform=MAC_PLATFORM)

    def test_the_mac_output_rejects_a_feed_with_the_wrong_minimum_system_version(self):
        stage_mac_input(self.folder / "in")
        self.pack()
        feed = self.folder / "out" / BRIDGE_FEED
        feed.write_text(feed.read_text().replace("minimumSystemVersion: 21.0.0", "minimumSystemVersion: 99.0.0"))
        with self.assertRaises(ValueError):
            verify_outputs(self.folder / "out", VALUE, platform=MAC_PLATFORM)

    def test_the_mac_output_rejects_a_feed_that_does_not_carry_the_archive_hash(self):
        stage_mac_input(self.folder / "in")
        self.pack()
        (self.folder / "out" / BRIDGE_ZIP).write_bytes(app_zip_bytes(b"other bytes of the same kind"))
        with self.assertRaises(ValueError):
            verify_outputs(self.folder / "out", VALUE, platform=MAC_PLATFORM)


class MacReceiptGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def fetch_with(self, receipt, extra_receipts=None):
        zip_bytes = app_zip_bytes()
        receipts = {RECEIPT: receipt, **(extra_receipts or {})}
        request, download = mac_go_release(receipts, zip_bytes)
        return fetch(TAG, "AIOSCompanion/companion-app-releases", self.folder / "in", request, download, platform=MAC_PLATFORM)

    def test_a_signed_notarised_receipt_for_this_release_is_taken(self):
        names = self.fetch_with(receipt_json())
        self.assertEqual(names, [ZIP, RECEIPT, SUMS])

    def test_an_unsigned_receipt_is_refused(self):
        with self.assertRaisesRegex(ValueError, "signed-notarized"):
            self.fetch_with(receipt_json(signing="unsigned-test"))

    def test_a_receipt_for_another_platform_is_refused(self):
        with self.assertRaisesRegex(ValueError, "darwin-arm64"):
            self.fetch_with(receipt_json(platform="windows-amd64"))

    def test_a_receipt_for_another_tag_is_refused_as_naming_no_release(self):
        with self.assertRaisesRegex(ValueError, "No Go release receipt names v0.20.6"):
            self.fetch_with(receipt_json(tag="v0.20.5"))

    def test_a_receipt_whose_version_is_another_is_refused(self):
        with self.assertRaisesRegex(ValueError, "No Go release receipt names"):
            self.fetch_with(receipt_json(version="0.20.5"))

    def test_a_windows_receipt_is_never_taken_for_the_mac_release(self):
        # Only a Windows receipt is published for this tag: the Mac fetch looks only at the Mac receipt names and refuses.
        zip_bytes = app_zip_bytes()
        request, download = mac_go_release({"companion-release-windows-amd64.json": receipt_json(platform="windows-amd64")},
                                           zip_bytes)
        with self.assertRaisesRegex(ValueError, "No Go release receipt names"):
            fetch(TAG, "AIOSCompanion/companion-app-releases", self.folder / "in", request, download, platform=MAC_PLATFORM)

    def test_an_unreadable_mac_receipt_is_refused_rather_than_skipped(self):
        with self.assertRaisesRegex(ValueError, "is not a readable receipt"):
            self.fetch_with(b"not json")


class MacDraftTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.out = self.folder / "out"
        stage_mac_input(self.folder / "in")
        env = {"TAG": TAG, "BRIDGE_INPUT_DIR": str(self.folder / "in"), "BRIDGE_OUT_DIR": str(self.out)}
        mac_pack(env, now=STAMP)

    def tearDown(self):
        self.tmp.cleanup()

    def creating(self, feed, created):
        def create(args, **kwargs):
            created["args"] = args
            paths = [Path(a) for a in args if os.path.isfile(a)]
            feed.releases.append({"id": 7, "tag_name": args[3], "draft": True, "prerelease": False,
                                  "assets": [asset(p.name, p.read_bytes(), 70 + i) for i, p in enumerate(paths)]})
            return subprocess.CompletedProcess(args, 0)
        return create

    def test_the_draft_is_under_the_mac_tag_and_title_and_never_the_version_tag(self):
        feed, created = FakeFeed(latest="v0.18.0"), {}
        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}):
            result = draft(TAG, self.out, feed, self.creating(feed, created), platform=MAC_PLATFORM)
        args = created["args"]
        self.assertEqual(args[3], MAC_TAG)
        self.assertNotIn("v0.20.6", args)
        self.assertEqual(args[args.index("--title") + 1], "Mac bridge 0.20.6")
        self.assertIn("--draft", args)
        self.assertNotIn("--latest", args)
        self.assertEqual(result["assets"], sorted([BRIDGE_ZIP, BRIDGE_FEED]))
        self.assertTrue(all(method == "GET" for method, _ in feed.calls))

    def test_a_mac_draft_already_present_blocks_a_second_one(self):
        feed = FakeFeed(releases=[{"id": 3, "tag_name": MAC_TAG, "draft": True, "assets": []}])
        with self.assertRaisesRegex(ValueError, "already has a release"):
            draft(TAG, self.out, feed, lambda *a, **k: self.fail("must not create"), platform=MAC_PLATFORM)

    def test_a_published_mac_release_blocks_a_new_draft(self):
        feed = FakeFeed(releases=[published(MAC_TAG)])
        with self.assertRaisesRegex(ValueError, "already has a release"):
            draft(TAG, self.out, feed, lambda *a, **k: self.fail("must not create"), platform=MAC_PLATFORM)

    def test_a_windows_draft_for_the_same_version_does_not_block_the_mac_draft(self):
        feed = FakeFeed(releases=[{"id": 4, "tag_name": "v0.20.6", "draft": True, "assets": []}])
        created = {}
        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}):
            draft(TAG, self.out, feed, self.creating(feed, created), platform=MAC_PLATFORM)
        self.assertEqual(created["args"][3], MAC_TAG)

    def test_a_change_to_the_latest_release_during_the_draft_is_refused(self):
        feed = FakeFeed(latest="v0.18.0")

        def create(args, **kwargs):
            self.creating(feed, {})(args, **kwargs)
            feed.latest = "v0.20.6"
            return subprocess.CompletedProcess(args, 0)

        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}), \
                self.assertRaisesRegex(ValueError, f"latest published release changed.*{MAC_TAG} \\(id 7\\) was created and can be deleted"):
            draft(TAG, self.out, feed, create, platform=MAC_PLATFORM)

    def test_a_created_release_that_is_not_a_draft_is_refused(self):
        feed = FakeFeed()

        def create(args, **kwargs):
            paths = [Path(a) for a in args if os.path.isfile(a)]
            feed.releases.append({"id": 8, "tag_name": MAC_TAG, "draft": False, "prerelease": False,
                                  "assets": [asset(p.name, p.read_bytes(), 80 + i) for i, p in enumerate(paths)]})
            return subprocess.CompletedProcess(args, 0)

        # single_draft refuses a published release under this tag before the draft check runs, so the refusal names that.
        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}), self.assertRaisesRegex(ValueError, "published release already carries"):
            draft(TAG, self.out, feed, create, platform=MAC_PLATFORM)

    def test_a_failed_create_that_left_a_draft_names_it_by_tag_and_id_and_keeps_the_gh_error(self):
        feed = FakeFeed()

        def create(args, **kwargs):
            feed.releases.append({"id": 11, "tag_name": MAC_TAG, "draft": True, "prerelease": False, "assets": []})
            return subprocess.CompletedProcess(args, 1, stderr=b"HTTP 422: Validation Failed: tag already exists")

        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}), \
                self.assertRaisesRegex(RuntimeError, r"gh release create failed with exit 1\. The draft mac-bridge-v0\.20\.6 "
                                                     r"\(id 11\) was created and can be deleted") as refused:
            draft(TAG, self.out, feed, create, platform=MAC_PLATFORM)
        self.assertIn("gh's stderr, last 500 bytes: HTTP 422: Validation Failed: tag already exists", str(refused.exception))

    def test_a_failed_create_whose_partial_release_is_published_says_do_not_delete(self):
        feed = FakeFeed()

        def create(args, **kwargs):
            feed.releases.append({"id": 12, "tag_name": MAC_TAG, "draft": False, "prerelease": False, "assets": []})
            return subprocess.CompletedProcess(args, 1, stderr=b"boom")

        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}), \
                self.assertRaisesRegex(RuntimeError, r"The release mac-bridge-v0\.20\.6 \(id 12\) is published; do NOT delete it"):
            draft(TAG, self.out, feed, create, platform=MAC_PLATFORM)

    def test_a_failed_create_with_an_unreadable_destination_names_the_tag_and_drops_the_query_error(self):
        state = {"created": False}
        feed = FakeFeed()

        def create(args, **kwargs):
            state["created"] = True
            return subprocess.CompletedProcess(args, 1, stderr=b"create failed")

        def request(method, path, payload=None):
            if state["created"] and "releases?" in path:
                raise RuntimeError("secret response body from GitHub")
            return feed(method, path, payload)

        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}), \
                self.assertRaisesRegex(RuntimeError, r"could not be checked for a leftover draft \(tag mac-bridge-v0\.20\.6\)") as refused:
            draft(TAG, self.out, request, create, platform=MAC_PLATFORM)
        self.assertNotIn("secret response body", str(refused.exception))
        self.assertIn("gh's stderr, last 500 bytes: create failed", str(refused.exception))

    def test_a_failed_create_with_no_draft_left_says_so(self):
        feed = FakeFeed()

        def create(args, **kwargs):
            return subprocess.CompletedProcess(args, 1)

        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}), \
                self.assertRaisesRegex(RuntimeError, r"gh release create failed with exit 1\. No draft was left behind\."):
            draft(TAG, self.out, feed, create, platform=MAC_PLATFORM)

    def test_a_created_draft_that_is_a_prerelease_names_the_draft_by_tag_and_id(self):
        feed = FakeFeed()

        def create(args, **kwargs):
            paths = [Path(a) for a in args if os.path.isfile(a)]
            feed.releases.append({"id": 8, "tag_name": MAC_TAG, "draft": True, "prerelease": True,
                                  "assets": [asset(p.name, p.read_bytes(), 80 + i) for i, p in enumerate(paths)]})
            return subprocess.CompletedProcess(args, 0)

        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}), \
                self.assertRaisesRegex(ValueError, r"not an unpublished draft.*draft mac-bridge-v0\.20\.6 \(id 8\) was created"):
            draft(TAG, self.out, feed, create, platform=MAC_PLATFORM)

    def test_a_draft_asset_whose_digest_differs_from_the_output_is_refused(self):
        feed = FakeFeed()

        def create(args, **kwargs):
            paths = [Path(a) for a in args if os.path.isfile(a)]
            feed.releases.append({"id": 9, "tag_name": MAC_TAG, "draft": True, "prerelease": False,
                                  "assets": [asset(p.name, b"tampered", 90 + i) for i, p in enumerate(paths)]})
            return subprocess.CompletedProcess(args, 0)

        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}), \
                self.assertRaisesRegex(ValueError, r"does not match the verified output.*draft mac-bridge-v0\.20\.6 \(id 9\) was created"):
            draft(TAG, self.out, feed, create, platform=MAC_PLATFORM)

    def test_the_draft_is_refused_without_the_publishing_credential(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GH_TOKEN", None)
            with self.assertRaisesRegex(ValueError, "publishing credential"):
                draft(TAG, self.out, FakeFeed(), lambda *a, **k: self.fail("must not create"), platform=MAC_PLATFORM)


# The public 0.18.0 feed as GitHub serves it (curl -sL .../releases/download/v0.18.0/latest-mac.yml). It is unindented, and
# lists the zip and a dmg. No secret is involved.
REAL_0_18_0_FEED = """version: 0.18.0
files:
- url: Companion-0.18.0-arm64-mac.zip
  sha512: wV9w1RKKgb3eHsU2YaYMSfEVy+N/R0P2na1E8KRHcFOfxWNTDUCEKFI1i3chNA9lzKuMUKabL2eF5cHP1xomJw==
  size: 537999875
- url: Companion-0.18.0-arm64.dmg
  sha512: xHyyzhaGdYZxZVk+OBfvtIy1BR/UrF/dIrTP/cxPfjwjFsutj20+4kEDL5J95asW9XLXDJsqM9UBvPnA3AJgmg==
  size: 547339739
path: Companion-0.18.0-arm64-mac.zip
sha512: wV9w1RKKgb3eHsU2YaYMSfEVy+N/R0P2na1E8KRHcFOfxWNTDUCEKFI1i3chNA9lzKuMUKabL2eF5cHP1xomJw==
releaseDate: '2026-11-15T03:54:59.745Z'
minimumSystemVersion: 21.0.0
"""
OLD_ZIP = "Companion-0.19.0-arm64-mac.zip"


class AttachDetachTests(unittest.TestCase):
    """The feed steps. attach and replace need the target to be the current latest release; detach accepts any published one.

    The fake GitHub keeps every asset's bytes (self.blobs), so a download returns what GitHub would serve, and an upload follows
    gh's rules: a name that exists is refused unless --clobber is given."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.blobs = {}
        self.zip_bytes = app_zip_bytes()
        self.feed_bytes = latest_yml_bytes(self.zip_bytes)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, data, asset_id):
        self.blobs[asset_id] = data
        return asset(name, data, asset_id)

    def download(self, repository, asset_id, path):
        Path(path).write_bytes(self.blobs[asset_id])

    def target_assets(self, extra=()):
        """The target's assets: the old Windows pair (ids 200, 201) plus the given (name, data, id) Mac assets."""
        assets = [self.put(n, d, 200 + i) for i, (n, d) in enumerate({"Companion-Setup-x64-0.18.0.exe": b"windows-installer",
                                                                    "latest.yml": b"windows-feed"}.items())]
        return assets + [self.put(n, d, i) for n, d, i in extra]

    def healthy_draft(self):
        return [self.put(BRIDGE_ZIP, self.zip_bytes, 101), self.put(BRIDGE_FEED, self.feed_bytes, 102)]

    def feed(self, draft_assets=None, target_assets=None, latest=TAG_TARGET, target_draft=False):
        draft_assets = self.healthy_draft() if draft_assets is None else draft_assets
        target_assets = self.target_assets() if target_assets is None else target_assets
        releases = [{"id": 3, "tag_name": MAC_TAG, "draft": True, "prerelease": False, "assets": draft_assets},
                    {"id": 4, "tag_name": TAG_TARGET, "draft": target_draft, "prerelease": False, "assets": target_assets}]
        return FakeFeed(releases=releases, latest=latest)

    def uploader(self, feed, log, after=None, fail_on=None, fail_after=None):
        """gh's rules: a name that exists is refused unless --clobber. --clobber removes the old asset first, and then the upload
        can still fail: fail_on fails before anything lands (the old asset is gone with --clobber); fail_after lands the asset and
        then reports failure, as gh can."""
        def upload(repository, tag, path, clobber=False):
            name, data = Path(path).name, Path(path).read_bytes()
            release = feed.release(tag)
            if any(a["name"] == name for a in release["assets"]) and not clobber:
                raise RuntimeError("gh release upload failed with exit 1: asset exists")
            release["assets"] = [a for a in release["assets"] if a["name"] != name]
            if name == fail_on:
                raise RuntimeError("gh release upload failed with exit 1: network")
            self.blobs[300 + len(log)] = data
            feed.add_asset(tag, name, data, 300 + len(log))
            if name == fail_after:
                raise RuntimeError("gh release upload failed after the asset landed")
            log.append((name, clobber))
            if after:
                after(feed)
        return upload

    def attach(self, feed, log=None, after=None, replace=False, fail_on=None, folder="attach", download=None, fail_after=None):
        log = [] if log is None else log
        result = attach_mac(TAG, TAG_TARGET, self.folder / folder, feed, download or self.download,
                            self.uploader(feed, log, after, fail_on, fail_after), replace=replace)
        return result, log

    def deletes(self, feed):
        return [path for method, path in feed.calls if method == "DELETE"]

    def test_attach_uploads_the_zip_first_and_the_feed_last_and_keeps_the_old_assets(self):
        feed = self.feed()
        result, log = self.attach(feed)
        self.assertEqual(log, [(BRIDGE_ZIP, False), (BRIDGE_FEED, False)])
        self.assertEqual(result["attached"], [BRIDGE_ZIP, BRIDGE_FEED])
        self.assertIsNone(result["replaced"])
        self.assertEqual(sorted(result["kept"]), ["Companion-Setup-x64-0.18.0.exe", "latest.yml"])
        names = sorted(a["name"] for a in feed.release(TAG_TARGET)["assets"])
        self.assertEqual(names, sorted(["Companion-Setup-x64-0.18.0.exe", "latest.yml", BRIDGE_ZIP, BRIDGE_FEED]))

    def test_attach_refuses_a_target_that_is_not_the_current_latest_release_before_any_upload(self):
        feed = self.feed(latest="v0.17.0")
        result_log = []
        with self.assertRaisesRegex(ValueError, "current latest published release"):
            self.attach(feed, log=result_log)
        self.assertEqual(result_log, [])

    def test_attach_refuses_a_target_that_is_still_a_draft(self):
        with self.assertRaisesRegex(ValueError, "exactly one published release"):
            self.attach(self.feed(target_draft=True))

    def test_attach_refuses_a_name_the_target_holds_and_points_to_replace(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_FEED, b"earlier", 9)]))
        log = []
        with self.assertRaisesRegex(ValueError, "use replace"):
            self.attach(feed, log=log)
        self.assertEqual(log, [])

    def test_attach_refuses_a_draft_with_any_asset_beyond_the_two(self):
        feed = self.feed(draft_assets=[*self.healthy_draft(), self.put("extra.txt", b"x", 103)])
        with self.assertRaisesRegex(ValueError, "exactly"):
            self.attach(feed)

    def test_attach_refuses_when_there_is_no_mac_draft(self):
        feed = self.feed()
        feed.releases = [r for r in feed.releases if r["tag_name"] != MAC_TAG]
        with self.assertRaisesRegex(ValueError, "No Mac bridge draft"):
            self.attach(feed)

    def test_attach_refuses_a_draft_asset_that_does_not_match_its_digest(self):
        feed = self.feed()
        with self.assertRaisesRegex(ValueError, "does not match the digest"):
            attach_mac(TAG, TAG_TARGET, self.folder / "attach", feed, lambda r, i, p: Path(p).write_bytes(b"tampered"),
                       self.uploader(feed, []))

    def test_attach_refuses_an_existing_asset_without_a_sha256_digest(self):
        feed = self.feed(target_assets=[{"id": 5, "name": "old.bin", "digest": None, "size": 1}])
        with self.assertRaisesRegex(ValueError, "no usable sha256 digest"):
            self.attach(feed)

    def test_attach_refuses_a_non_empty_folder(self):
        feed = self.feed()
        (self.folder / "attach").mkdir()
        (self.folder / "attach" / "stale").write_text("x")
        with self.assertRaises(ValueError):
            self.attach(feed)

    def test_a_pre_existing_asset_digest_that_changes_during_the_attach_is_refused_and_says_what_was_left(self):
        def drift(feed_now):
            feed_now.release(TAG_TARGET)["assets"][0]["digest"] = "sha256:" + sha256(b"changed by someone else")
        feed = self.feed()
        with self.assertRaisesRegex(ValueError, "pre-existing asset changed") as refused:
            self.attach(feed, after=drift)
        self.assertIn(f"left on {TAG_TARGET}: {BRIDGE_ZIP}, {BRIDGE_FEED}", str(refused.exception))

    def test_a_feed_that_landed_and_still_reported_failure_is_listed_as_present(self):
        old_zip = b"previous Mac archive"
        old_feed = latest_mac_yml("0.19.0", OLD_ZIP, base64.b64encode(hashlib.sha512(old_zip).digest()).decode("ascii"),
                                  len(old_zip), "2026-11-20T00:00:00.000Z").encode()
        feed = self.feed(target_assets=self.target_assets([(OLD_ZIP, old_zip, 210), (BRIDGE_FEED, old_feed, 211)]))
        with self.assertRaisesRegex(ValueError, "may be live or missing") as refused:
            self.attach(feed, replace=True, fail_after=BRIDGE_FEED)
        message = str(refused.exception)
        # The new feed is there even though gh reported failure: the read-back lists it, so the owner does not mistake it for missing.
        self.assertIn(f"Bridge assets on {TAG_TARGET} now: {BRIDGE_ZIP}, {BRIDGE_FEED}.", message)
        names = {a["name"]: a["digest"] for a in feed.release(TAG_TARGET)["assets"]}
        self.assertEqual(names[BRIDGE_FEED], "sha256:" + sha256(self.feed_bytes))

    def test_an_upload_failure_with_an_unreadable_target_says_the_listing_is_unverified(self):
        feed = self.feed()
        state = {"failed": False}

        def upload(repository, tag, path, clobber=False):
            state["failed"] = True
            raise RuntimeError("network")

        def request(method, path, payload=None):
            if state["failed"] and "releases?" in path:
                raise RuntimeError("the target cannot be read")
            return feed(method, path, payload)
        with self.assertRaisesRegex(ValueError, r"unverified \(the target could not be re-read; this run started none\)"):
            attach_mac(TAG, TAG_TARGET, self.folder / "attach", request, self.download, upload)

    def test_latest_moving_after_the_archive_upload_aborts_before_the_feed_and_names_the_archive(self):
        def move(feed_now):
            feed_now.latest = "v0.20.0"
        feed = self.feed()
        log = []
        with self.assertRaisesRegex(ValueError, "current latest published release") as refused:
            self.attach(feed, log=log, after=move)
        self.assertEqual(log, [(BRIDGE_ZIP, False)])
        self.assertNotIn(BRIDGE_FEED, [a["name"] for a in feed.release(TAG_TARGET)["assets"]])
        self.assertIn(f"left on {TAG_TARGET}: {BRIDGE_ZIP}.", str(refused.exception))
        self.assertIn("detach", str(refused.exception))

    def test_latest_moving_after_the_feed_upload_names_both_assets_left_behind(self):
        uploads = []

        def move_after_second(feed_now):
            uploads.append(1)
            if len(uploads) == 2:
                feed_now.latest = "v0.20.0"
        feed = self.feed()
        with self.assertRaisesRegex(ValueError, "current latest published release") as refused:
            self.attach(feed, after=move_after_second)
        self.assertIn(f"left on {TAG_TARGET}: {BRIDGE_ZIP}, {BRIDGE_FEED}", str(refused.exception))

    def test_replace_adds_the_new_zip_clobbers_the_feed_and_keeps_the_old_archive(self):
        old_zip = b"previous Mac archive"
        old_feed = latest_mac_yml("0.19.0", OLD_ZIP, base64.b64encode(hashlib.sha512(old_zip).digest()).decode("ascii"),
                                  len(old_zip), "2026-11-20T00:00:00.000Z").encode()
        feed = self.feed(target_assets=self.target_assets([(OLD_ZIP, old_zip, 210), (BRIDGE_FEED, old_feed, 211)]))
        result, log = self.attach(feed, replace=True)
        self.assertEqual(log, [(BRIDGE_ZIP, False), (BRIDGE_FEED, True)])
        self.assertEqual(result["replaced"], {"archive": OLD_ZIP,
                                              "sha512": base64.b64encode(hashlib.sha512(old_zip).digest()).decode("ascii"),
                                              "size": str(len(old_zip))})
        names = {a["name"]: a["digest"] for a in feed.release(TAG_TARGET)["assets"]}
        self.assertIn(OLD_ZIP, names)
        self.assertEqual(names[BRIDGE_FEED], "sha256:" + sha256(self.feed_bytes))
        self.assertEqual(names[BRIDGE_ZIP], "sha256:" + sha256(self.zip_bytes))

    def test_replace_reads_the_0_18_0_feed_shape_it_is_given(self):
        feed = self.feed(target_assets=self.target_assets([("Companion-0.18.0-arm64-mac.zip", b"x", 210),
                                                           (BRIDGE_FEED, REAL_0_18_0_FEED.encode(), 211)]))
        result, _ = self.attach(feed, replace=True)
        self.assertEqual(result["replaced"]["archive"], "Companion-0.18.0-arm64-mac.zip")
        self.assertEqual(result["replaced"]["size"], "537999875")

    def test_replace_needs_an_existing_feed_on_the_target(self):
        with self.assertRaisesRegex(ValueError, "replace needs an existing latest-mac.yml"):
            self.attach(self.feed(), replace=True)

    def test_replace_refuses_an_archive_with_this_name_and_other_bytes(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, b"same name, other bytes", 210), (BRIDGE_FEED, b"feed", 211)]))
        log = []
        with self.assertRaisesRegex(ValueError, "not the draft's; nothing uploaded"):
            self.attach(feed, log=log, replace=True)
        self.assertEqual(log, [])

    def test_the_archive_changing_before_the_feed_upload_aborts_before_the_feed(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 210)]))

        def download(repository, asset_id, path):
            if asset_id == 101:  # the draft's archive is read before any upload; the target's archive changes here
                next(a for a in feed.release(TAG_TARGET)["assets"] if a["name"] == BRIDGE_ZIP)["digest"] = \
                    "sha256:" + sha256(b"replaced by someone else")
            self.download(repository, asset_id, path)
        log = []
        with self.assertRaisesRegex(ValueError, "is missing or is not the draft's before the feed upload") as refused:
            self.attach(feed, log=log, replace=True, download=download)
        self.assertEqual(log, [])
        self.assertNotIn(BRIDGE_FEED, [a["name"] for a in feed.release(TAG_TARGET)["assets"]])
        self.assertIn(f"left on {TAG_TARGET}: none.", str(refused.exception))

    def test_a_draft_archive_without_a_sha256_digest_is_refused_by_name_not_with_a_key_error(self):
        draft_zip = asset(BRIDGE_ZIP, self.zip_bytes, 101)
        draft_zip["digest"] = None
        feed = self.feed(draft_assets=[draft_zip, self.put(BRIDGE_FEED, self.feed_bytes, 102)],
                         target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 210)]))
        with self.assertRaisesRegex(ValueError, "has no sha256 digest to compare with"):
            self.attach(feed, replace=True)

    def test_replace_recovers_when_the_archive_is_there_with_the_draft_digest_and_the_feed_is_not(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 210)]))
        result, log = self.attach(feed, replace=True)
        self.assertEqual(log, [(BRIDGE_FEED, False)])
        self.assertTrue(result["recovered"])
        self.assertIsNone(result["replaced"])
        names = {a["name"]: a["digest"] for a in feed.release(TAG_TARGET)["assets"]}
        self.assertEqual(names[BRIDGE_FEED], "sha256:" + sha256(self.feed_bytes))

    def test_a_clobber_upload_that_fails_says_the_feed_is_missing_and_a_rerun_recovers_it(self):
        old_zip = b"previous Mac archive"
        old_feed = latest_mac_yml("0.19.0", OLD_ZIP, base64.b64encode(hashlib.sha512(old_zip).digest()).decode("ascii"),
                                  len(old_zip), "2026-11-20T00:00:00.000Z").encode()
        feed = self.feed(target_assets=self.target_assets([(OLD_ZIP, old_zip, 210), (BRIDGE_FEED, old_feed, 211)]))
        with self.assertRaisesRegex(ValueError, "The feed may be live or missing") as refused:
            self.attach(feed, replace=True, fail_on=BRIDGE_FEED)
        message = str(refused.exception)
        self.assertIn(f"Bridge assets on {TAG_TARGET} now: {BRIDGE_ZIP}.", message)
        self.assertIn("Re-run replace-mac", message)
        self.assertIn("recovers either way", message)
        self.assertNotIn("MISSING", message)
        names = [a["name"] for a in feed.release(TAG_TARGET)["assets"]]
        self.assertIn(BRIDGE_ZIP, names)
        self.assertNotIn(BRIDGE_FEED, names)
        # The re-run the message names: the archive is there with the draft's digest, so only the feed is uploaded.
        result, log = self.attach(feed, replace=True, folder="attach-again")
        self.assertEqual(log, [(BRIDGE_FEED, False)])
        self.assertTrue(result["recovered"])

    def test_a_failure_while_checking_still_names_what_was_left(self):
        def lose_a_digest(feed_now):
            for item in feed_now.release(TAG_TARGET)["assets"]:
                if item["name"] == BRIDGE_ZIP:
                    item["digest"] = None
        feed = self.feed()
        log = []
        with self.assertRaisesRegex(ValueError, "A check around the uploads failed") as refused:
            self.attach(feed, log=log, after=lose_a_digest)
        # The lost digest is seen by the check before the feed upload, so the feed is never sent.
        self.assertEqual(log, [(BRIDGE_ZIP, False)])
        self.assertIn(f"left on {TAG_TARGET}: {BRIDGE_ZIP}.", str(refused.exception))

    def test_detach_removes_the_feed_first_then_the_archive_and_nothing_else(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 401), (BRIDGE_FEED, self.feed_bytes, 402)]))
        before = {a["name"]: a["digest"] for a in feed.release(TAG_TARGET)["assets"] if a["name"] not in (BRIDGE_ZIP, BRIDGE_FEED)}
        result = detach_mac(TAG, TAG_TARGET, feed, self.download)
        self.assertEqual(result["detached"], [BRIDGE_FEED, BRIDGE_ZIP])
        self.assertEqual(self.deletes(feed), [f"repos/{BRIDGE_DESTINATION}/releases/assets/402",
                                              f"repos/{BRIDGE_DESTINATION}/releases/assets/401"])
        after = {a["name"]: a["digest"] for a in feed.release(TAG_TARGET)["assets"]}
        self.assertEqual(after, before)

    def test_detach_accepts_a_published_release_that_is_no_longer_the_latest(self):
        feed = self.feed(latest="v0.19.0", target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 401),
                                                                             (BRIDGE_FEED, self.feed_bytes, 402)]))
        self.assertEqual(detach_mac(TAG, TAG_TARGET, feed, self.download)["detached"], [BRIDGE_FEED, BRIDGE_ZIP])

    def test_detach_refuses_a_draft_target(self):
        feed = self.feed(target_draft=True, target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 401)]))
        with self.assertRaisesRegex(ValueError, "exactly one published release"):
            detach_mac(TAG, TAG_TARGET, feed, self.download)
        self.assertEqual(self.deletes(feed), [])

    def test_detach_never_deletes_a_feed_that_names_another_archive(self):
        foreign = latest_mac_yml("0.19.0", OLD_ZIP, base64.b64encode(hashlib.sha512(b"x").digest()).decode("ascii"), 1,
                                 "2026-11-20T00:00:00.000Z").encode()
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 401), (BRIDGE_FEED, foreign, 402)]))
        self.assertEqual(detach_mac(TAG, TAG_TARGET, feed, self.download)["detached"], [BRIDGE_ZIP])
        self.assertEqual(self.deletes(feed), [f"repos/{BRIDGE_DESTINATION}/releases/assets/401"])
        self.assertIn(BRIDGE_FEED, [a["name"] for a in feed.release(TAG_TARGET)["assets"]])

    def test_detach_refuses_a_feed_whose_sha512_does_not_match_the_archive_it_names(self):
        wrong = latest_mac_yml(VALUE, BRIDGE_ZIP, base64.b64encode(hashlib.sha512(b"other").digest()).decode("ascii"),
                               len(self.zip_bytes), "2026-12-07T09:30:00.000Z").encode()
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 401), (BRIDGE_FEED, wrong, 402)]))
        with self.assertRaisesRegex(ValueError, "does not match the archive it names; nothing removed"):
            detach_mac(TAG, TAG_TARGET, feed, self.download)
        self.assertEqual(self.deletes(feed), [])

    def test_detach_refuses_a_feed_that_names_an_archive_the_target_does_not_hold(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_FEED, self.feed_bytes, 402)]))
        with self.assertRaisesRegex(ValueError, "nothing removed"):
            detach_mac(TAG, TAG_TARGET, feed, self.download)
        self.assertEqual(self.deletes(feed), [])

    def test_detach_takes_out_an_archive_left_alone_by_an_interrupted_attach(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 401)]))
        self.assertEqual(detach_mac(TAG, TAG_TARGET, feed, self.download)["detached"], [BRIDGE_ZIP])

    def test_detach_refuses_when_the_target_holds_nothing_for_this_version(self):
        feed = self.feed()
        with self.assertRaisesRegex(ValueError, "nothing to detach"):
            detach_mac(TAG, TAG_TARGET, feed, self.download)
        self.assertEqual(self.deletes(feed), [])


    def test_a_failed_delete_names_what_was_already_removed(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 401), (BRIDGE_FEED, self.feed_bytes, 402)]))

        def request(method, path, payload=None):
            if method == "DELETE" and path.endswith("/401"):
                raise RuntimeError("boom")
            return feed(method, path, payload)
        with self.assertRaisesRegex(ValueError, "Deleting Companion-0.20.6-arm64-mac.zip failed.*already removed: latest-mac.yml"):
            detach_mac(TAG, TAG_TARGET, request, self.download)

    def test_detach_checks_github_s_recorded_size_before_downloading_the_archive(self):
        feed = self.feed(target_assets=self.target_assets([(BRIDGE_ZIP, self.zip_bytes, 401), (BRIDGE_FEED, self.feed_bytes, 402)]))
        zip_entry = next(a for a in feed.release(TAG_TARGET)["assets"] if a["name"] == BRIDGE_ZIP)
        zip_entry["size"] = len(self.zip_bytes) + 1

        def download(repository, asset_id, path):
            if asset_id == 401:
                raise AssertionError("the archive must not be downloaded when its recorded size differs")
            self.download(repository, asset_id, path)
        with self.assertRaisesRegex(ValueError, "does not match the archive it names \\(size\\); nothing removed"):
            detach_mac(TAG, TAG_TARGET, feed, download)
        self.assertEqual(self.deletes(feed), [])


class FeedEntriesTests(unittest.TestCase):
    def test_the_real_0_18_0_feed_is_read_in_full(self):
        feed = feed_entries(REAL_0_18_0_FEED)
        self.assertEqual(feed["version"], "0.18.0")
        self.assertEqual(feed["path"], "Companion-0.18.0-arm64-mac.zip")
        self.assertEqual(feed["sha512"], "wV9w1RKKgb3eHsU2YaYMSfEVy+N/R0P2na1E8KRHcFOfxWNTDUCEKFI1i3chNA9lzKuMUKabL2eF5cHP1xomJw==")
        self.assertEqual([f["url"] for f in feed["files"]], ["Companion-0.18.0-arm64-mac.zip", "Companion-0.18.0-arm64.dmg"])
        self.assertEqual(feed["files"][0]["size"], "537999875")

    def test_the_bridge_own_feed_is_read(self):
        feed = feed_entries(latest_yml_bytes(b"zip").decode())
        self.assertEqual(feed["files"], [{"url": BRIDGE_ZIP, "sha512": feed["sha512"], "size": "3"}])

    def test_a_feed_that_repeats_a_top_level_key_is_refused_by_name(self):
        doubled = REAL_0_18_0_FEED.replace("path: Companion-0.18.0-arm64-mac.zip\n",
                                           "path: Companion-0.18.0-arm64-mac.zip\npath: Companion-0.19.0-arm64-mac.zip\n")
        with self.assertRaisesRegex(ValueError, "repeats the top-level key path"):
            feed_entries(doubled)

    def test_a_feed_that_repeats_a_key_inside_one_entry_is_refused_by_name(self):
        doubled = REAL_0_18_0_FEED.replace("  size: 537999875\n", "  size: 537999875\n  size: 1\n", 1)
        with self.assertRaisesRegex(ValueError, "repeats the key size in one entry"):
            feed_entries(doubled)

    def test_a_feed_without_a_version_or_with_an_entry_missing_its_size_is_refused(self):
        with self.assertRaisesRegex(ValueError, "not a readable feed"):
            feed_entries(REAL_0_18_0_FEED.replace("version: 0.18.0", "version: banana"))
        with self.assertRaisesRegex(ValueError, "not a readable feed"):
            feed_entries(REAL_0_18_0_FEED.replace("  size: 537999875\n", "", 1))


def latest_yml_bytes(zip_bytes):
    return latest_mac_yml(VALUE, BRIDGE_ZIP, base64.b64encode(hashlib.sha512(zip_bytes).digest()).decode("ascii"),
                          len(zip_bytes), "2026-12-07T09:30:00.000Z").encode()


class MacRunnerCheckTests(unittest.TestCase):
    """bridge_mac_check: the credential-free check on the runner. Its tools are injected, so these run anywhere."""

    REQUIREMENT = 'identifier "com.aios.companion" and anchor apple generic and certificate leaf[subject.OU] = "ABCDE12345"'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.calls = []
        bridge = self.folder / "bridge"
        bridge.mkdir()
        (bridge / "latest-mac.yml").write_text(latest_mac_yml(VALUE, BRIDGE_ZIP, "x" * 4, 1, "2026-12-07T09:30:00.000Z"),
                                               encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def make_app(self, work, name, identifier, short):
        app = Path(work) / name / "Companion.app"
        (app / "Contents").mkdir(parents=True, exist_ok=True)
        with open(app / "Contents" / "Info.plist", "wb") as target:
            plistlib.dump({"CFBundleIdentifier": identifier, "CFBundleShortVersionString": short}, target)
        return app

    def extract(self, identifier="com.aios.companion", short=VALUE):
        def extract(archive, work, name, runner):
            if name == "old":
                return self.make_app(work, name, "com.aios.companion", "0.18.0")
            return self.make_app(work, name, identifier, short)
        return extract

    def runner(self, fail=()):
        def run(args):
            self.calls.append(list(args))
            if args[:3] == ["codesign", "-d", "-r-"]:
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="designated => " + self.REQUIREMENT + "\n")
            failing = any(f in args for f in fail)
            return subprocess.CompletedProcess(args, 1 if failing else 0, stdout="", stderr="")
        return run

    def check(self, runner, identifier="com.aios.companion", short=VALUE):
        # The fixture archive is not the public 0.18.0 zip, so the pinned-archive check is exercised on its own below.
        with patch.object(bridge_mac_check, "pinned_old_zip", lambda path: None):
            return bridge_mac_check.check(self.folder / "bridge", VALUE, work=self.folder / "work", runner=runner,
                                          download=lambda work, run: Path(work) / "old.zip",
                                          extract=self.extract(identifier, short))

    def test_an_old_zip_that_is_not_the_pinned_archive_stops_before_any_extract(self):
        def small_download(work, runner):
            path = Path(work) / "old.zip"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"not the public archive")
            return path

        def extract_must_not_run(*args):
            raise AssertionError("nothing may be extracted from an archive that is not the pinned one")
        with self.assertRaisesRegex(RuntimeError, "not the pinned archive"):
            bridge_mac_check.check(self.folder / "bridge", VALUE, work=self.folder / "work", runner=self.runner(),
                                   download=small_download, extract=extract_must_not_run)

    def test_the_pinned_check_compares_size_and_sha512_of_the_file(self):
        path = self.folder / "archive.zip"
        path.write_bytes(b"abc")
        sha = base64.b64encode(hashlib.sha512(b"abc").digest()).decode("ascii")
        bridge_mac_check.pinned_old_zip(path, sha512=sha, size=3)
        with self.assertRaisesRegex(RuntimeError, "size"):
            bridge_mac_check.pinned_old_zip(path, sha512=sha, size=4)
        with self.assertRaisesRegex(RuntimeError, "sha512"):
            bridge_mac_check.pinned_old_zip(path, sha512=base64.b64encode(hashlib.sha512(b"abd").digest()).decode("ascii"), size=3)

    def test_every_check_passes_and_the_new_app_is_checked_against_the_old_requirement(self):
        results, requirement = self.check(self.runner())
        self.assertEqual(requirement, self.REQUIREMENT)
        self.assertTrue(all(passed for _, passed in results))
        self.assertEqual(len(results), 8)
        strict = ["codesign", "--verify", "--strict", "--deep", "-R=" + self.REQUIREMENT]
        self.assertTrue(any(call[:len(strict)] == strict for call in self.calls))

    def test_a_bridge_app_with_another_requirement_fails_that_check_only(self):
        results, _ = self.check(self.runner(fail={"-R=" + self.REQUIREMENT}))
        failed = [label for label, passed in results if not passed]
        self.assertEqual(failed, ["bridge app satisfies 0.18.0's designated requirement"])

    def test_gatekeeper_or_stapling_failures_are_reported_by_name(self):
        results, _ = self.check(self.runner(fail={"--assess"}))
        self.assertIn(("Gatekeeper accepts the bridge app", False), results)
        results, _ = self.check(self.runner(fail={"validate"}))
        self.assertIn(("notarisation ticket is stapled to the bridge app", False), results)

    def test_a_different_bundle_identifier_fails_the_identifier_check(self):
        results, _ = self.check(self.runner(), identifier="com.example.other")
        self.assertIn(("bridge bundle identifier matches 0.18.0", False), results)

    def test_a_bundle_whose_short_version_is_not_the_feed_version_fails_the_version_check(self):
        results, _ = self.check(self.runner(), short="0.20.5")
        self.assertIn(("bridge app version matches the feed version", False), results)
        self.assertEqual(sum(1 for _, passed in results if not passed), 1)

    def test_a_requirement_that_codesign_does_not_print_stops_the_run(self):
        def silent(args):
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        with self.assertRaisesRegex(RuntimeError, "designated requirement could not be read"):
            self.check(silent)

    def test_a_failed_download_stops_the_run_before_any_app_is_read(self):
        def no_download(work, runner):
            raise RuntimeError("the public 0.18.0 zip could not be downloaded")
        with self.assertRaisesRegex(RuntimeError, "could not be downloaded"):
            bridge_mac_check.check(self.folder / "bridge", VALUE, work=self.folder / "work", runner=self.runner(),
                                   download=no_download, extract=self.extract())

    def test_the_printed_output_is_only_pass_and_fail_lines_and_the_public_requirement(self):
        results = [("public 0.18.0 zip downloaded", True), ("Gatekeeper accepts the bridge app", False)]
        out = io.StringIO()
        with patch.object(bridge_mac_check, "check", return_value=(results, self.REQUIREMENT)), contextlib.redirect_stdout(out):
            code = bridge_mac_check.main(["--bridge-dir", str(self.folder / "bridge"), "--version", VALUE])
        lines = out.getvalue().splitlines()
        self.assertEqual(code, 1)
        self.assertEqual(lines, [f"Designated requirement of v0.18.0 (public): {self.REQUIREMENT}",
                                 "PASS public 0.18.0 zip downloaded", "FAIL Gatekeeper accepts the bridge app"])

    def test_an_exception_prints_a_fixed_message_without_its_text(self):
        out = io.StringIO()
        with patch.object(bridge_mac_check, "check", side_effect=RuntimeError("/secret/path leaked")), \
                contextlib.redirect_stdout(out):
            code = bridge_mac_check.main(["--bridge-dir", str(self.folder / "bridge"), "--version", VALUE])
        self.assertEqual(code, 1)
        self.assertNotIn("secret", out.getvalue())


WIN_VALUE = "0.21.0"


def windows_outputs(folder, value):
    """A Windows bridge's three outputs, as the Windows build writes them."""
    folder.mkdir(parents=True, exist_ok=True)
    name = f"Companion-Setup-x64-{value}.exe"
    installer = b"windows-installer-bytes"
    (folder / name).write_bytes(installer)
    (folder / f"{name}.blockmap").write_bytes(gzip.compress(json.dumps(
        {"version": 2, "files": [{"name": "file", "offset": 0, "checksums": ["AAAA"], "sizes": [1]}]}).encode()))
    sha = base64.b64encode(hashlib.sha512(installer).digest()).decode("ascii")
    (folder / "latest.yml").write_text(f"version: {value}\nfiles:\n  - url: {name}\n    sha512: {sha}\n    size: {len(installer)}\n"
                                       f"path: {name}\nsha512: {sha}\nreleaseDate: '2026-12-07T00:00:00.000Z'\n", encoding="utf-8")
    return folder


def serve(contents):
    """A download that serves the given bytes per asset id; a digest that differs from these bytes is drift."""
    def download(repository, asset_id, path):
        Path(path).write_bytes(contents[asset_id])
    return download


def windows_creating(feed, created):
    def create(args, **kwargs):
        created.setdefault("calls", []).append(args)
        paths = [Path(a) for a in args if os.path.isfile(a)]
        # Recorded here, while the files exist: a carry-over folder is removed once draft() returns.
        created["names"] = [p.name for p in paths]
        created["files"] = {p.name: p.read_bytes() for p in paths}
        feed.releases.append({"id": 70, "tag_name": args[3], "draft": True, "prerelease": False,
                              "assets": [asset(p.name, p.read_bytes(), 700 + i) for i, p in enumerate(paths)]})
        return subprocess.CompletedProcess(args, 0)
    return create


class CarryOverTests(unittest.TestCase):
    """A Windows draft carries the Mac feed of the current latest release over, so publishing it keeps latest-mac.yml."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.zip_bytes = app_zip_bytes()
        self.feed_bytes = latest_yml_bytes(self.zip_bytes)
        self.win_feed = b"windows-latest-yml"

    def tearDown(self):
        self.tmp.cleanup()

    def latest(self, assets):
        return FakeFeed(releases=[published("v0.20.0", assets=assets)], latest="v0.20.0")

    def draft_windows(self, feed, contents, created=None):
        created = {} if created is None else created
        out = windows_outputs(self.folder / "win", WIN_VALUE)
        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}):
            result = draft("v0.21.0", out, feed, windows_creating(feed, created), download=serve(contents))
        return result, created

    def healthy(self):
        assets = [asset("latest.yml", self.win_feed, 1), asset(BRIDGE_ZIP, self.zip_bytes, 2), asset(BRIDGE_FEED, self.feed_bytes, 3)]
        return assets, {1: self.win_feed, 2: self.zip_bytes, 3: self.feed_bytes}

    def test_the_windows_draft_carries_the_mac_pair_over_with_the_zip_before_the_feed(self):
        assets, contents = self.healthy()
        result, created = self.draft_windows(self.latest(assets), contents)
        names = created["names"]
        self.assertEqual(names[-2:], [BRIDGE_ZIP, BRIDGE_FEED])
        self.assertEqual(sorted(names[:-2]), sorted(p.name for p in (self.folder / "win").iterdir()))
        self.assertEqual(created["files"][BRIDGE_ZIP], self.zip_bytes)
        self.assertEqual(created["files"][BRIDGE_FEED], self.feed_bytes)
        self.assertIn(BRIDGE_ZIP, result["assets"])
        self.assertIn(BRIDGE_FEED, result["assets"])

    def test_a_latest_release_without_a_mac_feed_leaves_the_windows_draft_exactly_as_before(self):
        assets = [asset("latest.yml", self.win_feed, 1)]

        def no_download(*args):
            raise AssertionError("nothing is downloaded when there is no Mac feed")

        out = windows_outputs(self.folder / "win", WIN_VALUE)
        created = {}
        feed = self.latest(assets)
        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}):
            draft("v0.21.0", out, feed, windows_creating(feed, created), download=no_download)
        self.assertEqual(sorted(created["names"]), sorted(p.name for p in out.iterdir()))

    def test_digest_drift_on_the_carried_zip_refuses_the_draft_and_creates_nothing(self):
        assets, contents = self.healthy()
        # Same length as the served archive, other bytes: only the digest can tell them apart (a size would be caught first).
        assets[1] = asset(BRIDGE_ZIP, b"\x00" * len(self.zip_bytes), 2)
        feed = self.latest(assets)
        with self.assertRaisesRegex(ValueError, "does not match the digest"):
            self.draft_windows(feed, contents, created={})
        self.assertFalse([r for r in feed.releases if r["tag_name"] == "v0.21.0"])

    def test_a_feed_that_names_a_zip_the_release_does_not_hold_refuses_the_draft(self):
        assets = [asset("latest.yml", self.win_feed, 1), asset(BRIDGE_FEED, self.feed_bytes, 3)]
        contents = {1: self.win_feed, 3: self.feed_bytes}
        feed = self.latest(assets)
        with self.assertRaisesRegex(ValueError, "does not hold"):
            self.draft_windows(feed, contents, created={})
        self.assertFalse([r for r in feed.releases if r["tag_name"] == "v0.21.0"])

    def test_a_feed_whose_sha512_is_not_the_zips_refuses_the_draft(self):
        wrong = latest_mac_yml(VALUE, BRIDGE_ZIP, base64.b64encode(hashlib.sha512(b"other").digest()).decode("ascii"),
                               len(self.zip_bytes), "2026-12-07T09:30:00.000Z").encode()
        assets = [asset("latest.yml", self.win_feed, 1), asset(BRIDGE_ZIP, self.zip_bytes, 2), asset(BRIDGE_FEED, wrong, 3)]
        contents = {1: self.win_feed, 2: self.zip_bytes, 3: wrong}
        feed = self.latest(assets)
        with self.assertRaisesRegex(ValueError, "does not carry the archive's sha512"):
            self.draft_windows(feed, contents, created={})
        self.assertFalse([r for r in feed.releases if r["tag_name"] == "v0.21.0"])

    def test_a_malformed_mac_feed_refuses_the_draft(self):
        assets = [asset("latest.yml", self.win_feed, 1), asset(BRIDGE_FEED, b"not a feed", 3)]
        contents = {1: self.win_feed, 3: b"not a feed"}
        with self.assertRaisesRegex(ValueError, "not a readable feed"):
            self.draft_windows(self.latest(assets), contents, created={})

    def test_a_feed_in_the_0_18_0_shape_is_carried_over_verbatim_with_its_zip(self):
        # The real 0.18.0 layout: unindented '- url:' entries, and a second file (a dmg) that the carry does not take.
        zip_bytes = self.zip_bytes
        sha = base64.b64encode(hashlib.sha512(zip_bytes).digest()).decode("ascii")
        dmg_sha = base64.b64encode(hashlib.sha512(b"dmg").digest()).decode("ascii")
        shape = (f"version: {VALUE}\nfiles:\n- url: {BRIDGE_ZIP}\n  sha512: {sha}\n  size: {len(zip_bytes)}\n"
                 f"- url: Companion-{VALUE}-arm64.dmg\n  sha512: {dmg_sha}\n  size: 3\n"
                 f"path: {BRIDGE_ZIP}\nsha512: {sha}\nreleaseDate: '2026-12-07T09:30:00.000Z'\nminimumSystemVersion: 21.0.0\n").encode()
        assets = [asset("latest.yml", self.win_feed, 1), asset(BRIDGE_ZIP, zip_bytes, 2), asset(BRIDGE_FEED, shape, 3)]
        contents = {1: self.win_feed, 2: zip_bytes, 3: shape}
        result, created = self.draft_windows(self.latest(assets), contents)
        self.assertEqual(created["files"][BRIDGE_FEED], shape)
        self.assertEqual(created["files"][BRIDGE_ZIP], zip_bytes)
        self.assertIn(BRIDGE_FEED, result["assets"])

    def test_the_real_0_18_0_feed_is_read_and_its_archive_is_checked_not_refused_for_its_shape(self):
        # The fixture's zip is not this one, so the carry must stop at the archive check, not at reading the feed.
        assets = [asset("latest.yml", self.win_feed, 1), asset("Companion-0.18.0-arm64-mac.zip", self.zip_bytes, 2),
                  asset(BRIDGE_FEED, REAL_0_18_0_FEED.encode(), 3)]
        contents = {1: self.win_feed, 2: self.zip_bytes, 3: REAL_0_18_0_FEED.encode()}
        feed = self.latest(assets)
        with self.assertRaisesRegex(ValueError, "does not carry the archive's sha512 and size"):
            self.draft_windows(feed, contents, created={})
        self.assertFalse([r for r in feed.releases if r["tag_name"] == "v0.21.0"])

    def test_a_name_that_collides_with_a_windows_output_is_refused(self):
        carry = self.folder / "carry"
        carry.mkdir()
        assets = [asset("latest.yml", self.win_feed, 1), asset(BRIDGE_ZIP, self.zip_bytes, 2), asset(BRIDGE_FEED, self.feed_bytes, 3)]
        contents = {1: self.win_feed, 2: self.zip_bytes, 3: self.feed_bytes}
        with self.assertRaisesRegex(ValueError, "collide"):
            bridge_release.mac_feed_carryover({"assets": assets}, carry, {BRIDGE_ZIP}, serve(contents))

    def test_a_carried_feed_with_a_repeated_path_refuses_the_draft(self):
        doubled = self.feed_bytes.decode().replace("path:", "path: Companion-0.19.0-arm64-mac.zip\npath:", 1).encode()
        assets = [asset("latest.yml", self.win_feed, 1), asset(BRIDGE_ZIP, self.zip_bytes, 2), asset(BRIDGE_FEED, doubled, 3)]
        contents = {1: self.win_feed, 2: self.zip_bytes, 3: doubled}
        feed = self.latest(assets)
        with self.assertRaisesRegex(ValueError, "repeats the top-level key path"):
            self.draft_windows(feed, contents, created={})
        self.assertFalse([r for r in feed.releases if r["tag_name"] == "v0.21.0"])

    def test_a_mac_draft_never_carries_anything_over(self):
        assets, contents = self.healthy()
        feed = self.latest(assets)
        out = write_mac_pack(self.folder / "mac")
        created = {}
        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}):
            draft(TAG, out, feed, windows_creating(feed, created), platform=MAC_PLATFORM,
                  download=lambda *a: self.fail("no carry for the Mac draft"))
        self.assertEqual(sorted(created["names"]), sorted([BRIDGE_ZIP, BRIDGE_FEED]))


def write_mac_pack(folder):
    """A verified Mac output (the zip and feed the pack writes), for a draft under test."""
    inp = folder.parent / "mac-in"
    stage_mac_input(inp)
    env = {"TAG": TAG, "BRIDGE_INPUT_DIR": str(inp), "BRIDGE_OUT_DIR": str(folder)}
    mac_pack(env, now=STAMP)
    return folder


class ReplaceReportTests(unittest.TestCase):
    def test_the_replace_command_prints_the_replaced_feed_archive_sha512_and_size(self):
        result = {"attached": [BRIDGE_FEED], "kept": [], "replaced": {"archive": OLD_ZIP, "sha512": "abc==", "size": "42"},
                  "recovered": False}
        out = io.StringIO()
        env = {"TAG": TAG, "TARGET_TAG": TAG_TARGET, "BRIDGE_ATTACH_DIR": "unused"}
        with patch.dict(os.environ, env), patch.object(bridge_release, "attach_mac", return_value=result), \
                contextlib.redirect_stdout(out):
            code = bridge_release.main(["replace-mac"])
        self.assertEqual(code, 0)
        self.assertIn(f"the replaced feed named {OLD_ZIP} (sha512 abc==, size 42); that archive is kept", out.getvalue())

    def test_the_recovery_run_says_no_feed_was_replaced(self):
        result = {"attached": [BRIDGE_FEED], "kept": [], "replaced": None, "recovered": True}
        out = io.StringIO()
        env = {"TAG": TAG, "TARGET_TAG": TAG_TARGET, "BRIDGE_ATTACH_DIR": "unused"}
        with patch.dict(os.environ, env), patch.object(bridge_release, "attach_mac", return_value=result), \
                contextlib.redirect_stdout(out):
            bridge_release.main(["replace-mac"])
        self.assertIn("no feed was on the target", out.getvalue())


class MacWorkflowTests(unittest.TestCase):
    RELEASE = yaml.safe_load((ROOT / ".github/workflows/bridge-release.yml").read_text(encoding="utf-8"))
    FEED = yaml.safe_load((ROOT / ".github/workflows/bridge-mac-feed.yml").read_text(encoding="utf-8"))

    def trigger(self, workflow):
        return workflow.get("on", workflow.get(True))

    def test_every_workflow_file_parses(self):
        for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
            with self.subTest(path=path.name):
                self.assertIsInstance(yaml.safe_load(path.read_text(encoding="utf-8")), dict)

    def test_the_platform_input_defaults_to_windows_so_existing_dispatches_are_unchanged(self):
        inputs = self.trigger(self.RELEASE)["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["platform"]["default"], "windows")
        self.assertEqual(inputs["platform"]["options"], ["windows", "mac"])
        self.assertEqual(set(self.trigger(self.RELEASE)), {"workflow_dispatch"})

    def test_the_windows_job_runs_only_for_the_windows_platform_and_its_steps_are_unchanged(self):
        job = self.RELEASE["jobs"]["bridge-windows"]
        self.assertIn("inputs.platform == 'windows'", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertEqual(job["environment"], "release-signing")
        self.assertEqual(len(job["steps"]), 20)

    def test_the_mac_job_is_guarded_the_same_way_and_runs_on_macos_under_release_signing(self):
        job = self.RELEASE["jobs"]["bridge-mac"]
        self.assertIn("github.repository == 'AIOSCompanion/companion-builder'", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("inputs.platform == 'mac'", job["if"])
        self.assertEqual(job["runs-on"], "macos-15")
        self.assertEqual(job["environment"], "release-signing")

    def test_the_mac_job_order_is_fetch_then_pack_then_check_then_draft(self):
        steps = self.RELEASE["jobs"]["bridge-mac"]["steps"]

        def index(fragment):
            return next(i for i, step in enumerate(steps) if fragment in step.get("run", ""))
        self.assertLess(index('bridge_release.py" fetch-mac'), index('bridge_release.py" mac-pack'))
        self.assertLess(index('bridge_release.py" mac-pack'), index("bridge_mac_check.py"))
        self.assertLess(index("bridge_mac_check.py"), index('bridge_release.py" draft-mac'))

    def test_the_publishing_token_is_only_in_the_mac_fetch_and_draft_steps(self):
        steps = self.RELEASE["jobs"]["bridge-mac"]["steps"]
        holders = [step.get("name") for step in steps if "PUBLISH_RELEASES_TOKEN" in str(step.get("env", {}))]
        self.assertEqual(len(holders), 2)
        for step in steps:
            if "PUBLISH_RELEASES_TOKEN" in str(step.get("env", {})):
                self.assertTrue(any(c in step["run"] for c in ('bridge_release.py" fetch-mac', 'bridge_release.py" draft-mac')))

    def test_the_mac_check_and_pack_steps_hold_no_credential_but_the_read_only_token(self):
        steps = {step.get("name"): step for step in self.RELEASE["jobs"]["bridge-mac"]["steps"]}
        check = next(s for s in steps.values() if "bridge_mac_check.py" in s.get("run", ""))
        self.assertEqual(check["env"], {"GH_TOKEN": "${{ github.token }}"})
        pack = next(s for s in steps.values() if 'bridge_release.py" mac-pack' in s.get("run", ""))
        self.assertNotIn("env", pack)

    def test_the_mac_job_never_checks_out_private_source_or_builds_anything(self):
        text = str(self.RELEASE["jobs"]["bridge-mac"])
        self.assertNotIn('app_release.py" checkout', text)
        self.assertNotIn("setup-go", text)
        self.assertNotIn("package-bridge", text)

    def test_the_mac_job_never_publishes_edits_or_marks_a_release_latest(self):
        text = (ROOT / ".github/workflows/bridge-release.yml").read_text(encoding="utf-8")
        for forbidden in ("release edit", "--draft=false", "--latest", "--prerelease=false", "release publish", "release upload"):
            self.assertNotIn(forbidden, text)

    def test_the_feed_workflow_is_dispatch_only_and_owner_gated(self):
        self.assertEqual(set(self.trigger(self.FEED)), {"workflow_dispatch"})
        inputs = self.trigger(self.FEED)["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["action"]["options"], ["attach", "replace", "detach"])
        job = self.FEED["jobs"]["mac-feed"]
        self.assertEqual(job["environment"], "release-signing")
        self.assertEqual(job["timeout-minutes"], 60)  # a 540 MB download, hash and upload
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertEqual(self.FEED["permissions"], {"contents": "read"})

    def test_the_feed_workflow_uses_the_publishing_token_only_in_its_three_steps_and_never_publishes(self):
        text = (ROOT / ".github/workflows/bridge-mac-feed.yml").read_text(encoding="utf-8")
        steps = self.FEED["jobs"]["mac-feed"]["steps"]
        holders = [s for s in steps if "PUBLISH_RELEASES_TOKEN" in str(s.get("env", {}))]
        self.assertEqual(len(holders), 3)
        for step in holders:
            self.assertTrue(any(c in step["run"] for c in ("attach-mac", "replace-mac", "detach-mac")), step.get("name"))
        for forbidden in ("release edit", "--draft=false", "--latest", "--prerelease=false", "release publish", "release create"):
            self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
