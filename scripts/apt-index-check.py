#!/usr/bin/env python3
"""Wait until a flat apt repository's index is consistent: every file its Release names matches.

For a few minutes after a GitHub Pages deploy, a CDN edge (or an apt-cacher-ng
in front of it) can serve a new Release with an old Packages.gz, and
`apt-get update` fails with "File has unexpected size ... Mirror sync in
progress?" (fpgas-online/apt#29). Run this before anything that runs apt
against the repository (a root build, a converge): it fetches each suite's
InRelease (or Release), then every index file it names, and compares size and
SHA256. A repository that says Acquire-By-Hash is checked the way apt reads it,
under by-hash/<strongest hash listed>/<digest>, and also under the plain name,
since an older apt or a proxy may ask for that.

It retries until every suite matches or --timeout passes (default 600 s, Pages'
max-age), then exits 0 (consistent) or 1 (still not, with what differed).

usage:
    apt-index-check.py BASE_URL SUITE [SUITE ...] [--timeout 600] [--interval 30]
    apt-index-check.py https://apt.fpgas.online bookworm trixie
    apt-index-check.py http://10.21.0.1:3142/fpgas-online bookworm   # through apt-cacher-ng
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import re
import sys
import time
import urllib.error
import urllib.request

NOT_INDEXES = {"Release", "InRelease", "Release.gpg"}


def fetch(url: str) -> bytes | None:
    req = urllib.request.Request(url, headers={"User-Agent": "apt-index-check"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def release_text(base: str, suite: str) -> str | None:
    """The Release fields, from InRelease (signature stripped) or Release."""
    signed = fetch(f"{base}/{suite}/InRelease")
    if signed is not None:
        text = signed.decode()
        m = re.search(r"-----BEGIN PGP SIGNED MESSAGE-----\n(?:Hash: .*\n)*\n(.*?)\n-----BEGIN PGP SIGNATURE-----",
                      text, re.S)
        return m.group(1) if m else text
    plain = fetch(f"{base}/{suite}/Release")
    return plain.decode() if plain is not None else None


def entries(release: str, kind: str) -> dict[str, tuple[str, int]]:
    """{file: (digest, size)} from one hash section of a Release ("SHA256:", "SHA512:")."""
    out: dict[str, tuple[str, int]] = {}
    in_section = False
    for line in release.splitlines():
        if not line.startswith(" "):
            in_section = line == f"{kind}:"
            continue
        if in_section:
            digest, size, name = line.split()
            if name not in NOT_INDEXES:
                out[name] = (digest, int(size))
    return out


def problems(base: str, suite: str) -> list[str]:
    """What does not match in one suite now; [] if consistent."""
    release = release_text(base, suite)
    if release is None:
        return [f"{suite}: no InRelease or Release"]
    sha256 = entries(release, "SHA256")
    if not sha256:
        return [f"{suite}: its Release lists no SHA256 index files"]
    # apt asks by hash only for the strongest type listed.
    sha512 = entries(release, "SHA512")
    by_hash = re.search(r"^Acquire-By-Hash: yes$", release, re.M) is not None
    found = []
    for name, (digest, size) in sorted(sha256.items()):
        paths = [name]
        if by_hash:
            paths.append(f"by-hash/SHA512/{sha512[name][0]}" if name in sha512 else f"by-hash/SHA256/{digest}")
        for path in paths:
            data = fetch(f"{base}/{suite}/{path}")
            if data is None:
                # apt does not need every compression variant a Release lists.
                if path == name and not name.endswith(".gz") and name != "Packages":
                    continue
                found.append(f"{suite}/{path}: missing")
            elif len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                found.append(f"{suite}/{path}: {len(data)} bytes, Release says {size} (or the SHA256 differs)")
    return found


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("base", help="repository base URL (the part before /<suite>/)")
    ap.add_argument("suites", nargs="+")
    ap.add_argument("--timeout", type=float, default=600, help="seconds to keep retrying (default 600)")
    ap.add_argument("--interval", type=float, default=30, help="seconds between tries (default 30)")
    args = ap.parse_args(argv)
    base = args.base.rstrip("/")
    deadline = time.monotonic() + args.timeout
    attempt = 0
    while True:
        attempt += 1
        found = []
        for suite in args.suites:
            try:
                found += problems(base, suite)
            except (OSError, http.client.HTTPException) as e:
                # A server error, reset or timeout is the kind of trouble to wait out.
                found.append(f"{suite}: {e!r}")
        if not found:
            print(f"{base}: {' '.join(args.suites)} consistent (try {attempt})")
            return 0
        print(f"try {attempt}: not consistent yet: " + "; ".join(found), flush=True)
        if time.monotonic() + args.interval > deadline:
            print(f"::error::{base}: still not consistent after {args.timeout:.0f} s", flush=True)
            return 1
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
