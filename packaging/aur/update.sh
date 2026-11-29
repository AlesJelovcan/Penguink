#!/usr/bin/env bash
# After a release is tagged on GitHub: set the PKGBUILD to that version with the tarball's
# checksum and regenerate .SRCINFO (no Arch system needed). Then push both to the AUR repo.
#   packaging/aur/update.sh            version from server.py
#   packaging/aur/update.sh 0.3.1
set -euo pipefail
cd "$(dirname "$0")"
V="${1:-$(sed -n 's/^__version__ = "\(.*\)"/\1/p' ../../server.py)}"
URL="https://github.com/AlesJelovcan/Penguink/archive/refs/tags/v$V.tar.gz"
SUM="$(curl -fsSL "$URL" | sha256sum | cut -d' ' -f1)" || { echo "no release v$V on GitHub yet"; exit 1; }
OLD="$(sed -n 's/^pkgver=//p' PKGBUILD)"
sed -i "s/^pkgver=.*/pkgver=$V/" PKGBUILD
[ "$OLD" = "$V" ] || sed -i "s/^pkgrel=.*/pkgrel=1/" PKGBUILD
# first checksum = the source tarball
awk -v s="$SUM" '/^sha256sums=\(/ && !d {sub(/\(.[^ ]*/, "(\x27" s "\x27"); d=1} {print}' PKGBUILD > PKGBUILD.new && mv PKGBUILD.new PKGBUILD

# .SRCINFO, from the PKGBUILD's own variables
(
  source ./PKGBUILD
  {
    echo "pkgbase = $pkgname"
    echo "	pkgdesc = $pkgdesc"
    echo "	pkgver = $pkgver"
    echo "	pkgrel = $pkgrel"
    echo "	url = $url"
    echo "	install = $install"
    for p in "${provides[@]}"; do echo "	provides = $p"; done
    for p in "${conflicts[@]}"; do echo "	conflicts = $p"; done
    for p in "${replaces[@]}"; do echo "	replaces = $p"; done
    for a in "${arch[@]}"; do echo "	arch = $a"; done
    for l in "${license[@]}"; do echo "	license = $l"; done
    for d in "${depends[@]}"; do echo "	depends = $d"; done
    for d in "${optdepends[@]}"; do echo "	optdepends = $d"; done
    for n in "${noextract[@]}"; do echo "	noextract = $n"; done
    for s in "${source[@]}"; do echo "	source = $s"; done
    for s in "${sha256sums[@]}"; do echo "	sha256sums = $s"; done
    echo
    echo "pkgname = $pkgname"
  } > .SRCINFO
)
echo "PKGBUILD and .SRCINFO set to $V ($SUM)"
