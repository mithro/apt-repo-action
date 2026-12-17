# apt-repo-action

Shared GitHub Actions for publishing Debian packages from a source repository as
a **signed, multi-distribution APT repository on GitHub Pages**.

One flat repository per suite (`<pages-url>/<suite>/`), so the same package
version can ship for bookworm, trixie and sid without filenames colliding.

Every repository published with it looks the same: key `<repo>.gpg`, keyring
`/etc/apt/keyrings/<repo>.gpg`, `Origin: <repo>`, one generated index page.
**[docs/conventions.md](docs/conventions.md)** is the convention for the published
repository, and **[docs/packaging.md](docs/packaging.md)** the convention for
building the packages: branches, workflow names, suites, architectures and
versions. This README covers using the workflow.

## What is here

| path | kind | what it does |
|---|---|---|
| `action.yml` | composite | Index and sign a tree of per-suite `.deb` directories |
| `.github/workflows/publish-apt.yml` | reusable workflow | Collect build artifacts → index+sign → deploy to Pages |
| `.github/workflows/build-deb.yml` | reusable workflow | Build every suite and architecture the declaration names, install-test each suite, upload the artifacts publish-apt collects |
| `build-deb/action.yml` | composite | `dpkg-buildpackage` in `debian:<suite>`, or a Raspbian root for `raspbian-<codename>`, for one architecture |
| `scripts/build-matrix.py` | script | `build-deb.yml`'s plan: suites, architectures, runners, which job builds the `Architecture: all` packages |
| `scripts/install-test.sh` | script | `build-deb.yml`'s install test, run in a clean container of the suite |
| `scripts/install-guard.sh` | script | For an end-to-end test that installs tools of its own: fail if they changed anything our packages run with |
| `collect-debs/action.yml` | composite | Download a run's `debs-<suite>-<arch>` artifacts into one directory per suite (publish-apt's first step) |
| `scripts/make-index.py` | script | Generate the repository landing page |
| `scripts/collect-debs.py` | script | List the run's artifacts for `collect-debs`, and regroup their `.deb`s by suite |
| `scripts/check-keyrings.py` | script | Fail the publish if a keyring's format contradicts its extension |
| `scripts/carry-over.py` | script | Keep serving a previous layout, frozen, while clients move (`legacy-paths`) |
| `scripts/keep-history.py` | script | Keep earlier package versions from the live site, up to `size-limit-mb` |
| `scripts/by-hash.py` | script | Serve each index file by its hash too, and carry the previous generations forward, so a CDN serving old and new files at once cannot break `apt-get update` |
| `scripts/apt-index-check.py` | script | Wait until a repository's index files all match its Release (run before anything that runs apt against it right after a publish) |
| `.github/workflows/sync-mirror.yml` | reusable workflow | A mirror repository's sync: copy upstream's branches and tags exactly, and start `deb.yml` when the built branch moved |
| `scripts/sync-mirror.py` | script | `sync-mirror.yml`'s copy, driven by the declaration's `upstream` and `[mirror]` |
| `scripts/apt-sources.py` | script | The dependency repositories a declaration's `[[depends]]` names: resolve, fetch the keys, write an apt setup for `build-deb` and install tests |
| `scripts/bundle-depends.py` | script | For a `[[depends]]` with `bundle`: copy the packages ours need from it, verified against its signed index, into our suites (publish-apt), and say whether they are out of date |
| `.github/workflows/refresh-bundled.yml` | reusable workflow | On a schedule: republish when a bundled dependency repository has something newer |
| `scripts/lintian-report.py` | script | Turn `build-deb`'s lintian run into annotations, a job-summary table and counts |
| `tests/` + `.github/workflows/selftest.yml` | self-test | Publish with this checkout, then install from it on bookworm, trixie, jammy and noble |

Most callers want the **reusable workflow** — it owns the `pages: write` /
`id-token: write` permissions and the `github-pages` environment, which a
composite action cannot declare on a caller's behalf.

## Usage

The `deb.yml` every repository uses, in outline; [docs/packaging.md](docs/packaging.md)
fixes each name and value.

```yaml
name: Debian packages
on:
  push:
    branches: [main]      # the default branch: `packaging` for a fork
  pull_request:           # preview packages, never published
  workflow_dispatch:

# Least privilege by default. Only the publish job raises this, and only for
# itself -- see "Permissions" below.
permissions:
  contents: read

concurrency:
  group: deb-${{ github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

jobs:
  build-deb:
    # Suites and architectures from .github/apt-packaging.toml.
    uses: mithro/apt-repo-action/.github/workflows/build-deb.yml@main

  publish-apt:
    # Never publish from a pull request: that would overwrite the live
    # repository with packages built from unreviewed code.
    if: github.event_name != 'pull_request' && github.ref_name == github.event.repository.default_branch
    needs: build-deb
    # Scoped to this job alone, NOT to the workflow.
    permissions:
      contents: read
      pages: write
      id-token: write
    uses: mithro/apt-repo-action/.github/workflows/publish-apt.yml@main
    with:
      suites: ${{ needs.build-deb.outputs.suites }}
      description: "What these packages are, in one line"
    secrets:
      gpg-private-key: ${{ secrets.APT_GPG_PRIVATE_KEY }}
```

A `test` job goes before `build-deb`, which then takes `needs: test`.
`build-deb.yml` plans the builds from the repository's declaration
(`suites`, `architectures`; see
[The declaration](docs/packaging.md#the-declaration)), runs each suite and
architecture on the right runner (armhf on the arm64 runners,
natively where the machine can run 32-bit ARM and else under QEMU,
riscv64 under QEMU, Raspbian in an ARMv6 root), builds the
`Architecture: all` packages in exactly one job per suite, keeps `-dbgsym`
packages over 10 MB out of apt, and install-tests each suite in a clean
container, running `packaging/install-test.sh` if there is one and
`<command> --version` otherwise. Its inputs (`suites`, `architectures`,
`source-dir`, `version-script`, `build-deps`, `dbgsym-limit-mb`,
`install-test-options`) are documented in the workflow.

A repository that needs its own build job (nfpm, a patch series, extra
steps around the build) uses the `build-deb` action in it instead, one job
per suite and architecture:

```yaml
      - name: Build
        uses: mithro/apt-repo-action/build-deb@main
        with:
          suite: ${{ matrix.suite }}      # trixie, ..., raspbian-trixie
          arch: ${{ matrix.arch }}        # amd64, ..., or all
      - uses: actions/upload-artifact@v7
        with:
          name: debs-${{ matrix.suite }}-${{ matrix.arch }}
          path: built-debs/*.deb
```

## Permissions

Put the Pages permissions on the **publish job**, not at workflow level.

A job that calls a reusable workflow carries its own `permissions` block, and
that becomes the maximum available to the called workflow. Granting
`pages: write` and `id-token: write` at workflow level instead hands those
scopes to every job — including build jobs that run Docker, clone third-party
sources, and on pull requests compile unreviewed code. None of those should
hold a token that can write to Pages.

The failure mode if you grant too little is loud rather than subtle: the run
ends in `startup_failure` before any job begins, because the called workflow
cannot escalate beyond its caller.

The artifact name **must** be `debs-<suite>` or start `debs-<suite>-`, normally `debs-<suite>-<arch>`;
further suffixes are allowed (`debs-bookworm-armhf-openocd-stable`). The publish
workflow regroups each artifact under the longest suite in `suites` that its
name starts with, so a suite may contain a dash (`debs-raspbian-trixie-armhf`).
It does so with [`collect-debs/`](collect-debs/action.yml), which lists the run's
artifacts through the API before downloading them. publish-apt's token has no
`actions: read`, and that works because the repository is public (the
self-test checks it with a `contents: read` token). A private repository
can't publish through it as it is (see docs/packaging.md, "Workflows").

The index page is generated for every repository. To say something about the
packages, put an HTML fragment in `packaging/apt-intro.html`.

## Suites, architectures and versions

All three are fixed by [docs/packaging.md](docs/packaging.md):

- **Suites**: Debian stable, testing and unstable (trixie, forky, sid) plus the
  Raspbian releases of the same codenames. bookworm only for the reasons
  listed there.
- **Architectures**: amd64, i386, arm64, armhf and riscv64, or `all` alone.
  A smaller set only for hardware-specific packages.
- **Versions**: from `git describe` counts, never dates. Every push to the
  default branch is a new, higher version, with a `~deb<R>` suffix per suite
  and `~pr<P>` for pull request previews.

Earlier versions stay published, and installable as `<package>=<version>`,
while the site fits in `size-limit-mb` (default 900 MB of GitHub Pages' 1 GB):
see "One layout" in [docs/conventions.md](docs/conventions.md). A repository
with large packages keeps fewer; `size-limit-mb: 0` keeps none.

## Does a shared *build* action make sense?

Partly, and `build-deb/` is the part that does. Across the repositories using
this pattern the build step falls into three families:

1. **`dpkg-buildpackage` from a `debian/` directory** — the majority. The only
   things that vary are the suite, the architecture and the extra build
   dependencies. This is worth sharing, and is what `build-deb/` implements.
2. **Go projects packaged with `nfpm`** — cross-compilation and an `nfpm.yaml`
   replace the whole Debian toolchain. Almost nothing is shared with (1) beyond
   the artifact naming and the version, so these keep their own build job and
   take the version from [`deb-version/`](deb-version/action.yml).
3. **`Architecture: all`** (shell, pure Python) — one build per suite. These
   are family (1) with `arch: all`: `build-deb` builds them once per suite, on
   the runner's own architecture.

So: share the publish half everywhere, and the build half for every
`dpkg-buildpackage` repository. Family (2) uploads `debs-<suite>-<arch>`
artifacts itself and calls the publish workflow unchanged.

`build-deb` stamps the version with the shared
[`scripts/deb-version.py`](scripts/deb-version.py) (Set B, its patch series
form, and Set A with `version-args: --owner-tag <owner-tag> --upstream-branch
upstream`, each with the `~deb<R>` and `~pr<P>` suffixes of
[docs/packaging.md](docs/packaging.md#versions)). A
repository that still carries its own `packaging/deb-version.py` keeps using
it, with a warning, until it is migrated: see
[Moving a repository to the shared build](docs/packaging.md#moving-a-repository-to-the-shared-build).

`build-deb` then runs `lintian` on the packages it built. Its errors and
warnings become annotations and a table in the job summary, and don't fail
the build: set `lintian: error` to make errors fail it, or `lintian: off` to
skip it. lintian not being able to run at all fails the build in either mode
(see [Package contents](docs/packaging.md#package-contents)).

A build dependency Debian doesn't have for a suite comes from a dependency
repository, ours or anyone else's, declared as a `[[depends]]` in the
repository's `.github/apt-packaging.toml`:

```toml
[[depends]]
repo = "mithro/paho-mqtt-bookworm"   # one of ours: site and key from GitHub
suites = ["bookworm"]
reason = "python3-paho-mqtt (>= 2) is not in bookworm"
```

`build-deb` adds each one declared for the suite, signed-by its own key,
before `apt-get build-dep`, and fails if one can't be fetched and verified.
Its `apt-sources` output gives the install test the same repositories. See
[Dependency repositories](docs/packaging.md#dependency-repositories) for
the explicit form, for a repository that isn't ours.

With `bundle = true`, publish-apt also serves the packages ours need from a
dependency repository from our own suites, verified against its signed
index and signed with our key, so users add only our repository
([Bundling a dependency repository](docs/packaging.md#bundling-a-dependency-repository)).

## Signing

Each repository has **its own** signing key, referenced by consumers with
`signed-by=`. The private half is the `APT_GPG_PRIVATE_KEY` repository secret.

`action.yml` **refuses to publish an unsigned repository**. An unsigned repo can
only be consumed with `[trusted=yes]`, which is not an acceptable default.

The key is published as `<repo>.gpg` (binary) and `<repo>.asc` (armoured). See
[docs/signing.md](docs/signing.md) for why both, and for the self-test. The
`keyring-name` and `origin` inputs are deprecated: a value other than the
repository name still works, with a warning, until its caller is migrated.

## Limitations

- `build-deb` builds in `debian:<suite>` or a Raspbian root; Ubuntu suites
  need an image-name input. Not yet implemented.
- `publish-apt` advertises one architecture list for every suite, so a
  repository building riscv64 also advertises it in bookworm, which has
  none (docs/compliance-plan.md, section 3).
- Suites are indexed as `Suite: stable` regardless of the codename, matching the
  existing repositories.
