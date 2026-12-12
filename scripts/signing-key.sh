# shellcheck shell=bash
# The repository's signing key on the build machine. Sourced by action.yml's
# sign step, and by tests/test_signing_key.py.
#
# The secret holds the key without a passphrase, and gpg-agent stores a key as
# it came. So the key goes into memory only (tmpfs), and gets a passphrase
# there that exists in one shell variable: the agent is told not to keep it.
# What a step leaves behind that was killed after signing_key_open is in
# memory, encrypted, and nobody has its passphrase (#3).

signing_key_close() {
  unset signing_passphrase
  gpgconf --kill gpg-agent || true
  rm -rf "$GNUPGHOME"
}

# Import $GPG_PRIVATE_KEY into a new GNUPGHOME, removed when the shell exits.
signing_key_open() {
  local ram=${SIGNING_KEY_RAM:-/dev/shm} fingerprint protection
  if [ "$(stat --file-system --format=%T "$ram")" != tmpfs ]; then
    echo "::error::$ram is not in memory (tmpfs); refusing to write the signing key to a disk"
    return 1
  fi
  GNUPGHOME=$(mktemp -d "$ram/signing-key.XXXXXXXX") || return 1
  export GNUPGHOME
  trap signing_key_close EXIT
  # Else the agent, which outlives a killed step, signs for anybody.
  printf '%s\n' 'default-cache-ttl 0' 'max-cache-ttl 0' > "$GNUPGHOME/gpg-agent.conf"

  signing_passphrase=$(od -An -v -tx1 -N32 /dev/urandom | tr -d ' \n')
  if [ "${#signing_passphrase}" != 64 ]; then
    echo "::error::could not make a passphrase for the signing key"
    return 1
  fi
  echo "::add-mask::$signing_passphrase"

  printf '%s' "$GPG_PRIVATE_KEY" | gpg --batch --import || return 1
  unset GPG_PRIVATE_KEY
  # gpg asks for the old passphrase only where there is one.
  for fingerprint in $(gpg --batch --list-secret-keys --with-colons |
    awk -F: '$1 == "sec" { primary = 1 } $1 == "fpr" && primary { print $10; primary = 0 }'); do
    if ! signing_gpg --change-passphrase "$fingerprint"; then
      echo "::error::could not give the signing key $fingerprint a passphrase. GnuPG 2.4 can't for a key whose primary secret key is missing (docs/signing.md)"
      return 1
    fi
  done

  # How each key and subkey is stored: P with a passphrase, C without.
  protection=$(gpg-connect-agent 'keyinfo --list' /bye | awk '$2 == "KEYINFO" { printf "%s", $8 }')
  case "$protection" in
    ""|*[!P]*)
      echo "::error::the signing key is stored without a passphrase (gpg-agent says '$protection')"
      return 1 ;;
  esac
}

# gpg with the key's passphrase, which must not be on a command line: others
# can read those in /proc. So standard input is taken: name the file to sign.
signing_gpg() {
  printf '%s' "$signing_passphrase" | gpg --batch --yes --pinentry-mode loopback --passphrase-fd 0 "$@"
}
