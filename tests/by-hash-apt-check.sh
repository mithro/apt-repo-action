#!/bin/bash
# With a real apt: does a flat repository published with scripts/by-hash.py
# stay readable while a CDN serves a mix of old and new files after a deploy
# (fpgas-online/apt#29)? Run in a clean container of the release to check:
#
#   docker run --rm -v "$PWD:/src:ro" debian:trixie bash /src/tests/by-hash-apt-check.sh
#
# Builds generation 1 of a one-package flat repository, serves it, publishes
# generation 2 with `by-hash.py carry` against the served site and `make`, then
# serves what a stale edge would and runs `apt-get update` for each case:
#   1. generation 2's Release with generation 1's Packages.gz at the plain name;
#   2. generation 1's Release (a reader holding the previous one) on the new site;
#   3. control: case 1 without Acquire-By-Hash, which must fail as in #29.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
src=${1:-/src}
work=/work
mkdir -p "$work"
apt-get -qq update > "$work/setup.log" 2>&1
apt-get -qq install -y apt-utils dpkg-dev python3 >> "$work/setup.log" 2>&1
fail() { echo "FAIL: $*"; exit 1; }

# publish <dir> <version> <by-hash yes|no> [site]: a flat repository of one package at that version.
publish() {
  local dir=$1 version=$2 byhash=$3 site=${4:-}
  rm -rf "$dir" "$work/pkg"
  mkdir -p "$dir/bookworm" "$work/pkg/DEBIAN"
  printf 'Package: by-hash-probe\nVersion: %s\nArchitecture: all\nMaintainer: probe <probe@example.invalid>\nDescription: probe\n' \
    "$version" > "$work/pkg/DEBIAN/control"
  dpkg-deb --build --root-owner-group "$work/pkg" "$dir/bookworm/by-hash-probe_${version}_all.deb" > "$work/deb.log"
  (
    cd "$dir/bookworm"
    dpkg-scanpackages --multiversion . > Packages 2> "$work/scan.log"
    gzip -k -f -n Packages
    {
      echo "Origin: probe"; echo "Label: probe"; echo "Suite: stable"; echo "Codename: bookworm"
      echo "Architectures: all"
      if [ "$byhash" = yes ]; then echo "Acquire-By-Hash: yes"; fi
    } > Release
    apt-ftparchive release . >> Release
  )
  if [ "$byhash" = yes ]; then
    if [ -n "$site" ]; then
      python3 "$src/scripts/by-hash.py" carry --site "$site" --apt-root "$dir" --suites bookworm
    fi
    python3 "$src/scripts/by-hash.py" make --apt-root "$dir" --suites bookworm
  fi
}

serve() {  # serve <dir>: the site at http://127.0.0.1:8000/
  if [ -n "${server:-}" ]; then kill "$server"; wait "$server" || true; fi
  python3 -m http.server -d "$1" 8000 > "$work/http.log" 2>&1 &
  server=$!
  for _ in $(seq 50); do
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/bookworm/Release')" > "$work/probe.log" 2>&1; then
      return
    fi
    sleep 0.2
  done
  fail "the test server did not start"
}
trap 'if [ -n "${server:-}" ]; then kill "$server"; fi' EXIT

rm -f /etc/apt/sources.list /etc/apt/sources.list.d/*
echo "deb [trusted=yes] http://127.0.0.1:8000/bookworm ./" > /etc/apt/sources.list.d/probe.list
update() {  # update <case name> <want rc 0|nonzero>
  rm -rf /var/lib/apt/lists/*
  : > "$work/http.log.mark"
  set +e
  apt-get update > "$work/update.log" 2>&1
  local rc=$?
  set -e
  local asked
  asked=$(grep -o 'GET /bookworm/[^ ]*' "$work/http.log" | sed 's/GET //' | sort -u | tr '\n' ' ')
  echo "$1: apt-get update rc=$rc; asked: $asked"
  if [ "$2" = 0 ] && [ "$rc" != 0 ]; then cat "$work/update.log"; fail "$1"; fi
  if [ "$2" != 0 ] && [ "$rc" = 0 ]; then fail "$1: the control passed, so this test cannot see the fault"; fi
}

candidate() {  # candidate <version> <case>: apt sees exactly this version
  local policy
  policy=$(apt-cache policy by-hash-probe)
  if ! grep -q "Candidate: $1\$" <<< "$policy"; then echo "$policy"; fail "$2 did not see version $1"; fi
}

echo "apt $(dpkg-query -W -f '${Version}' apt) on $(. /etc/os-release; echo "$PRETTY_NAME")"

# Generation 1, served; generation 2 published against it (carry fetches from the live site).
publish "$work/gen1" 1.0 yes
serve "$work/gen1"
publish "$work/gen2" 2.0 yes http://127.0.0.1:8000
[ -n "$(ls "$work/gen2/bookworm/by-hash/SHA512")" ] || fail "no by-hash copies under SHA512"

# 1. The new Release, with the old Packages.gz still at the plain name.
mixed=$work/mixed-new-release
rm -rf "$mixed"; cp -a "$work/gen2" "$mixed"
cp "$work/gen1/bookworm/Packages.gz" "$work/gen1/bookworm/Packages" "$mixed/bookworm/"
serve "$mixed"
update "new Release, stale Packages.gz" 0
candidate 2.0 "case 1"

# 2. The old Release (a reader or cache holding the previous one) on the new site.
mixed=$work/mixed-old-release
rm -rf "$mixed"; cp -a "$work/gen2" "$mixed"
cp "$work/gen1/bookworm/Release" "$mixed/bookworm/Release"
cp "$work/gen2/bookworm/Packages.gz" "$work/gen2/bookworm/Packages" "$mixed/bookworm/"
serve "$mixed"
update "old Release, new site" 0
candidate 1.0 "case 2"

# 3. Control: case 1 without by-hash fails, as in fpgas-online/apt#29.
publish "$work/plain1" 1.0 no
publish "$work/plain2" 2.0 no
cp "$work/plain1/bookworm/Packages.gz" "$work/plain1/bookworm/Packages" "$work/plain2/bookworm/"
serve "$work/plain2"
update "control without by-hash" nonzero

echo "by-hash apt checks passed"
