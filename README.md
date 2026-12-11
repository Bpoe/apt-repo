# Bpoe APT repository

This repository distributes upstream Debian packages for DSC and related tools on Debian 13 (Trixie), for `amd64` and `arm64`. Git records the release tags, asset names, Debian versions, and SHA-256 pins in `packages.yaml`. GitHub Actions downloads and checks the original `.deb` files, uses `apt-ftparchive` to generate the indexes, and signs `Release` as both `InRelease` and `Release.gpg`. GitHub Pages serves the static artifact at <https://bpoe.github.io/apt-repo/>.

The archive uses suite and codename `trixie`, component `main`, and origin and label `Bpoe`. Package files go under `pool/main/`; the two architecture indexes and signed metadata go under `dists/trixie/`. APT can fetch the indexes by SHA-256. Every deployment is built from scratch, so by-hash URLs for older indexes and pool URLs for removed versions may disappear when a new deployment replaces the old one.

## Current upstream releases

| Debian package | Stable upstream tag | Upstream checksums |
| --- | --- | --- |
| `dsc` | [PowerShell/DSC v3.3.0](https://github.com/PowerShell/DSC/releases/tag/v3.3.0) | GitHub asset SHA-256 digests |
| `dscd` | [Bpoe/dsc-reconciler v0.0.8](https://github.com/Bpoe/dsc-reconciler/releases/tag/v0.0.8) | GitHub asset digests and `SHA256SUMS` |
| `dscpkg` | [Bpoe/dscpkg v0.0.5](https://github.com/Bpoe/dscpkg/releases/tag/v0.0.5) | GitHub asset digests and `SHA256SUMS` |
| `fleetsyncd` | [Bpoe/fleetsync v0.0.5](https://github.com/Bpoe/fleetsync/releases/tag/v0.0.5) | GitHub asset digests and `SHA256SUMS` |
| `fleetcfgd` | [Bpoe/fleetcfg v0.0.12](https://github.com/Bpoe/fleetcfg/releases/tag/v0.0.12) | GitHub asset digests and `SHA256SUMS` |
| `secstore` | [Bpoe/secstore v0.0.2](https://github.com/Bpoe/secstore/releases/tag/v0.0.2) | GitHub asset digests and `SHA256SUMS` |

All listed releases have verified packages for both architectures.

## GitHub setup

1. In **Settings → Pages → Build and deployment**, set **Source** to **GitHub Actions**.
2. In **Settings → Environments**, create `apt-signing` and `github-pages`. For each, set **Deployment branches and tags** to **Selected branches and tags** and add a branch rule for `main`. Review changes to `main`, especially to the workflow and scripts that can access signing material.
3. Create a dedicated OpenPGP signing key on a trusted machine and configure the `apt-signing` environment as described below. Keep a secure backup of the key and its revocation certificate, and record the full public fingerprint so clients can verify it over a trusted channel.

### Signing key

Use a unique user ID for the key. GnuPG prompts for the key passphrase.

```sh
gpg --quick-generate-key 'Bpoe APT Archive <archive@example.org>' ed25519 sign 2y
gpg --list-keys --fingerprint 'Bpoe APT Archive'
```

Install the GitHub CLI on the machine holding the key and sign in with a GitHub account that can administer the repository. On Debian, run the following commands. If you're connected over SSH, complete the GitHub device login in your local browser using the URL and code shown in the terminal.

```sh
sudo apt-get update
sudo apt-get install gh
gh auth login --hostname github.com --git-protocol https --web
```

In Bash, replace the example value of `fingerprint` with the full fingerprint from GnuPG, with spaces removed. Enter the key passphrase interactively when prompted by `gh secret set`. Skip that command if the key has no passphrase.

```bash
fingerprint='REPLACE_WITH_YOUR_FULL_FINGERPRINT'
export GPG_TTY="$(tty)"
(
  set -e -o pipefail
  gh auth status --hostname github.com
  gpg --list-secret-keys "$fingerprint"
  gpg --armor --export-secret-keys "$fingerprint" |
    gh secret set APT_SIGNING_PRIVATE_KEY --env apt-signing --repo Bpoe/apt-repo
  gh secret set APT_SIGNING_PASSPHRASE --env apt-signing --repo Bpoe/apt-repo
  gpg --armor --export "$fingerprint" |
    gh variable set APT_PUBLIC_KEY --env apt-signing --repo Bpoe/apt-repo
  gh variable set APT_SIGNING_FINGERPRINT --env apt-signing --repo Bpoe/apt-repo --body "$fingerprint"
)
```

`APT_SIGNING_PRIVATE_KEY` is the ASCII-armored secret export. `APT_SIGNING_PASSPHRASE` is required for a passphrase-protected key. `APT_PUBLIC_KEY` holds the ASCII-armored public key or rotation bundle. The signing step exports only public key material into `archive-keyring.asc` and verifies both signatures using the configured signing identity from that public keyring.

### Rotation

Generate a new dedicated key before the old one expires. Use `gpg --armor --export "$old_fingerprint" "$new_fingerprint"` to export a public bundle and update `APT_PUBLIC_KEY` in `apt-signing`. Publish once with the old signer. Share both fingerprints through a trusted channel and have clients update their local keyrings to the bundle before switching signers. Then update `APT_SIGNING_PRIVATE_KEY`, `APT_SIGNING_PASSPHRASE`, and `APT_SIGNING_FINGERPRINT` for the new key and publish again. Once clients have switched, publish a public keyring containing only the new key and have clients refresh their installed copy. For a compromised signer, distribute a replacement key through a trusted channel and remove trust in the compromised key on clients.

## Install on Debian Trixie

After the first successful publication, download the keyring. Verify every full fingerprint against the fingerprints supplied by the repository maintainer through a trusted channel before installing it.

```sh
curl -fsSLo bpoe.asc https://bpoe.github.io/apt-repo/archive-keyring.asc
gpg --show-keys --fingerprint bpoe.asc
sudo install -d -m 0755 /etc/apt/keyrings
sudo install -m 0644 bpoe.asc /etc/apt/keyrings/bpoe.asc
```

Save the following as `/etc/apt/sources.list.d/bpoe.sources`.

```deb822
Types: deb
URIs: https://bpoe.github.io/apt-repo/
Suites: trixie
Components: main
Signed-By: /etc/apt/keyrings/bpoe.asc
```

```sh
sudo apt update
sudo apt install dsc dscd dscpkg fleetsyncd fleetcfgd secstore
```

## Manage package versions

1. Review the published stable upstream release. Record the exact tag, and for each architecture record the original asset filename and SHA-256. Cross-check upstream checksum files when published. You can inspect GitHub's asset metadata with `gh api repos/OWNER/REPO/releases/tags/TAG` and check the downloaded bytes with `sha256sum`.
2. Read the actual package metadata with `dpkg-deb -f FILE.deb Package Version Architecture`. Use a quoted Debian `version` from that output. For example, the DSC filename includes `3.3.0-1` but its control metadata reports `3.3.0`.
3. For a new package, add a mapping keyed by its Debian package name with its `repository` and a `releases` list. For an upgrade, add or replace a release entry. Every release entry must pin one asset per architecture.
4. Keep old release entries in the list to retain those versions. APT can request a retained version with `apt install PACKAGE=VERSION`. Removing an entry removes its indexes and pool files from future deployments.

Relevant pushes to `main` trigger publication automatically. To publish manually, open **Actions → APT repository → Run workflow**, select `main`, and run it. To restore a previous archive state, revert the manifest changes on `main` and let Actions regenerate and sign the archive with the current key. The original assets and their pinned bytes must still be available upstream. Clients with a version newer than the restored candidate may need to select the older version explicitly.

## Test on Debian Trixie

```sh
sudo apt-get update
sudo apt-get install apt-utils ca-certificates curl gpg gpg-agent gpgv python3 python3-yaml
python3 -m unittest discover -s tests -v
TEST_UPSTREAM=1 python3 -m unittest discover -s tests -v
```

The tests use temporary keys and disposable APT configuration. Fixture coverage includes both architectures and two retained DSC versions. The live test uses the available upstream packages. The publishing job additionally checks the complete signed artifact before upload, including both signatures, the exact indexes, APT updating with `Signed-By`, by-hash requests, and authenticated downloads for each pinned version.
