#!/usr/bin/env python3
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import quote

import yaml

ARCHITECTURES = ("amd64", "arm64")
REQUIRED_PACKAGES = {"dsc", "dscd", "dscpkg", "fleetsyncd", "fleetcfgd"}
SUITE = Path("dists/trixie")
COMPONENT = "main"
STRONG_DIGESTS = ["-o", "APT::FTPArchive::MD5=false", "-o", "APT::FTPArchive::SHA1=false"]


class RepositoryError(Exception):
    pass


class ManifestLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise RepositoryError(f"{key_node.start_mark}: invalid or duplicate key {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def require_fields(value, fields, where):
    if not isinstance(value, dict) or value.keys() != fields:
        raise RepositoryError(f"{where} must contain exactly {', '.join(sorted(fields))}")


def require_pattern(value, pattern, where):
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise RepositoryError(f"{where} has invalid value {value!r}")


def compare_versions(left, operation, right):
    return subprocess.run(
        ["dpkg", "--compare-versions", left, operation, right], check=False
    ).returncode == 0


def read_manifest(path):
    manifest = yaml.load(path.read_text(), Loader=ManifestLoader)
    require_fields(manifest, {"packages"}, "manifest")
    packages = manifest["packages"]
    if not isinstance(packages, dict):
        raise RepositoryError("packages must be a mapping of Debian package names")
    missing = REQUIRED_PACKAGES - packages.keys()
    if missing:
        raise RepositoryError(f"Missing required packages: {', '.join(sorted(missing))}")

    for name, package in packages.items():
        require_pattern(name, r"[a-z0-9][a-z0-9+.-]+", "package name")
        if isinstance(package, dict) and "unavailable" in package:
            require_fields(package, {"repository", "unavailable"}, name)
            require_pattern(package["unavailable"], r".*\S.*", f"{name} unavailable reason")
        else:
            require_fields(package, {"repository", "releases"}, name)
            releases = package["releases"]
            if not isinstance(releases, list) or not releases:
                raise RepositoryError(f"{name} must list at least one release")
            tags = set()
            versions = []
            for release in releases:
                require_fields(release, {"tag", "version", "assets"}, name)
                tag, version = release["tag"], release["version"]
                require_pattern(tag, r"[A-Za-z0-9_][A-Za-z0-9_./+-]*", f"{name} tag")
                require_pattern(version, r"[0-9][A-Za-z0-9.+:~-]*", f"{name} version")
                validation = subprocess.run(
                    ["dpkg", "--validate-version", version], capture_output=True, text=True
                )
                if validation.returncode:
                    raise RepositoryError(f"{name} version {version}: {validation.stderr.strip()}")
                if name == "dsc" and compare_versions(version, "lt", "3.3.0"):
                    raise RepositoryError("dsc requires Debian version 3.3.0 or newer")
                if tag in tags or any(compare_versions(version, "eq", old) for old in versions):
                    raise RepositoryError(f"{name} has a duplicate tag or Debian version: {tag} / {version}")
                tags.add(tag)
                versions.append(version)
                require_fields(release["assets"], set(ARCHITECTURES), f"{name} {tag} assets")
                filenames = set()
                for arch, asset in release["assets"].items():
                    where = f"{name} {tag} {arch}"
                    require_fields(asset, {"filename", "sha256"}, where)
                    require_pattern(asset["filename"], r"[A-Za-z0-9][A-Za-z0-9.+_~%-]*\.deb", where)
                    require_pattern(asset["sha256"], r"[0-9a-f]{64}", f"{where} sha256")
                    if asset["filename"] in filenames:
                        raise RepositoryError(f"{name} {tag} reuses an asset filename across architectures")
                    filenames.add(asset["filename"])
        require_pattern(package["repository"], r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", f"{name} repository")
    return packages


def require_complete(packages):
    unavailable = [
        f"{name} ({entry['repository']}): {entry['unavailable']}"
        for name, entry in packages.items() if "unavailable" in entry
    ]
    if unavailable:
        raise RepositoryError("Required packages unavailable:\n  " + "\n  ".join(unavailable))


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def curl(url, *, output=None, api=False):
    args = [
        "curl", "-q", "--fail", "--silent", "--show-error", "--location",
        "--proto", "=https", "--proto-redir", "=https",
        "--retry", "3", "--retry-max-time", "180", "--max-time", "120",
    ]
    headers = []
    if api:
        headers.append("Accept: application/vnd.github+json")
        if token := os.environ.get("GH_TOKEN"):
            headers.append(f"Authorization: Bearer {token}")
    if headers:
        args.extend(["--header", "@-"])
    if output is not None:
        args.extend(["--output", str(output)])
    return run(
        [*args, url],
        input="\n".join(headers).encode(),
        stdout=subprocess.PIPE if output is None else None,
    ).stdout


def get_release(repository, tag):
    url = f"https://api.github.com/repos/{repository}/releases/tags/{quote(tag, safe='')}"
    release = json.loads(curl(url, api=True))
    if (release.get("tag_name") != tag or release.get("draft") is not False
            or release.get("prerelease") is not False or not release.get("published_at")):
        raise RepositoryError(f"{repository} {tag} is not a published stable release")
    return release


def download_asset(repository, tag, filename, destination):
    url = f"https://github.com/{repository}/releases/download/{quote(tag, safe='')}/{quote(filename)}"
    curl(url, output=destination)


def sha256_file(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def verify_package(path, name, version, arch, checksum):
    if sha256_file(path) != checksum:
        raise RepositoryError(f"SHA-256 mismatch for {path.name}")
    control = run(
        ["dpkg-deb", "--field", path, "Package", "Version", "Architecture"],
        stdout=subprocess.PIPE, text=True,
    ).stdout
    metadata = dict(line.split(": ", 1) for line in control.splitlines())
    if metadata != {"Package": name, "Version": version, "Architecture": arch}:
        raise RepositoryError(f"{path.name}: expected {name} {version} {arch}, got {metadata}")


def fetch_packages(packages, root):
    for name, package in packages.items():
        repository = package["repository"]
        for entry in package["releases"]:
            tag, version = entry["tag"], entry["version"]
            release = get_release(repository, tag)
            upstream_assets = {asset["name"]: asset for asset in release["assets"]}
            for arch, pin in entry["assets"].items():
                filename, checksum = pin["filename"], pin["sha256"]
                asset = upstream_assets.get(filename)
                if asset is None or asset.get("state") != "uploaded":
                    raise RepositoryError(f"{repository} {tag} is missing release asset {filename}")
                digest = asset.get("digest")
                if digest and digest.startswith("sha256:") and digest != f"sha256:{checksum}":
                    raise RepositoryError(f"GitHub's SHA-256 for {filename} differs from the manifest")
                # apt-ftparchive's architecture filter uses the Debian filename convention.
                # The digest directory also prevents replacing bytes at an existing pool URL.
                directory = root / "pool" / COMPONENT / name[0] / name / checksum
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"{name}_{version.split(':', 1)[-1]}_{arch}.deb"
                download_asset(repository, tag, filename, path)
                verify_package(path, name, version, arch, checksum)
                print(f"Verified {repository} {tag} / {filename}", flush=True)


def generate_indexes(root):
    indexes = []
    for arch in ARCHITECTURES:
        directory = root / SUITE / COMPONENT / f"binary-{arch}"
        directory.mkdir(parents=True)
        packages = run(
            ["apt-ftparchive", *STRONG_DIGESTS, "-a", arch, "packages", f"pool/{COMPONENT}"],
            cwd=root, stdout=subprocess.PIPE,
        ).stdout
        index = directory / "Packages"
        compressed = directory / "Packages.gz"
        index.write_bytes(packages)
        compressed.write_bytes(gzip.compress(packages, mtime=0))
        indexes.extend((index, compressed))

    fields = {
        "Origin": "Bpoe", "Label": "Bpoe", "Codename": SUITE.name, "Suite": SUITE.name,
        "Components": COMPONENT, "Architectures": " ".join(ARCHITECTURES), "Acquire-By-Hash": "yes",
    }
    options = [f"APT::FTPArchive::Release::{key}={value}" for key, value in fields.items()]
    options.append("APT::FTPArchive::SHA512=false")
    release = run(
        [
            "apt-ftparchive", *STRONG_DIGESTS,
            *(arg for option in options for arg in ("-o", option)), "release", SUITE,
        ],
        cwd=root, stdout=subprocess.PIPE,
    ).stdout
    (root / SUITE / "Release").write_bytes(release)

    for index in indexes:
        hashed = index.parent / "by-hash" / "SHA256" / sha256_file(index)
        hashed.parent.mkdir(parents=True, exist_ok=True)
        hashed.write_bytes(index.read_bytes())


def build_repository(packages, destination):
    require_complete(packages)
    if destination.exists():
        raise RepositoryError(f"Output directory already exists: {destination}")
    with tempfile.TemporaryDirectory(prefix=".apt-build-", dir=destination.parent) as work:
        root = Path(work) / "repository"
        fetch_packages(packages, root)
        generate_indexes(root)
        root.rename(destination)


def sign_repository(root, fingerprint, private_key, public_key, passphrase):
    if not private_key or not public_key:
        raise RepositoryError("Configure APT_SIGNING_PRIVATE_KEY and APT_PUBLIC_KEY before signing")
    fingerprint = fingerprint.upper()
    require_pattern(fingerprint, r"(?:[0-9A-F]{40}|[0-9A-F]{64})", "APT_SIGNING_FINGERPRINT")
    release = root / SUITE / "Release"

    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        public_home = work / "public"
        secret_home = work / "secret"
        for home in (public_home, secret_home):
            home.mkdir(mode=0o700)
        public_gpg = ["gpg", "--batch", "--homedir", public_home]
        secret_gpg = ["gpg", "--batch", "--homedir", secret_home]
        run([*public_gpg, "--import"], input=public_key.encode())
        published = run([*public_gpg, "--armor", "--export"], stdout=subprocess.PIPE).stdout
        # Verify with only the identity selected for signing, even when clients are
        # given a bundle containing several public keys during rotation.
        trusted = run([*public_gpg, "--export", fingerprint], stdout=subprocess.PIPE).stdout
        if not trusted:
            raise RepositoryError("The configured signing key is absent from APT_PUBLIC_KEY")
        keyring = work / "trusted.gpg"
        keyring.write_bytes(trusted)

        run([*secret_gpg, "--import"], input=private_key.encode())
        signing = [
            *secret_gpg, "--pinentry-mode", "loopback", "--passphrase-fd", "0",
            "--local-user", fingerprint, "--digest-algo", "SHA256", "--armor",
        ]
        for option, filename in (("--clearsign", "InRelease"), ("--detach-sign", "Release.gpg")):
            run([*signing, "--output", work / filename, option, release],
                input=(passphrase + "\n").encode())
        verify_signatures(work, release, keyring)
        for filename in ("InRelease", "Release.gpg"):
            (release.parent / filename).write_bytes((work / filename).read_bytes())
        (root / "archive-keyring.asc").write_bytes(published)


def verify_signatures(signatures, release, keyring):
    verify = ["gpgv", "--keyring", keyring.resolve()]
    embedded = run(
        [*verify, "--output", "-", signatures / "InRelease"], stdout=subprocess.PIPE
    ).stdout
    if embedded != release.read_bytes():
        raise RepositoryError("InRelease and Release contain different metadata")
    run([*verify, signatures / "Release.gpg", release])


def main():
    parser = argparse.ArgumentParser(description="Build or sign the pinned Bpoe APT archive.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="validate the manifest and require every package")
    build = commands.add_parser("build", help="download, verify and index every pinned package")
    for command in (check, build):
        command.add_argument("--manifest", type=Path, default=Path("packages.yaml"))
    build.add_argument("destination", type=Path)
    sign = commands.add_parser("sign", help="sign an existing repository with the configured key")
    sign.add_argument("repository", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "sign":
            sign_repository(
                args.repository, os.environ.get("APT_SIGNING_FINGERPRINT", ""),
                os.environ.get("APT_SIGNING_PRIVATE_KEY", ""), os.environ.get("APT_PUBLIC_KEY", ""),
                os.environ.get("APT_SIGNING_PASSPHRASE", ""),
            )
        else:
            packages = read_manifest(args.manifest)
            if args.command == "check":
                require_complete(packages)
            else:
                build_repository(packages, args.destination)
    except (RepositoryError, OSError, ValueError, subprocess.CalledProcessError, yaml.YAMLError) as error:
        parser.exit(1, f"error: {error}\n")


if __name__ == "__main__":
    main()
