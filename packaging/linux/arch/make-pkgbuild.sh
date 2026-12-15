#!/usr/bin/env bash
# =============================================================================
#  make-pkgbuild.sh - turn a Linux bundle into the source of the Arch package,
#  and derive the recipe that builds it, without keeping a second copy of the
#  recipe around.
#
#  WHAT IT DOES
#    1. Packs the bundle (the dist/SpendifAi directory, or the linux-bundle
#       artifact of the CI) together with launch.sh, the icon and the licence
#       into spendifai-<version>-linux-x86_64.tar.gz, unpacking into
#       spendifai-<version>/, which is what package() in the PKGBUILD enters.
#    2. Writes a copy of the committed PKGBUILD with that version and that
#       tarball's sha256. makepkg then never touches the network.
#
#  WHY DERIVE INSTEAD OF COMMITTING VARIANTS
#    A copy goes stale the first time the real recipe changes, silently,
#    because nothing compares the two. This reads the real recipe every run.
#
#  WHAT CHANGED ON 2026-12-15
#    The recipe used to package the source tree, and this script could also
#    point it at a branch archive for a test build. A branch archive is source,
#    and the package now carries a bundle, so that mode is gone: a test build
#    starts from a bundle like a release does.
#
#  USAGE
#    bash make-pkgbuild.sh --release 2026.12.2 --bundle-dir /path/SpendifAi [--out DIR]
#    (writes into ./build next to this script unless --out says otherwise)
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
SRC_PKGBUILD="${SCRIPT_DIR}/PKGBUILD"
OUT_DIR="${SCRIPT_DIR}/build"
VERSION=""
BUNDLE_DIR=""

usage() {
  sed -n '2,28p' "$0" >&2
  exit 2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --release)    VERSION="${2:-}"; shift 2 ;;
    --bundle-dir) BUNDLE_DIR="${2:-}"; shift 2 ;;
    --out)        OUT_DIR="${2:-}"; shift 2 ;;
    -h|--help)    usage ;;
    *) echo "Unknown argument: $1" >&2; usage ;;
  esac
done

[ -n "$VERSION" ] || { echo "--release needs a version" >&2; usage; }
[ -x "${BUNDLE_DIR}/SpendifAi" ] || { echo "--bundle-dir must point at a bundle (no executable SpendifAi in '${BUNDLE_DIR}')" >&2; exit 2; }
[ -r "$SRC_PKGBUILD" ] || { echo "No PKGBUILD next to this script: $SRC_PKGBUILD" >&2; exit 1; }

mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
cp -f "${SCRIPT_DIR}/spendifai.install" "$OUT_DIR/"

# ── The source tarball ──────────────────────────────────────────────────────
TOP="spendifai-${VERSION}"
TARBALL="${OUT_DIR}/spendifai-${VERSION}-linux-x86_64.tar.gz"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "${STAGE}/${TOP}/bundle"
cp -a "${BUNDLE_DIR}/." "${STAGE}/${TOP}/bundle/"
cp "${REPO_ROOT}/packaging/linux/launch.sh" "${STAGE}/${TOP}/launch.sh"
cp "${REPO_ROOT}/packaging/macos/spendifai_256.png" "${STAGE}/${TOP}/spendifai.png"
cp "${REPO_ROOT}/LICENSE" "${STAGE}/${TOP}/LICENSE"
tar -czf "$TARBALL" -C "$STAGE" "$TOP"
SUM="$(sha256sum "$TARBALL" | awk '{print $1}')"

# ── The derived recipe ──────────────────────────────────────────────────────
awk -v ver="$VERSION" -v sum="$SUM" '
  /^pkgver=/      { print "pkgver=" ver; next }
  /^sha256sums=\(/ { print "sha256sums=(\x27" sum "\x27)"; next }
  { print }
' "$SRC_PKGBUILD" > "${OUT_DIR}/PKGBUILD"

# A derived recipe that quietly kept the committed version or checksum would
# build the wrong thing and still pass, so the rewrite is verified.
for needle in "pkgver=${VERSION}" "${SUM}"; do
  grep -qF "$needle" "${OUT_DIR}/PKGBUILD" || {
    echo "Rewrite failed: '${needle}' is not in the generated PKGBUILD." >&2
    echo "The committed recipe has probably changed shape; fix this script." >&2
    exit 1
  }
done
bash -n "${OUT_DIR}/PKGBUILD"

echo "Recipe written to ${OUT_DIR}/PKGBUILD"
echo "  release ${VERSION}, source $(basename "$TARBALL") (sha256 ${SUM:0:12}...)"
echo
echo "Next:  cd ${OUT_DIR} && makepkg -f"
