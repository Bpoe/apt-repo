from copy import deepcopy
import json
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts import repository as repo
from tests.validate_repository import validate_repository


def make_signing_key(home):
    gpg = ["gpg", "--batch", "--homedir", home]
    repo.run([
        *gpg, "--pinentry-mode", "loopback", "--passphrase", "test-only",
        "--quick-generate-key", "APT integration fixture <fixture@example.invalid>", "ed25519", "sign", "1d",
    ])
    listing = subprocess.check_output([*gpg, "--with-colons", "--list-keys"], text=True)
    fingerprint = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
    private = subprocess.check_output([
        *gpg, "--pinentry-mode", "loopback", "--passphrase", "test-only",
        "--armor", "--export-secret-keys", fingerprint,
    ], text=True)
    public = subprocess.check_output([*gpg, "--armor", "--export", fingerprint], text=True)
    return fingerprint, private, public, "test-only"


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "packages.yaml"
        self.data = {"packages": repo.read_manifest(Path("packages.yaml"))}

    def read(self, data):
        self.path.write_text(yaml.safe_dump(data))
        return repo.read_manifest(self.path)

    def test_repository_manifest(self):
        self.assertEqual(self.read(self.data), self.data["packages"])

    def test_missing_package(self):
        del self.data["packages"]["fleetcfgd"]
        with self.assertRaisesRegex(repo.RepositoryError, "Missing required packages"):
            self.read(self.data)

    def test_missing_architecture_and_invalid_digest(self):
        assets = self.data["packages"]["dsc"]["releases"][0]["assets"]
        arm64 = assets.pop("arm64")
        with self.assertRaisesRegex(repo.RepositoryError, "assets must contain exactly amd64, arm64"):
            self.read(self.data)
        assets["arm64"] = arm64
        assets["arm64"]["sha256"] = "unknown"
        with self.assertRaisesRegex(repo.RepositoryError, "sha256 has invalid value"):
            self.read(self.data)

    def test_duplicate_keys(self):
        self.path.write_text("packages: {}\npackages: {}\n")
        with self.assertRaisesRegex(repo.RepositoryError, "duplicate key"):
            repo.read_manifest(self.path)

    def test_duplicate_debian_versions(self):
        releases = self.data["packages"]["dsc"]["releases"]
        duplicate = deepcopy(releases[0])
        duplicate.update(tag="other-tag", version=duplicate["version"] + "-0")
        releases.append(duplicate)
        with self.assertRaisesRegex(repo.RepositoryError, "duplicate tag or Debian version"):
            self.read(self.data)

    def test_unavailable_package_blocks_build(self):
        packages = self.data["packages"]
        packages["fleetcfgd"] = {"repository": "Bpoe/fleetcfg", "unavailable": "missing assets"}
        destination = self.path.parent / "output"
        with self.assertRaisesRegex(repo.RepositoryError, "fleetcfgd .*missing assets"):
            repo.build_repository(packages, destination)
        self.assertFalse(destination.exists())


class RepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.work = Path(work.name)
        cls.work.chmod(0o755)
        cls.files = {}
        cls.packages = {}
        for name in sorted(repo.REQUIRED_PACKAGES):
            releases = []
            versions = ["3.3.0", "3.4.0"] if name == "dsc" else ["1.0"]
            for version in versions:
                assets = {}
                for architecture in repo.ARCHITECTURES:
                    filename = f"{name}-{version}-fixture.{architecture}.deb"
                    with tempfile.TemporaryDirectory(dir=cls.work) as tree:
                        control = Path(tree) / "DEBIAN"
                        control.mkdir()
                        (control / "control").write_text(
                            f"Package: {name}\nVersion: {version}\nArchitecture: {architecture}\n"
                            "Maintainer: APT Fixture <fixture@example.invalid>\n"
                            "Description: APT archive test fixture\n"
                        )
                        repo.run(["dpkg-deb", "--root-owner-group", "--build", tree, cls.work / filename],
                                 stdout=subprocess.DEVNULL)
                    cls.files[filename] = cls.work / filename
                    assets[architecture] = {
                        "filename": filename, "sha256": repo.sha256_file(cls.files[filename]),
                    }
                releases.append({"tag": f"v{version}", "version": version, "assets": assets})
            cls.packages[name] = {"repository": f"fixture/{name}", "releases": releases}

    def fake_release(self, repository, tag):
        package = self.packages[repository.split("/")[-1]]
        release = next(item for item in package["releases"] if item["tag"] == tag)
        return {
            "tag_name": tag, "draft": False, "prerelease": False, "published_at": "2026-01-01T00:00:00Z",
            "assets": [{"name": asset["filename"], "state": "uploaded"} for asset in release["assets"].values()],
        }

    def fake_download(self, repository, tag, filename, destination):
        shutil.copyfile(self.files[filename], destination)

    def test_rejects_unpublished_and_prerelease(self):
        for field, value in (("draft", True), ("prerelease", True), ("published_at", None), ("tag_name", "other")):
            with self.subTest(field=field):
                release = self.fake_release("fixture/dsc", "v3.3.0")
                release[field] = value
                with patch.object(repo, "curl", return_value=json.dumps(release).encode()):
                    with self.assertRaisesRegex(repo.RepositoryError, "not a published stable release"):
                        repo.get_release("fixture/dsc", "v3.3.0")

    def test_rejects_missing_asset(self):
        release = self.fake_release("fixture/dsc", "v3.3.0")
        release["assets"].clear()
        with patch.object(repo, "get_release", return_value=release):
            with self.assertRaisesRegex(repo.RepositoryError, "missing release asset"):
                repo.fetch_packages({"dsc": self.packages["dsc"]}, self.work)

    def test_package_integrity_and_metadata(self):
        entry = self.packages["dsc"]["releases"][0]["assets"]["amd64"]
        path, checksum = self.files[entry["filename"]], entry["sha256"]
        repo.verify_package(path, "dsc", "3.3.0", "amd64", checksum)
        for name, version, arch in (("wrong", "3.3.0", "amd64"), ("dsc", "9.0", "amd64"),
                                     ("dsc", "3.3.0", "arm64")):
            with self.subTest(name=name, version=version, arch=arch):
                with self.assertRaisesRegex(repo.RepositoryError, "expected"):
                    repo.verify_package(path, name, version, arch, checksum)
        with self.assertRaisesRegex(repo.RepositoryError, "SHA-256 mismatch"):
            repo.verify_package(path, "dsc", "3.3.0", "amd64", "0" * 64)

    def test_signed_archive_with_all_packages_and_retained_versions(self):
        root = self.work / "fixtures"
        manifest = self.work / "fixture-packages.yaml"
        manifest.write_text(yaml.safe_dump({"packages": self.packages}))
        packages = repo.read_manifest(manifest)
        with patch.object(repo, "get_release", side_effect=self.fake_release):
            with patch.object(repo, "download_asset", side_effect=self.fake_download):
                repo.build_repository(packages, root)
        self.sign_and_validate(root, packages)
        self.assert_invalid_signature(root)

    def sign_and_validate(self, root, packages):
        with tempfile.TemporaryDirectory() as home:
            key = make_signing_key(home)
            with self.assertRaisesRegex(repo.RepositoryError, "signing key is absent"):
                fake_fingerprint = "A" * 40
                repo.sign_repository(root, fake_fingerprint, *key[1:])
            self.assertFalse((root / "archive-keyring.asc").exists())
            repo.sign_repository(root, *key)
        validate_repository(root, packages)

    def assert_invalid_signature(self, root):
        release = root / repo.SUITE / "Release"
        detached = release.with_name("Release.gpg")
        original = detached.read_bytes()
        try:
            detached.write_bytes(b"corrupt signature")
            with self.assertRaises(subprocess.CalledProcessError):
                validate_repository(root, self.packages)
        finally:
            detached.write_bytes(original)
        release.write_bytes(release.read_bytes().replace(b"Origin: Bpoe", b"Origin: Tampered"))
        with self.assertRaisesRegex(repo.RepositoryError, "contain different metadata"):
            validate_repository(root, self.packages)

    @unittest.skipUnless(os.environ.get("TEST_UPSTREAM") == "1", "set TEST_UPSTREAM=1 for live releases")
    def test_live_upstream_archive(self):
        packages = repo.read_manifest(Path("packages.yaml"))
        root = self.work / "upstream"
        available = {name: package for name, package in packages.items() if "releases" in package}
        if available == packages:
            repo.build_repository(packages, root)
        else:
            # Exercise the real available assets without lifting the publication guard.
            repo.fetch_packages(available, root)
            repo.generate_indexes(root)
        self.sign_and_validate(root, available)
