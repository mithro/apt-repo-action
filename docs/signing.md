# Signing and keyrings

Details of how `action.yml` signs a repository and publishes its public key.
The README covers only what a caller needs to set up.

## The public key is published twice, and the extension matters

apt decides how to parse a keyring from its **file extension**, not from its
contents:

| file | format apt expects |
|---|---|
| `<stem>.gpg` | binary OpenPGP keyring |
| `<stem>.asc` | ASCII-armoured public key block |

Both are published at the repository root, derived from the stem of
`keyring-name`, so `signed-by=` can point at either, as long as the installed
path keeps the extension of the file downloaded. Pass
`keyring-name: my-project.gpg` and you get `my-project.gpg` (binary) and
`my-project.asc` (armoured). Any other extension is rejected before the
private key is imported.

Getting this wrong is not a warning, it is a broken repository. gpgv reads the
armour header as an OpenPGP packet, fails, and apt gives up:

```
W: The key(s) in the keyring /etc/apt/keyrings/my-project.gpg are ignored as
   the file has an unsupported filetype.
E: The repository 'https://... trixie ./ InRelease' is not signed.
```

It hides easily: apt prefers Sequoia's `sqv` when that is installed (Debian 13),
and `sqv` accepts either encoding. Everywhere `sqv` is absent (bookworm, Ubuntu
jammy/noble, any apt 2.x) apt falls back to `gpgv`, and the repository cannot
be used at all. So the publish runs `scripts/check-keyrings.py`, which fails the
build if either file's contents contradict its extension.

The generated landing page leads with the binary `.gpg` keyring and offers the
`.asc` alongside it.

## Hosts that installed the key before the fix

Until mithro/apt-repo-action#2, `<stem>.gpg` held armoured bytes. apt never
re-downloads a keyring, so a host that saved that file straight to a `.gpg`
path keeps the unreadable copy after the publisher is fixed. Hosts using `sqv`
do not notice; elsewhere, fetch it again:

```sh
curl -fsSL https://<owner>.github.io/<repo>/<stem>.gpg \
  | sudo tee /etc/apt/keyrings/<stem>.gpg > /dev/null
```

Hosts that piped the key through `gpg --dearmor` are fine either way:
`--dearmor` of binary input is a byte-for-byte no-op (checked on GnuPG 2.2.40
and 2.4.7).

## The private key on the runner

The key is never written to a disk. The sign step (`scripts/signing-key.sh`)
imports `APT_GPG_PRIVATE_KEY`, which has no passphrase, into a `GNUPGHOME` in
`/dev/shm`, and stops with an error if that is not in memory (tmpfs). It gives
the key a random passphrase there at once, and goes on only if gpg-agent says
that every key and subkey has one. An `EXIT` trap removes the directory and
stops its gpg-agent. The passphrase exists only in the step's shell: it is
masked in the log, reaches gpg through a pipe, never on a command line, and
gpg-agent is told not to keep it.

A step that is killed runs no trap and leaves `/dev/shm/signing-key.*` and a
gpg-agent behind. The key in there is encrypted and its passphrase is gone,
except if the step was killed in the second or so between the import and the
passphrase: then it is readable. So on a self-hosted runner, after a killed
publish, restart the machine, or stop that gpg-agent and then delete the
directory, in this order:

```console
$ GNUPGHOME=/dev/shm/signing-key.XXXXXXXX gpgconf --kill gpg-agent
$ rm -rf /dev/shm/signing-key.XXXXXXXX
```

Other limits on a self-hosted runner:

- A machine that is short of memory can move tmpfs to its swap space: use no
  swap, or encrypted swap.
- The secret is in the step's environment, as every secret passed to a step is.
  While the step runs, root and other processes of the same user can read it.

The secret must hold the primary secret key. GnuPG 2.4, which GitHub's runners
have, can't give a passphrase to a key exported with `--export-secret-subkeys`,
and the step then stops with an error that says so.

## Testing

`.github/workflows/selftest.yml` publishes a throwaway repository with this
checkout of the action, then `tests/apt-client-check.sh` installs from it in
`debian:bookworm`, `debian:trixie`, `ubuntu:jammy` and `ubuntu:noble`. That
covers both verifiers: `gpgv` on the first three and `sqv` on trixie. Each run
also installs the armoured bytes under the `.gpg` name and expects that to fail
under `gpgv`, so a green run shows the check can still see the original bug.
The self-test also fails if a published file contains private key material or
if an imported key is left on the runner.

Run one client locally, after building a repository into `apt-repo/`:

```sh
docker run --rm -v "$PWD/apt-repo:/repo:ro" -v "$PWD/tests:/tests:ro" \
  debian:bookworm bash /tests/apt-client-check.sh /repo bookworm <stem>
```
