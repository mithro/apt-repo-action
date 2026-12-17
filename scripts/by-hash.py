#!/usr/bin/env python3
"""Serve each suite's index files by their hash too, and keep earlier generations reachable.

GitHub Pages caches every file for 10 minutes (Cache-Control: max-age=600),
each file on its own, so for a while after a deploy a reader can get the new
Release with the old Packages.gz, or the old Release with the new one, and
`apt-get update` fails: "File has unexpected size ... Mirror sync in progress?"
(fpgas-online/apt#29).

The cure is the one Debian's own archive uses. Release says
"Acquire-By-Hash: yes" (written by the index step), and every index file it
lists is also published as <suite>/by-hash/<hash type>/<digest>. apt then
fetches each index under the digest its Release promised: a name that can only
ever hold those bytes, so no cache can hand it the wrong ones. apt asks only
for the strongest hash type the Release lists (SHA512 if it is there, else
SHA256), and falls back to the plain name if that copy is missing, so one copy
is written per index file, under that type.
This works for flat repositories ("deb URL/<suite> ./"): apt asks for
<suite>/./by-hash/SHA512/<digest>.

A Pages deploy replaces the whole site, so a reader holding the previous
Release (from a cache, or because it fetched it just before the deploy) needs
the previous generation's by-hash files to still be there. `carry` fetches
them from the live site and writes them into the deploy: the live Release's
files, and those of the generations the live site itself still carried, as
listed in <suite>/by-hash/generations.json, up to --generations in all with
the new one. Each file is checked against the SHA256 and size its Release
promised. Carrying is best effort, like keep-history.py: anything missing or
not matching is reported and skipped, never a failed publish.

usage:
    by-hash.py make --apt-root DIR --suites "S1 S2"
        after the index step: write the new generation's copies and the
        generations.json that names it first.
    by-hash.py carry --site URL --apt-root DIR --suites "S1 S2" [--generations N]
        before `make`: copy earlier generations' files from the live site.
    by-hash.py measure --site URL --suites "S1 S2" [--generations N]
        print about how many bytes the by-hash trees will add (for keep-history.py).
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import pathlib
import sys
import urllib.error
import urllib.request

# The hash types apt can choose (strongest first). apt never asks for MD5Sum or
# SHA1 by hash while one of these is listed.
KINDS = ("SHA512", "SHA256")
DIGEST = {"SHA512": hashlib.sha512, "SHA256": hashlib.sha256}
# apt-ftparchive run inside a flat repository lists the half-written Release
# itself; that entry is not an index.
NOT_INDEXES = {"Release", "InRelease", "Release.gpg"}
MANIFEST = "by-hash/generations.json"
DEFAULT_GENERATIONS = 3


def is_digest(kind: str, value: object) -> bool:
    return isinstance(value, str) and len(value) == DIGEST[kind]().digest_size * 2 and \
        all(c in "0123456789abcdef" for c in value)


def sections(release: str) -> dict[str, dict[str, tuple[str, int]]]:
    """{hash type: {file name: (digest, size)}} for each SHA256/SHA512 section of a Release."""
    out: dict[str, dict[str, tuple[str, int]]] = {}
    kind = None
    for line in release.splitlines():
        if not line.startswith(" "):
            name = line.rstrip(":")
            kind = name if line.endswith(":") and name in KINDS else None
            continue
        if kind:
            parts = line.split()
            if len(parts) != 3:
                raise ValueError(f"malformed {kind} line in Release: {line!r}")
            digest, size, name = parts
            if not is_digest(kind, digest):
                raise ValueError(f"malformed {kind} digest in Release: {digest!r}")
            if name not in NOT_INDEXES:
                out.setdefault(kind, {})[name] = (digest, int(size))
    return out


def generation(release: str) -> dict:
    """One generation as the manifest records it: {file: {"size": n, "SHA256": d, ...}}."""
    files: dict[str, dict] = {}
    for kind, entries in sections(release).items():
        for name, (digest, size) in entries.items():
            entry = files.setdefault(name, {"size": size})
            if entry["size"] != size:
                raise ValueError(f"{name}: Release gives two sizes ({entry['size']}, {size})")
            entry[kind] = digest
    if not any("SHA256" in e for e in files.values()):
        raise ValueError("Release has no SHA256 section")
    return files


def strongest(entry: dict) -> str:
    """The hash type apt asks for by hash: the strongest the Release lists for this file."""
    return next(kind for kind in KINDS if kind in entry)


def copies(files: dict) -> list[tuple[str, str]]:
    """[(relative by-hash path, SHA256 of the content)] for every copy a generation needs."""
    return [(f"by-hash/{strongest(entry)}/{entry[strongest(entry)]}", entry["SHA256"])
            for entry in files.values()]


def warn(message: str) -> None:
    """A GitHub warning annotation. On stderr, so `measure`'s stdout is only its number."""
    print(f"::warning::{message}", file=sys.stderr, flush=True)


def fetch(url: str) -> bytes | None:
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache",
                                               "User-Agent": "apt-repo-action by-hash"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code != 404:
            warn(f"{url}: HTTP {e.code}")
        return None
    except (OSError, http.client.HTTPException) as e:
        # URLError and timeouts are OSErrors; a reset or short read mid-body is
        # an OSError or an HTTPException. Carrying is best effort: never fail.
        warn(f"{url}: {e!r}")
        return None


def write_copies(suite_dir: pathlib.Path, files: dict, data_of) -> int:
    """Write a generation's copies; data_of(name, entry) gives the bytes or None. Returns bytes written."""
    written = 0
    for name, entry in sorted(files.items()):
        targets = [strongest(entry)]
        if all((suite_dir / "by-hash" / kind / entry[kind]).exists() for kind in targets):
            continue
        data = data_of(name, entry)
        if data is None:
            continue
        for kind in targets:
            out = suite_dir / "by-hash" / kind / entry[kind]
            if DIGEST[kind](data).hexdigest() != entry[kind]:
                raise ValueError(f"{name}: content does not match its {kind}")
            if not out.exists():
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(data)
                written += len(data)
    return written


def live_generations(site: str, suite: str) -> list[dict]:
    """The live site's generations, newest first: its Release, then those its manifest lists."""
    release = fetch(f"{site}/{suite}/Release")
    if release is None:
        return []
    try:
        gens = [generation(release.decode())]
    except ValueError as e:
        warn(f"{suite}: the live Release cannot be read ({e}); carrying nothing")
        return []
    manifest = fetch(f"{site}/{suite}/{MANIFEST}")
    if manifest is not None:
        try:
            listed = json.loads(manifest)["generations"]
            if not isinstance(listed, list):
                raise TypeError(f"generations is a {type(listed).__name__}, not a list")
        except (ValueError, KeyError, TypeError) as e:
            warn(f"{suite}: the live {MANIFEST} cannot be read ({e}); carrying only its Release")
            listed = []
        for i, files in enumerate(listed):
            problem = invalid(files)
            if problem:
                warn(f"{suite}: generation {i} in the live {MANIFEST} is skipped: {problem}")
            elif files not in gens:
                gens.append(files)
    return gens


def invalid(files: object) -> str | None:
    """Why a generation read from a live manifest cannot be carried, or None if it can."""
    if not isinstance(files, dict) or not files:
        return "not a non-empty object"
    for name, entry in files.items():
        if not isinstance(name, str) or not name:
            return f"bad file name {name!r}"
        if not isinstance(entry, dict) or not isinstance(entry.get("size"), int):
            return f"{name}: no size"
        for kind in KINDS:
            # The digest becomes a file path under by-hash/: only hex of the right length.
            if kind in entry and not is_digest(kind, entry[kind]):
                return f"{name}: bad {kind}"
        if "SHA256" not in entry:
            return f"{name}: no SHA256"
    return None


def carry(site: str, apt_root: pathlib.Path, suites: list[str], generations: int) -> None:
    for suite in suites:
        suite_dir = apt_root / suite
        gens = live_generations(site, suite)[: generations - 1]
        total = 0
        kept = []
        for files in gens:
            def data_of(name, entry):
                # By hash first: that is what is guaranteed to hold these bytes.
                # The plain name only for a site published before by-hash existed.
                kind = strongest(entry)
                for path in (f"by-hash/{kind}/{entry[kind]}", name):
                    data = fetch(f"{site}/{suite}/{path}")
                    if data is not None and len(data) == entry["size"] and \
                            hashlib.sha256(data).hexdigest() == entry["SHA256"]:
                        return data
                warn(f"{suite}/{name} ({entry['SHA256'][:12]}): not on the live site "
                     f"as its Release says; that generation's copy is not carried")
                return None
            try:
                total += write_copies(suite_dir, files, data_of)
            except ValueError as e:
                warn(f"{suite}: {e}; not carried")
                continue
            if all((suite_dir / path).exists() for path, _ in copies(files)):
                kept.append(files)
        (suite_dir / ".by-hash-carried.json").write_text(json.dumps(kept))
        print(f"{suite}: carried {len(kept)} earlier generation(s) by hash ({total / 1e6:.1f} MB)")


def make(apt_root: pathlib.Path, suites: list[str], generations: int) -> None:
    for suite in suites:
        suite_dir = apt_root / suite
        release = (suite_dir / "Release").read_text()
        if "\nAcquire-By-Hash: yes\n" not in f"\n{release}":
            raise SystemExit(f"{suite}/Release does not say Acquire-By-Hash: yes")
        new = generation(release)
        written = write_copies(suite_dir, new, lambda name, entry: (suite_dir / name).read_bytes())
        carried_file = suite_dir / ".by-hash-carried.json"
        carried = json.loads(carried_file.read_text()) if carried_file.exists() else []
        carried_file.unlink(missing_ok=True)
        gens = [new] + [g for g in carried if g != new][: generations - 1]
        for files in gens:
            for path, _ in copies(files):
                if not (suite_dir / path).exists():
                    raise SystemExit(f"{suite}/{path}: listed in {MANIFEST} but not written")
        (suite_dir / MANIFEST).write_text(json.dumps({"generations": gens}, indent=1, sort_keys=True) + "\n")
        size = sum(p.stat().st_size for p in (suite_dir / "by-hash").rglob("*") if p.is_file())
        print(f"{suite}: by-hash holds {len(gens)} generation(s), {size / 1e6:.1f} MB "
              f"({written / 1e6:.1f} MB new)")


def measure(site: str, suites: list[str], generations: int) -> int:
    """Bytes the by-hash trees will hold: the live generation's copies, times the generations kept."""
    total = 0
    for suite in suites:
        gens = live_generations(site, suite)
        if not gens:
            continue
        one = sum(entry["size"] for entry in gens[0].values())
        total += one * generations
    return total


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("make", "carry", "measure"):
        p = sub.add_parser(name)
        p.add_argument("--suites", required=True, help="space-separated suites")
        p.add_argument("--generations", type=int, default=DEFAULT_GENERATIONS,
                       help="generations reachable by hash, the new one included")
        if name != "measure":
            p.add_argument("--apt-root", required=True, type=pathlib.Path)
        if name != "make":
            p.add_argument("--site", required=True, help="live site URL")
    args = ap.parse_args(argv)
    if args.generations < 1:
        ap.error("--generations must be at least 1")
    suites = args.suites.split()
    if args.cmd == "make":
        make(args.apt_root, suites, args.generations)
    elif args.cmd == "carry":
        carry(args.site.rstrip("/"), args.apt_root, suites, args.generations)
    else:
        print(measure(args.site.rstrip("/"), suites, args.generations))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
