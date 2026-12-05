import argparse
from collections import Counter
from functools import partial
import gzip
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import pwd
import shutil
import tempfile
from threading import Thread

from scripts import repository as repo


def validate_repository(root, packages):
    root = root.resolve()
    release_dir = root / repo.SUITE
    requests = []

    class Handler(SimpleHTTPRequestHandler):
        def log_request(self, code="-", size="-"):
            requests.append((self.path, int(code)))

    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        # The APT download sandbox user needs to traverse the signed-by path.
        work.chmod(0o755)
        public_key = work / "archive-keyring.asc"
        shutil.copyfile(root / public_key.name, public_key)
        public_key.chmod(0o644)
        keyring = work / "archive.gpg"
        repo.run([
            "gpg", "--batch", "--yes", "--dearmor", "--output", keyring,
            public_key,
        ])
        repo.verify_signatures(release_dir, release_dir / "Release", keyring)

        with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=root)) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for arch in repo.ARCHITECTURES:
                    expected = {
                        (name, release["version"], arch): release["assets"][arch]["sha256"]
                        for name, package in packages.items() for release in package["releases"]
                    }
                    index = release_dir / repo.COMPONENT / f"binary-{arch}" / "Packages"
                    check_index(index, expected)
                    uri = f"http://127.0.0.1:{server.server_port}/"
                    check_with_apt(work / arch, uri, public_key, arch, expected)
                    prefix = f"/{repo.SUITE}/{repo.COMPONENT}/binary-{arch}/by-hash/SHA256/"
                    if not any(path.startswith(prefix) and status == 200 for path, status in requests):
                        raise repo.RepositoryError(f"APT failed to fetch the {arch} index by hash")
            finally:
                server.shutdown()
                thread.join()


def check_index(index, expected):
    data = index.read_bytes()
    if gzip.decompress(index.with_suffix(".gz").read_bytes()) != data:
        raise repo.RepositoryError(f"{index} differs from its compressed copy")
    fields = ("Package", "Version", "Architecture", "SHA256")
    records = Counter()
    for paragraph in data.decode().strip().split("\n\n"):
        metadata = dict(
            line.split(": ", 1) for line in paragraph.splitlines()
            if line.partition(": ")[0] in fields
        )
        records[tuple(metadata[field] for field in fields)] += 1
    if records != Counter((*key, sha256) for key, sha256 in expected.items()):
        raise repo.RepositoryError(f"Unexpected package entries in {index}: {records}")


def check_with_apt(work, uri, keyring, arch, expected):
    work.mkdir()
    (work / "status").touch()
    (work / "lists").mkdir()
    empty = work / "empty"
    empty.mkdir()
    (work / "archive.sources").write_text(
        f"Types: deb\nURIs: {uri}\nSuites: {repo.SUITE.name}\nComponents: {repo.COMPONENT}\n"
        f"Architectures: {arch}\nSigned-By: {keyring}\n"
    )
    config = work / "apt.conf"
    config.write_text(
        f'APT::Architecture "{arch}";\n'
        f'APT::Architectures {{ "{arch}"; }};\n'
        'Acquire::Languages "none";\n'
        'Dir::Etc::main "/dev/null";\n'
        f'Dir::Etc::parts "{empty}";\n'
        f'Dir::Etc::sourceparts "{empty}";\n'
        'Dir::Etc::preferences "/dev/null";\n'
        f'Dir::Etc::preferencesparts "{empty}";\n'
        'Dir::Etc::trusted "/dev/null";\n'
        f'Dir::Etc::trustedparts "{empty}";\n'
        f'Dir::Etc::sourcelist "{work / "archive.sources"}";\n'
        f'Dir::State::lists "{work / "lists"}";\n'
        f'Dir::State::status "{work / "status"}";\n'
        'Dir::Cache::pkgcache "";\n'
        'Dir::Cache::srcpkgcache "";\n'
    )
    env = dict(os.environ, APT_CONFIG=str(config))
    repo.run(["apt-get", "update", "--error-on=any"], env=env, cwd=work)
    for (name, version, architecture), checksum in sorted(expected.items()):
        spec = f"{name}:{architecture}={version}"
        with tempfile.TemporaryDirectory(dir=work) as download:
            # APT drops privileges before downloading to the current directory.
            if os.geteuid() == 0:
                os.chown(download, pwd.getpwnam("_apt").pw_uid, -1)
            repo.run(["apt-get", "download", spec], env=env, cwd=download)
            downloaded = list(Path(download).glob("*.deb"))
            if len(downloaded) != 1:
                raise repo.RepositoryError(f"APT did not download exactly one .deb for {spec}")
            repo.verify_package(downloaded[0], name, version, architecture, checksum)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Validate a complete signed archive with Trixie APT.")
    parser.add_argument("repository", type=Path)
    parser.add_argument("--manifest", type=Path, default=Path("packages.yaml"))
    args = parser.parse_args()
    packages = repo.read_manifest(args.manifest)
    repo.require_complete(packages)
    validate_repository(args.repository, packages)
