from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch
import zipfile

import package_release as delivery


BASE = "1" * 40
TARGET = "2" * 40
OLDER = "3" * 40


def fake_git(changed, files, modes=None):
    modes = modes or {}
    blobs = {str(index): value for index, value in enumerate(files.values())}
    names = {name: str(index) for index, name in enumerate(files)}

    def read(repo, *args):
        if args[0] == "diff":
            return b"".join(status.encode() + b"\0" + name.encode() + b"\0"
                            for name, status in changed.items())
        if args[0] == "ls-tree":
            return b"".join(
                (modes.get(name, "100644") + " blob " + names[name] + "\t" + name).encode()
                + b"\0" for name in files
            )
        if args[0] == "cat-file":
            return blobs[args[2]]
        raise AssertionError(args)
    return read


def metadata(base=BASE, target=TARGET):
    return {"schema": 1, "base": base, "target": target,
            "assets": {"release.txt": "sha256:" + "a" * 64,
                       "dist.zip": "sha256:" + "b" * 64}}


def released(identity, meta, date="2026-01-01T00:00:00Z"):
    return {
        "id": identity, "tag_name": "v" + str(identity), "draft": False,
        "prerelease": False, "published_at": date,
        "body": "<!-- release-package: " + json.dumps(meta) + " -->",
        "assets": [{"name": name, "digest": digest, "state": "uploaded"}
                   for name, digest in meta["assets"].items()],
    }


class DeliveryTests(unittest.TestCase):
    def test_delivery_filter(self):
        for path in ("Deploy/Forms/Form.xml", "Proof/after.txt",
                     "Source/Extension/bin/Debug/Extension.dll",
                     "Source/Extension/bin/Debug/Extension.pdb"):
            with self.subTest(path=path):
                self.assertTrue(delivery.delivery_path(path))
        for path in ("Source/Extension.cs", ".github/workflows/release.yml",
                     "Documents/notes.txt", "Source/obj/Debug/Extension.dll",
                     "Source/bin/Release/Extension.dll",
                     "Deploy/bin/Release/Extension.dll", "Deploy/.idea/settings"):
            with self.subTest(path=path):
                self.assertFalse(delivery.delivery_path(path))

    def test_unsafe_paths(self):
        for path in ("../escape", "/absolute", "Deploy/../escape",
                     "Deploy/file\n.txt", "Deploy\\file.txt", "C:/file"):
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                delivery.delivery_path(path)

    def build(self, root, changed, files, modes=None):
        with patch.object(delivery, "git", fake_git(changed, files, modes)):
            return delivery.package(".", BASE, TARGET, "v1", "Import the form.",
                                    "https://github.com/example/project", root)

    def test_deployment_and_proof_only_preserve_paths_bytes_and_manifest(self):
        files = {"Deploy/Forms/Form.xml": b"<Form/>\r\n",
                 "Proof/after.txt": b"MASKED PROOF\r\n",
                 "Source/Extension.cs": b"source",
                 ".github/workflows/release.yml": b"workflow"}
        with tempfile.TemporaryDirectory() as root:
            meta, summary = self.build(root, dict.fromkeys(files, "M"), files)
            with zipfile.ZipFile(Path(root) / "dist.zip") as archive:
                self.assertEqual(set(archive.namelist()),
                                 {"release.txt", "Deploy/Forms/Form.xml", "Proof/after.txt"})
                for name in ("Deploy/Forms/Form.xml", "Proof/after.txt"):
                    self.assertEqual(archive.read(name), files[name])
                self.assertEqual(archive.read("release.txt"),
                                 (Path(root) / "release.txt").read_bytes())
            manifest = (Path(root) / "release.txt").read_text()
            self.assertIn("Import the form.", manifest)
            self.assertIn("Source/Extension.cs", manifest)
            self.assertIn(BASE + "..." + TARGET, summary)
            self.assertEqual(delivery.package_metadata(summary), meta)

    def test_zip_is_reproducible(self):
        files = {"Deploy/Form.xml": b"data"}
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            left, _ = self.build(first, {"Deploy/Form.xml": "M"}, files)
            right, _ = self.build(second, {"Deploy/Form.xml": "M"}, files)
            self.assertEqual(left, right)
            self.assertEqual((Path(first) / "dist.zip").read_bytes(),
                             (Path(second) / "dist.zip").read_bytes())

    def test_debug_companion_is_included_even_when_unchanged(self):
        dll = "Source/bin/Debug/Extension.dll"
        pdb = "Source/bin/Debug/Extension.pdb"
        with tempfile.TemporaryDirectory() as root:
            self.build(root, {dll: "M"}, {dll: b"dll", pdb: b"pdb"})
            with zipfile.ZipFile(Path(root) / "dist.zip") as archive:
                self.assertIn(pdb, archive.namelist())
            self.assertIn("COMPANION  " + pdb, (Path(root) / "release.txt").read_text())

    def test_missing_debug_companion_stops(self):
        dll = "Source/bin/Debug/Extension.dll"
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(
            RuntimeError, "Missing matching DLL/PDB"):
            self.build(root, {dll: "M"}, {dll: b"dll"})

    def test_source_only_does_not_fall_back_to_whole_repository(self):
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(
            RuntimeError, "No changed delivery"):
            self.build(root, {"Source/File.cs": "M"}, {"Source/File.cs": b"source"})

    def test_deletion_only_has_manifest_without_old_file(self):
        with tempfile.TemporaryDirectory() as root:
            _, summary = self.build(root, {"Deploy/old.xml": "D"}, {})
            with zipfile.ZipFile(Path(root) / "dist.zip") as archive:
                self.assertEqual(archive.namelist(), ["release.txt"])
            self.assertIn("Removed paths", summary)
            self.assertIn("Deploy/old.xml", (Path(root) / "release.txt").read_text())

    def test_rename_has_old_path_removal_and_new_file(self):
        with tempfile.TemporaryDirectory() as root:
            self.build(root, {"Deploy/old.xml": "D", "Deploy/new.xml": "A"},
                       {"Deploy/new.xml": b"new"})
            with zipfile.ZipFile(Path(root) / "dist.zip") as archive:
                self.assertEqual(set(archive.namelist()), {"release.txt", "Deploy/new.xml"})
            self.assertIn("Deploy/old.xml", (Path(root) / "release.txt").read_text())

    def test_unmatched_binary_deletion_stops(self):
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(
            RuntimeError, "unmatched"):
            self.build(root, {"Deploy/Extension.dll": "D"},
                       {"Deploy/Extension.pdb": b"pdb"})

    def test_symlink_stops(self):
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(
            RuntimeError, "regular files"):
            self.build(root, {"Deploy/link": "A"}, {"Deploy/link": b"../../secret"},
                       {"Deploy/link": "120000"})

    def test_lfs_pointer_stops(self):
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(
            RuntimeError, "Git LFS"):
            self.build(root, {"Proof/file.pdf": "A"},
                       {"Proof/file.pdf": b"version https://git-lfs.github.com/spec/v1\n"})

    def test_windows_case_collision_stops(self):
        files = {"Deploy/Form.xml": b"a", "Deploy/form.xml": b"b"}
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(
            RuntimeError, "collide"):
            self.build(root, dict.fromkeys(files, "A"), files)

    def test_package_does_not_overwrite_existing_output(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "release.txt").write_text("keep")
            with self.assertRaises(FileExistsError):
                self.build(root, {"Deploy/Form.xml": "M"}, {"Deploy/Form.xml": b"new"})
            self.assertEqual((Path(root) / "release.txt").read_text(), "keep")


class BaselineTests(unittest.TestCase):
    def current(self, body=""):
        return {"id": 9, "body": body, "published_at": "2026-03-01T00:00:00Z",
                "created_at": "2026-03-01T00:00:00Z"}

    def test_first_release_requires_baseline(self):
        with self.assertRaisesRegex(RuntimeError, "explicit baseline"):
            delivery.choose_base(".", self.current(), [], TARGET, "")

    def test_explicit_marker(self):
        with patch.object(delivery, "resolve", return_value=BASE) as resolve:
            result = delivery.choose_base(
                ".", self.current("<!-- release-base: baseline -->"), [], TARGET, "")
            self.assertEqual(result, BASE)
            resolve.assert_called_once_with(".", "baseline")

    def test_rerun_uses_original_base(self):
        current = released(9, metadata())
        self.assertEqual(delivery.choose_base(".", current, [], TARGET, ""), BASE)

    def test_rerun_rejects_changed_base(self):
        with patch.object(delivery, "resolve", return_value=OLDER):
            with self.assertRaisesRegex(RuntimeError, "different baseline"):
                delivery.choose_base(".", released(9, metadata()), [], TARGET, OLDER)

    def test_rerun_rejects_moved_tag(self):
        with self.assertRaisesRegex(RuntimeError, "tag moved"):
            delivery.choose_base(".", released(9, metadata()), [], OLDER, "")

    def test_previous_verified_delivery_is_selected(self):
        previous = released(1, metadata(OLDER, BASE))
        with patch.object(delivery, "ancestor", return_value=True):
            self.assertEqual(
                delivery.choose_base(".", self.current(), [previous], TARGET, ""), BASE)

    def test_failed_and_prerelease_packages_are_not_baselines(self):
        failed = released(1, metadata(OLDER, BASE))
        failed["assets"][0]["digest"] = "sha256:wrong"
        prerelease = released(2, metadata(OLDER, BASE))
        prerelease["prerelease"] = True
        with self.assertRaisesRegex(RuntimeError, "explicit baseline"):
            delivery.choose_base(".", self.current(), [failed, prerelease], TARGET, "")

    def test_nearest_ancestor_wins_over_publication_order(self):
        candidates = [released(1, metadata(BASE, OLDER), "2026-02-01T00:00:00Z"),
                      released(2, metadata(OLDER, BASE), "2026-01-01T00:00:00Z")]
        ancestry = {(OLDER, TARGET), (BASE, TARGET), (OLDER, BASE)}
        with patch.object(delivery, "ancestor",
                          side_effect=lambda repo, left, right: (left, right) in ancestry):
            self.assertEqual(
                delivery.choose_base(".", self.current(), candidates, TARGET, ""), BASE)

    def test_duplicate_base_marker_stops(self):
        body = "<!-- release-base: one -->\n<!-- release-base: two -->"
        with self.assertRaisesRegex(RuntimeError, "only one"):
            delivery.choose_base(".", self.current(body), [], TARGET, "")


class FakeAPI:
    def __init__(self, body, assets=None, immutable=False):
        self.release = {"id": 9, "body": body, "immutable": immutable,
                        "upload_url": "https://uploads.github.com/repos/example/project/releases/9/assets{?name,label}"}
        self.assets = assets or []
        self.writes = []

    def pages(self, path):
        if path == "/releases":
            return []
        return self.assets

    def request(self, path, method="GET", data=None, content_type=None):
        if method == "GET":
            return dict(self.release)
        self.writes.append((method, path, data))
        if method == "POST":
            return {"state": "uploaded",
                    "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
        self.release["body"] = data["body"]
        return dict(self.release)


class AssetTests(unittest.TestCase):
    def setup_package(self, root):
        with patch.object(delivery, "git",
                          fake_git({"Deploy/Form.xml": "M"}, {"Deploy/Form.xml": b"form"})):
            return delivery.package(".", BASE, TARGET, "v1", "Import form.",
                                    "https://github.com/example/project", root)

    def test_uploads_both_assets_and_preserves_notes(self):
        with tempfile.TemporaryDirectory() as root:
            meta, summary = self.setup_package(root)
            api = FakeAPI("Import form.\n\n<!-- release-base: " + BASE + " -->")
            delivery.attach(api, api.release, root, meta, summary)
            self.assertEqual([row[0] for row in api.writes], ["POST", "POST", "PATCH"])
            self.assertEqual(api.release["body"].count(delivery.SUMMARY_START), 1)
            self.assertTrue(api.release["body"].startswith("Import form."))
            self.assertIn("release-base: " + BASE, api.release["body"])

    def test_rerun_reuses_matching_assets_and_summary(self):
        with tempfile.TemporaryDirectory() as root:
            meta, summary = self.setup_package(root)
            assets = [{"name": name, "digest": digest, "state": "uploaded"}
                      for name, digest in meta["assets"].items()]
            api = FakeAPI("Import form.\n\n" + summary, assets)
            delivery.attach(api, api.release, root, meta, summary)
            self.assertEqual(api.writes, [])

    def test_partial_upload_rerun_finishes_without_deleting_assets(self):
        with tempfile.TemporaryDirectory() as root:
            meta, summary = self.setup_package(root)
            assets = [{"name": "release.txt", "digest": meta["assets"]["release.txt"],
                       "state": "uploaded"}]
            api = FakeAPI("Import form.", assets)
            delivery.attach(api, api.release, root, meta, summary)
            self.assertEqual([row[0] for row in api.writes], ["POST", "PATCH"])

    def test_conflicting_asset_stops_before_any_write(self):
        with tempfile.TemporaryDirectory() as root:
            meta, summary = self.setup_package(root)
            api = FakeAPI("Import form.", [{"name": "dist.zip",
                                          "digest": "sha256:wrong", "state": "uploaded"}])
            with self.assertRaisesRegex(RuntimeError, "refusing overwrite"):
                delivery.attach(api, api.release, root, meta, summary)
            self.assertEqual(api.writes, [])

    def test_immutable_release_missing_assets_stops_before_any_write(self):
        with tempfile.TemporaryDirectory() as root:
            meta, summary = self.setup_package(root)
            api = FakeAPI("Import form.", immutable=True)
            with self.assertRaisesRegex(RuntimeError, "immutable"):
                delivery.attach(api, api.release, root, meta, summary)
            self.assertEqual(api.writes, [])

    def test_incomplete_summary_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            delivery.manual_notes("Notes\n" + delivery.SUMMARY_START)

    def test_notes_changed_during_packaging_stops_before_writing(self):
        with tempfile.TemporaryDirectory() as root:
            meta, summary = self.setup_package(root)
            api = FakeAPI("New installation instructions.")
            with self.assertRaisesRegex(RuntimeError, "notes changed"):
                delivery.attach(api, api.release, root, meta, summary)
            self.assertEqual(api.writes, [])


class EntryPointTests(unittest.TestCase):
    def run_main(self, root, dry_run):
        api = FakeAPI("Import form.\n\n<!-- release-base: " + BASE + " -->")
        api.release["published_at"] = "2026-01-01T00:00:00Z"
        read_files = fake_git({"Deploy/Form.xml": "M"}, {"Deploy/Form.xml": b"form"})

        def git(repo, *args):
            if args[0] == "rev-parse":
                return (TARGET + "\n").encode()
            return read_files(repo, *args)

        environment = {
            "GITHUB_REPOSITORY": "example/project", "GH_TOKEN": "",
            "RELEASE_TAG": "v1", "RELEASE_BRANCH": "main",
            "DRY_RUN": "true" if dry_run else "false", "RUNNER_TEMP": root,
            "GITHUB_OUTPUT": str(Path(root) / "outputs.txt"),
            "GITHUB_STEP_SUMMARY": str(Path(root) / "summary.md"),
        }
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(sys, "argv", ["package_release.py", "--repo", "."]), \
                patch.object(delivery, "GitHub", return_value=api), \
                patch.object(delivery, "git", side_effect=git), \
                patch.object(delivery, "resolve",
                             side_effect=lambda repo, ref: TARGET if ref == "v1" else BASE), \
                patch.object(delivery, "ancestor", return_value=True), \
                redirect_stdout(io.StringIO()):
            delivery.main()
        return api

    def test_manual_preview_creates_downloadable_output_without_release_writes(self):
        with tempfile.TemporaryDirectory() as root:
            api = self.run_main(root, True)
            self.assertEqual(api.writes, [])
            output = (Path(root) / "outputs.txt").read_text().strip().split("=", 1)[1]
            self.assertTrue((Path(output) / "dist.zip").is_file())
            self.assertTrue((Path(output) / "release.txt").is_file())
            self.assertIn("Preview only", (Path(root) / "summary.md").read_text())

    def test_published_release_entry_point_attaches_assets_and_notes(self):
        with tempfile.TemporaryDirectory() as root:
            api = self.run_main(root, False)
            self.assertEqual([row[0] for row in api.writes], ["POST", "POST", "PATCH"])
            self.assertIn("Release assets verified", (Path(root) / "summary.md").read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
