"""Tests for scripts/by-hash.py: index files served by hash, earlier generations
carried from the live site (fpgas-online/apt#29). No network: the live site is
a dict.

Run: python3 -m unittest discover -s tests -p 'test_*.py'
"""
import contextlib
import gzip
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/by-hash.py"
_loader = importlib.machinery.SourceFileLoader("by_hash", str(SCRIPT))
bh = importlib.util.module_from_spec(importlib.util.spec_from_loader("by_hash", _loader))
_loader.exec_module(bh)

SITE = "https://example.invalid/repo"


def release_for(files, kinds=("MD5Sum", "SHA1", "SHA256", "SHA512"), by_hash=True):
    """A Release like the index step writes, listing these {name: bytes} (and itself, as apt-ftparchive does)."""
    algo = {"MD5Sum": hashlib.md5, "SHA1": hashlib.sha1, "SHA256": hashlib.sha256, "SHA512": hashlib.sha512}
    lines = ["Origin: repo", "Codename: bookworm"] + (["Acquire-By-Hash: yes"] if by_hash else [])
    lines.append("Date: Thu, 17 Dec 2026 02:02:53 +0000")
    for kind in kinds:
        lines.append(f"{kind}:")
        for name, data in sorted(files.items()):
            lines.append(f" {algo[kind](data).hexdigest()} {len(data):16d} {name}")
        lines.append(f" {algo[kind](b'half').hexdigest()} {236:16d} Release")
    return "\n".join(lines) + "\n"


def index(version):
    packages = f"Package: p\nVersion: {version}\nFilename: ./p_{version}_all.deb\n\n".encode()
    return {"Packages": packages, "Packages.gz": gzip.compress(packages, mtime=0)}


class Site:
    """The live site: {path: bytes}, with fetch() as by-hash.py calls it."""

    def __init__(self):
        self.files = {}
        self.asked = []

    def fetch(self, url):
        self.asked.append(url)
        return self.files.get(url.removeprefix(SITE + "/"))

    def deploy(self, root, suites=("bookworm",)):
        """Replace the site with the tree about to be deployed, as Pages does."""
        self.files = {}
        for suite in suites:
            for p in (root / suite).rglob("*"):
                if p.is_file() and not p.name.startswith("."):
                    self.files[str(p.relative_to(root))] = p.read_bytes()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.site = Site()
        self._fetch = bh.fetch
        bh.fetch = self.site.fetch
        self.addCleanup(setattr, bh, "fetch", self._fetch)
        self.out = io.StringIO()

    def build(self, version, kinds=("MD5Sum", "SHA1", "SHA256", "SHA512")):
        """The tree the index step leaves for one publish of version `version`."""
        root = self.tmp / f"publish-{version}"
        suite = root / "bookworm"
        suite.mkdir(parents=True)
        files = index(version)
        for name, data in files.items():
            (suite / name).write_bytes(data)
        (suite / "Release").write_text(release_for(files, kinds))
        return root

    def publish(self, version, generations=3, kinds=("MD5Sum", "SHA1", "SHA256", "SHA512")):
        root = self.build(version, kinds)
        with contextlib.redirect_stdout(self.out):
            bh.carry(SITE, root, ["bookworm"], generations)
            bh.make(root, ["bookworm"], generations)
        self.site.deploy(root)
        return root

    def reachable(self, version):
        """Would a reader holding version's Release get every index it names, by hash, from the live site?"""
        files = index(version)
        for name, data in files.items():
            for kind, algo in (("SHA256", hashlib.sha256), ("SHA512", hashlib.sha512)):
                if self.site.files.get(f"bookworm/by-hash/{kind}/{algo(data).hexdigest()}") != data:
                    return False
        return True


class Sections(unittest.TestCase):
    def test_reads_sha256_and_sha512_and_skips_release_itself(self):
        files = index("1")
        got = bh.sections(release_for(files))
        self.assertEqual(set(got), {"SHA256", "SHA512"})
        self.assertEqual(set(got["SHA256"]), {"Packages", "Packages.gz"})
        self.assertEqual(got["SHA256"]["Packages"], (hashlib.sha256(files["Packages"]).hexdigest(),
                                                    len(files["Packages"])))

    def test_a_release_without_sha256_is_refused(self):
        with self.assertRaises(ValueError):
            bh.generation(release_for(index("1"), kinds=("MD5Sum", "SHA1")))


class Make(Base):
    def test_writes_a_copy_per_hash_type_and_names_the_generation(self):
        root = self.build("1")
        with contextlib.redirect_stdout(self.out):
            bh.make(root, ["bookworm"], 3)
        suite = root / "bookworm"
        for name, data in index("1").items():
            self.assertEqual((suite / f"by-hash/SHA256/{hashlib.sha256(data).hexdigest()}").read_bytes(), data)
            self.assertEqual((suite / f"by-hash/SHA512/{hashlib.sha512(data).hexdigest()}").read_bytes(), data)
        self.assertFalse((suite / "by-hash/MD5Sum").exists())
        manifest = json.loads((suite / bh.MANIFEST).read_text())
        self.assertEqual(len(manifest["generations"]), 1)
        self.assertEqual(manifest["generations"][0]["Packages"]["size"], len(index("1")["Packages"]))

    def test_only_the_hash_types_the_release_lists(self):
        root = self.build("1", kinds=("MD5Sum", "SHA1", "SHA256"))
        with contextlib.redirect_stdout(self.out):
            bh.make(root, ["bookworm"], 3)
        self.assertTrue((root / "bookworm/by-hash/SHA256").is_dir())
        self.assertFalse((root / "bookworm/by-hash/SHA512").exists())

    def test_a_release_that_does_not_ask_for_by_hash_is_refused(self):
        root = self.build("1")
        release = root / "bookworm/Release"
        release.write_text(release.read_text().replace("Acquire-By-Hash: yes\n", ""))
        with self.assertRaises(SystemExit):
            bh.make(root, ["bookworm"], 3)


class Generations(Base):
    def test_a_reader_holding_the_previous_release_still_finds_its_index(self):
        self.publish("1")
        self.publish("2")
        self.assertTrue(self.reachable("2"))
        self.assertTrue(self.reachable("1"))

    def test_three_generations_are_kept_and_the_oldest_is_dropped(self):
        for v in ("1", "2", "3", "4"):
            self.publish(v)
        self.assertEqual([self.reachable(v) for v in ("1", "2", "3", "4")], [False, True, True, True])
        manifest = json.loads(self.site.files["bookworm/" + bh.MANIFEST])
        self.assertEqual(len(manifest["generations"]), 3)

    def test_one_generation_carries_nothing(self):
        self.publish("1", generations=1)
        self.publish("2", generations=1)
        self.assertEqual([self.reachable(v) for v in ("1", "2")], [False, True])

    def test_the_first_publish_after_a_site_without_by_hash_carries_its_plain_files(self):
        # A site published by the old action: plain names only, no by-hash, no manifest.
        files = index("1")
        self.site.files = {f"bookworm/{n}": d for n, d in files.items()}
        self.site.files["bookworm/Release"] = release_for(files, by_hash=False).encode()
        self.publish("2")
        self.assertTrue(self.reachable("1"))
        self.assertTrue(self.reachable("2"))

    def test_a_live_file_that_does_not_match_its_release_is_not_carried(self):
        # A stale edge: the live Release is version 1's, its Packages.gz is something else.
        files = index("1")
        self.site.files = {"bookworm/Packages": files["Packages"], "bookworm/Packages.gz": b"stale",
                           "bookworm/Release": release_for(files).encode()}
        root = self.publish("2")
        self.assertIn("not on the live site as its Release says", self.out.getvalue())
        manifest = json.loads((self.site.files["bookworm/" + bh.MANIFEST]))
        self.assertEqual(len(manifest["generations"]), 1)  # version 1 was not carried whole
        self.assertTrue((root / "bookworm/by-hash/SHA256" / hashlib.sha256(files["Packages"]).hexdigest()).exists())

    def test_carry_asks_for_the_hash_name_first(self):
        self.publish("1")
        self.site.asked.clear()
        self.publish("2")
        asked = [u.removeprefix(SITE + "/") for u in self.site.asked]
        p1 = hashlib.sha256(index("1")["Packages"]).hexdigest()
        self.assertIn(f"bookworm/by-hash/SHA256/{p1}", asked)
        self.assertNotIn("bookworm/Packages", asked)

    def test_an_unreadable_live_manifest_carries_only_the_live_release(self):
        self.publish("1")
        self.publish("2")
        self.site.files["bookworm/" + bh.MANIFEST] = b"{not json"
        self.publish("3")
        self.assertEqual([self.reachable(v) for v in ("1", "2", "3")], [False, True, True])
        self.assertIn("cannot be read", self.out.getvalue())

    def test_an_empty_live_site_carries_nothing(self):
        self.publish("1")
        self.assertTrue(self.reachable("1"))


class Measure(Base):
    def test_counts_each_copy_times_the_generations(self):
        self.publish("1")
        files = index("1")
        one = 2 * (len(files["Packages"]) + len(files["Packages.gz"]))  # SHA256 + SHA512
        self.assertEqual(bh.measure(SITE, ["bookworm"], 3), 3 * one)
        self.assertEqual(bh.measure(SITE, ["sid"], 3), 0)


class Cli(Base):
    def test_generations_below_one_is_refused(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            bh.main(["make", "--apt-root", str(self.tmp), "--suites", "bookworm", "--generations", "0"])


if __name__ == "__main__":
    unittest.main()
