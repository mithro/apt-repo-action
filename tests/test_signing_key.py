"""scripts/signing-key.sh: the signing key is never stored readable (#3).

The secret part of the key is looked for in every file of gpg's home, in each
form gpg might write it. The first test does the same after a plain import,
which is what action.yml did, and must find it: else the search proves nothing.
"""

import base64
import os
import pathlib
import shutil
import signal
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts/signing-key.sh"
RAM = pathlib.Path("/dev/shm")


def in_memory(path):
    return subprocess.run(["stat", "--file-system", "--format=%T", path], capture_output=True, text=True).stdout == "tmpfs\n"


@unittest.skipUnless(shutil.which("gpg") and RAM.is_dir() and in_memory(RAM), "needs gpg and a tmpfs at /dev/shm")
class SigningKey(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = pathlib.Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.work)
        cls.home = cls.work / "maker"
        cls.home.mkdir(mode=0o700)
        cls.addClassCleanup(cls.stop_agent, cls.home)
        cls.gpg("--passphrase", "", "--quick-gen-key", "signing-key test <test@invalid>", "rsa3072", "sign", "never")
        colons = cls.gpg("--list-keys", "--with-colons").stdout.decode().splitlines()
        fingerprint = next(line.split(":")[9] for line in colons if line.startswith("fpr:"))
        cls.gpg("--passphrase", "", "--quick-add-key", fingerprint, "ed25519", "sign", "never")  # a subkey signs, too
        cls.armoured = cls.gpg("--armor", "--export-secret-keys").stdout.decode()
        secret, public = cls.gpg("--export-secret-keys").stdout, cls.gpg("--export").stdout
        windows = [secret[i:i + 24] for i in range(len(secret) - 24)]
        cls.windows = [w for w in windows if w not in public]
        assert len(cls.windows) > 500
        cls.public = cls.work / "public.gpg"
        cls.public.write_bytes(public)

    @classmethod
    def gpg(cls, *arguments, home=None):
        return subprocess.run(["gpg", "--batch", *arguments], check=True, capture_output=True,
                              env={**os.environ, "GNUPGHOME": str(home or cls.home)})

    @staticmethod
    def stop_agent(home):
        subprocess.run(["gpgconf", "--kill", "gpg-agent"], check=True, env={**os.environ, "GNUPGHOME": str(home)})

    def readable(self, home):
        """The files under home that hold a piece of the secret part."""
        found = []
        for path in (p for p in pathlib.Path(home).rglob("*") if p.is_file()):
            # hex in either case, base64 at each of its three alignments, both also across line breaks
            data = path.read_bytes()
            flat = b"".join(data.split())
            lower = flat.lower()
            for w in self.windows:
                forms = [base64.b64encode(w[i:i + 21]) for i in range(3)]
                if w in data or w.hex().encode() in lower or any(f in flat for f in forms):
                    found.append(path.name)
                    break
        return found

    def shell(self, commands, **environment):
        """bash with the functions and the key, running the caller's commands once the key is open."""
        return subprocess.Popen(
            ["bash", "-c", f'set -eu; . "{SCRIPT}"; signing_key_open; {commands}'], cwd=self.work, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env={**os.environ, "GPG_PRIVATE_KEY": self.armoured, **environment})

    def test_the_search_finds_a_key_that_is_imported_as_it_comes(self):
        home = self.work / "plain"
        home.mkdir(mode=0o700)
        key = self.work / "key.asc"
        key.write_text(self.armoured)
        self.addCleanup(self.stop_agent, home)
        self.gpg("--import", str(key), home=home)
        self.assertEqual(len([name for name in self.readable(home) if name.endswith(".key")]), 2)

    def test_it_signs_and_leaves_nothing(self):
        (self.work / "Release").write_text("Origin: test\n")
        p = self.shell("signing_gpg --output Release.gpg --detach-sign Release; "
                       "signing_gpg --output InRelease --clearsign Release; "
                       'echo "home=$GNUPGHOME"; echo "key=${GPG_PRIVATE_KEY-gone}"')
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        for files in (["Release.gpg", "Release"], ["InRelease"]):
            subprocess.run(["gpgv", "--keyring", self.public, *files], cwd=self.work, check=True, capture_output=True)
        home = pathlib.Path(out.split("home=")[1].split("\n")[0])
        self.assertEqual(home.parent, RAM)
        self.assertFalse(home.exists())
        self.assertIn("key=gone", out)

    def test_a_killed_step_leaves_the_key_encrypted(self):
        p = self.shell('echo "home=$GNUPGHOME"; read -r _')
        home = next((pathlib.Path(line[5:].strip()) for line in p.stdout if line.startswith("home=")), None)
        self.assertIsNotNone(home, "the key was not opened")
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(self.stop_agent, home)
        p.send_signal(signal.SIGKILL)
        p.wait(timeout=30)
        p.stdin.close()
        p.stdout.close()
        self.assertEqual(len(list(home.glob("private-keys-v1.d/*.key"))), 2)
        self.assertEqual(self.readable(home), [])

    def test_the_passphrase_is_masked_and_on_no_command_line(self):
        spy = self.work / "spy"
        spy.mkdir()
        (spy / "gpg").write_text('#!/bin/sh\necho "arguments=$*"\nenv\n')
        (spy / "gpg").chmod(0o755)
        p = self.shell('echo "now=$signing_passphrase"; PATH="$PWD/spy:$PATH"; signing_gpg --version')
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        passphrase = out.split("now=")[1].split("\n")[0]
        self.assertRegex(passphrase, "^[0-9a-f]{64}$")
        self.assertLess(out.index(f"::add-mask::{passphrase}"), out.index("now="))
        seen_by_gpg = out.split("arguments=")[1]
        self.assertIn("--passphrase-fd 0", seen_by_gpg)
        self.assertNotIn(passphrase, seen_by_gpg)

    def test_a_disk_is_refused(self):
        if in_memory(self.work):
            self.skipTest("the temporary directory is in memory here")
        p = self.shell("echo opened", SIGNING_KEY_RAM=str(self.work))
        out, _ = p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("refusing to write the signing key to a disk", out)
        self.assertNotIn("opened", out)
        self.assertEqual(list(self.work.glob("signing-key.*")), [])

    def test_a_key_that_stays_unprotected_is_refused(self):
        """signing_gpg is replaced by one that changes nothing."""
        p = subprocess.run(
            ["bash", "-c", f'set -eu; . "{SCRIPT}"; signing_gpg() {{ :; }}; signing_key_open; echo opened'],
            capture_output=True, text=True, timeout=60, env={**os.environ, "GPG_PRIVATE_KEY": self.armoured})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("stored without a passphrase", p.stdout)
        self.assertNotIn("opened", p.stdout)


if __name__ == "__main__":
    unittest.main()
