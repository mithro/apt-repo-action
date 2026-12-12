"""scripts/signing-key.sh: the signing key is never stored readable (#3).

The secret part of the key is looked for in every file of gpg's home, in each
form gpg might write it. The first test does the same after a plain import,
which is what action.yml did, and must find it: else the search proves nothing.
"""

import ast
import base64
import os
import pathlib
import shutil
import signal
import subprocess
import tempfile
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts/signing-key.sh"
RAM = pathlib.Path("/dev/shm")
# Not the caller's environment: it can hold secrets, and a failing test prints.
ENV = {"PATH": os.environ["PATH"], "HOME": "/nonexistent", "LC_ALL": "C.UTF-8"}


def in_memory(path):
    return subprocess.run(["stat", "--file-system", "--format=%T", path], capture_output=True, text=True,
                          env=ENV).stdout == "tmpfs\n"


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
        cls.fingerprint = fingerprint = next(line.split(":")[9] for line in colons if line.startswith("fpr:"))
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
                              env={**ENV, "GNUPGHOME": str(home or cls.home)})

    @staticmethod
    def stop_agent(home):
        subprocess.run(["gpgconf", "--kill", "gpg-agent"], check=True, env={**ENV, "GNUPGHOME": str(home)})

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

    def key_home(self, name, *arguments):
        """A new gpg home with whatever keys the arguments make or import."""
        home = self.work / name
        home.mkdir(mode=0o700)
        self.addCleanup(self.stop_agent, home)
        for a in arguments:
            self.gpg(*a, home=home)
        return home

    def shell(self, commands, **environment):
        """bash with the functions and the key, running the caller's commands once the key is open."""
        return subprocess.Popen(
            ["bash", "-eo", "pipefail", "-c", f'set -u; . "{SCRIPT}"; signing_key_open; {commands}'],
            cwd=self.work, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env={**ENV, "GPG_PRIVATE_KEY": self.armoured, **environment})

    def test_the_search_finds_a_key_that_is_imported_as_it_comes(self):
        key = self.work / "key.asc"
        key.write_text(self.armoured)
        home = self.key_home("plain", ["--import", str(key)])
        self.assertEqual(len([name for name in self.readable(home) if name.endswith(".key")]), 2)

    def test_it_signs_and_leaves_nothing(self):
        (self.work / "Release").write_text("Origin: test\n")
        p = self.shell("signing_gpg --output Release.gpg --detach-sign Release; "
                       "signing_gpg --output InRelease --clearsign Release; "
                       'echo "home=$GNUPGHOME"; echo "key=${GPG_PRIVATE_KEY-gone}"')
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        for files in (["Release.gpg", "Release"], ["InRelease"]):
            subprocess.run(["gpgv", "--keyring", self.public, *files], cwd=self.work, check=True, capture_output=True,
                           env=ENV)
        home = pathlib.Path(out.split("home=")[1].split("\n")[0])
        self.assertEqual(home.parent, RAM)
        self.assertFalse(home.exists())
        self.assertIn("key=gone", out)

    def test_a_killed_step_leaves_a_key_that_nobody_can_use(self):
        (self.work / "Killed").write_text("Origin: test\n")
        p = self.shell('signing_gpg --output Killed.gpg --detach-sign Killed; echo "home=$GNUPGHOME"; read -r _')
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
        # The agent still runs, and has just signed. It must not sign again.
        left = subprocess.run(["gpg", "--batch", "--pinentry-mode", "error", "--output", home / "again", "--detach-sign",
                               self.work / "Killed"], capture_output=True, text=True, env={**ENV, "GNUPGHOME": str(home)})
        self.assertNotEqual(left.returncode, 0)
        self.assertIn("signing failed", left.stderr)

    def test_every_key_of_the_secret_is_protected(self):
        home = self.key_home("two", *(["--passphrase", "", "--quick-gen-key", f"{n} <{n}@invalid>", "ed25519", "sign", "never"]
                                      for n in ("first", "second")))
        both = self.gpg("--armor", "--export-secret-keys", home=home).stdout.decode()
        p = self.shell('gpg-connect-agent "keyinfo --list" /bye; echo opened', GPG_PRIVATE_KEY=both)
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        self.assertEqual([line.split()[7] for line in out.splitlines() if line.startswith("S KEYINFO")], ["P", "P"])

    def test_no_answer_about_the_protection_is_refused(self):
        mute = self.work / "mute"
        mute.mkdir()
        (mute / "gpg-connect-agent").write_text("#!/bin/sh\n")
        (mute / "gpg-connect-agent").chmod(0o755)
        p = self.shell("echo opened", PATH=f"{mute}:{ENV['PATH']}")
        out, _ = p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("opened", out)
        self.assertIn("::error::the signing key is stored without a passphrase", out)

    def test_a_secret_without_its_primary_key(self):
        """GnuPG 2.2 can protect such a key and 2.4 can't. Either it signs, or the step stops."""
        (self.work / "Sub").write_text("Origin: test\n")
        subkeys = self.gpg("--armor", "--export-secret-subkeys").stdout.decode()
        p = self.shell("echo opened; signing_gpg --output Sub.gpg --detach-sign Sub", GPG_PRIVATE_KEY=subkeys)
        out, _ = p.communicate(timeout=60)
        if p.returncode == 0:
            subprocess.run(["gpgv", "--keyring", self.public, "Sub.gpg", "Sub"], cwd=self.work, check=True,
                           capture_output=True, env=ENV)
        else:
            self.assertNotIn("opened", out)
            self.assertIn("::error::could not give", out)

    def test_no_program_gets_the_callers_environment(self):
        """It can hold real secrets, and a failing test prints what the programs printed."""
        text = pathlib.Path(__file__).read_text()
        self.assertEqual(text.count("os." + "environ"), 2, "only ENV's PATH and this test may read it")
        starts = [node for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Call)
                  and ast.unparse(node.func).startswith("subprocess.")]
        self.assertGreater(len(starts), 5)
        for node in starts:
            given = [ast.unparse(k.value) for k in node.keywords if k.arg == "env"]
            self.assertTrue(given and given[0].startswith(("ENV", "{**ENV")), f"line {node.lineno}: no env=ENV")
        with mock.patch.dict(os.environ, {"SIGNING_KEY_CANARY": "do-not-pass-on"}):
            out, _ = self.shell("env").communicate(timeout=60)
        self.assertIn("GNUPGHOME=", out)
        self.assertNotIn("SIGNING_KEY_CANARY", out)

    def test_the_passphrase_is_masked_and_on_no_command_line(self):
        spy = self.work / "spy"
        spy.mkdir()
        (spy / "gpg").write_text('#!/bin/sh\nread -r given\necho "arguments=$*"\n'
                                 'case "$*" in *"$given"*) echo "seen in the arguments" ;; esac\n'
                                 'if env | grep -v ^given= | grep -q "$given"; then echo "seen in the environment"; fi\n')
        (spy / "gpg").chmod(0o755)
        p = self.shell('echo "now=$signing_passphrase"; PATH="$PWD/spy:$PATH"; signing_gpg --version || true')
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        passphrase = out.split("now=")[1].split("\n")[0]
        self.assertRegex(passphrase, "^[0-9a-f]{64}$")
        self.assertLess(out.index(f"::add-mask::{passphrase}"), out.index("now="))
        self.assertIn("--passphrase-fd 0", out.split("arguments=")[1])
        self.assertNotIn("seen in", out)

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
            ["bash", "-eo", "pipefail", "-c", f'. "{SCRIPT}"; signing_gpg() {{ :; }}; signing_key_open; echo opened'],
            capture_output=True, text=True, timeout=60, env={**ENV, "GPG_PRIVATE_KEY": self.armoured})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("stored without a passphrase (gpg-agent says 'CC')", p.stdout)
        self.assertNotIn("opened", p.stdout)


if __name__ == "__main__":
    unittest.main()
