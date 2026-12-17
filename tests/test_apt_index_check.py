"""Tests for scripts/apt-index-check.py: wait until a repository's index matches its Release
(fpgas-online/apt#29). No network: the site is a dict.

Run: python3 -m unittest discover -s tests -p 'test_*.py'
"""
import contextlib
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/apt-index-check.py"
_loader = importlib.machinery.SourceFileLoader("apt_index_check", str(SCRIPT))
aic = importlib.util.module_from_spec(importlib.util.spec_from_loader("apt_index_check", _loader))
_loader.exec_module(aic)

BASE = "https://example.invalid"
PACKAGES = b"Package: p\nVersion: 2\n\n"
FILES = {"Packages": PACKAGES, "Packages.gz": gzip.compress(PACKAGES, mtime=0)}


def release(by_hash):
    lines = ["Origin: r", "Codename: bookworm"] + (["Acquire-By-Hash: yes"] if by_hash else [])
    for kind, algo in (("SHA256", hashlib.sha256), ("SHA512", hashlib.sha512)):
        lines.append(f"{kind}:")
        lines += [f" {algo(d).hexdigest()} {len(d)} {n}" for n, d in sorted(FILES.items())]
        lines.append(f" {algo(b'x').hexdigest()} 236 Release")
    return "\n".join(lines) + "\n"


def signed(text):
    return ("-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n" + text +
            "-----BEGIN PGP SIGNATURE-----\n\nxx\n-----END PGP SIGNATURE-----\n").encode()


def site(by_hash=True, stale=False):
    files = {f"bookworm/InRelease": signed(release(by_hash))}
    for name, data in FILES.items():
        files[f"bookworm/{name}"] = b"old" if stale and name == "Packages.gz" else data
        if by_hash:
            files[f"bookworm/by-hash/SHA512/{hashlib.sha512(data).hexdigest()}"] = data
    return files


class Check(unittest.TestCase):
    def use(self, *sites):
        """Serve each site in turn, one per try."""
        self.tries = list(sites)
        current = {"files": self.tries[0], "now": 0.0}

        def fetch(url):
            return current["files"].get(url.removeprefix(BASE + "/"))

        def sleep(seconds):
            current["now"] += seconds
            if len(self.tries) > 1:
                self.tries.pop(0)
            current["files"] = self.tries[0]

        self._saved = (aic.fetch, aic.time.sleep, aic.time.monotonic)
        aic.fetch, aic.time.sleep, aic.time.monotonic = fetch, sleep, lambda: current["now"]
        self.addCleanup(self._restore)

    def _restore(self):
        aic.fetch, aic.time.sleep, aic.time.monotonic = self._saved

    def run_check(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = aic.main([BASE, "bookworm", *extra])
        return rc, out.getvalue()

    def test_a_consistent_repository_passes_at_once(self):
        self.use(site())
        rc, out = self.run_check()
        self.assertEqual(rc, 0)
        self.assertIn("consistent (try 1)", out)

    def test_a_stale_packages_gz_is_found_and_waited_out(self):
        self.use(site(stale=True), site())
        rc, out = self.run_check("--interval", "1", "--timeout", "60")
        self.assertEqual(rc, 0)
        self.assertIn("bookworm/Packages.gz: 3 bytes", out)
        self.assertIn("consistent (try 2)", out)

    def test_still_stale_at_the_timeout_fails(self):
        self.use(site(stale=True), site(stale=True), site(stale=True))
        rc, out = self.run_check("--interval", "30", "--timeout", "60")
        self.assertEqual(rc, 1)
        self.assertIn("still not consistent", out)

    def test_by_hash_copies_are_checked_when_the_release_asks_for_them(self):
        broken = site()
        digest = hashlib.sha512(FILES["Packages.gz"]).hexdigest()
        del broken[f"bookworm/by-hash/SHA512/{digest}"]
        self.use(broken)
        rc, out = self.run_check("--timeout", "0")
        self.assertEqual(rc, 1)
        self.assertIn(f"by-hash/SHA512/{digest}: missing", out)

    def test_without_by_hash_only_the_plain_names_are_checked(self):
        self.use(site(by_hash=False))
        self.assertEqual(self.run_check("--timeout", "0")[0], 0)

    def test_a_release_without_inrelease_is_read_from_release(self):
        files = site()
        files["bookworm/Release"] = release(True).encode()
        del files["bookworm/InRelease"]
        self.use(files)
        self.assertEqual(self.run_check("--timeout", "0")[0], 0)

    def test_a_server_error_is_retried_not_fatal(self):
        self.use(site(), site())
        calls = {"n": 0}
        inner = aic.fetch

        def flaky(url):
            calls["n"] += 1
            if calls["n"] == 1:
                raise aic.urllib.error.HTTPError(url, 503, "busy", None, None)
            return inner(url)
        aic.fetch = flaky
        rc, out = self.run_check("--interval", "1", "--timeout", "60")
        self.assertEqual(rc, 0)
        self.assertIn("503", out)
        self.assertIn("consistent (try 2)", out)

    def test_a_missing_suite_fails(self):
        self.use({})
        rc, out = self.run_check("--timeout", "0")
        self.assertEqual(rc, 1)
        self.assertIn("no InRelease or Release", out)


if __name__ == "__main__":
    unittest.main()
