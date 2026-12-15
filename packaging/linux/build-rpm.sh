#!/usr/bin/env bash
# =============================================================================
#  Spendif.ai - .rpm package builder
#  https://github.com/spendifai/spendif-ai
#
#  Produces: build/spendifai-<version>-1.<arch>.rpm
#
#  DESIGN CHOICES:
#
#  * The same self-contained bundle as the .deb. Until 2026.12.1 this package
#    shipped the source tree and built a per-user environment at first launch
#    against the system Python, while launch.sh, shared with the .deb, had
#    already moved to executing the bundle binary on 2026-10-10. The package
#    installed and could not start. Now it carries the bundle built by the
#    linux-bundle job, like the .deb: its own Python, its own dependencies, its
#    own inference library with the Vulkan plugin beside it. Decision 7 in
#    documents/04_software_engineering/15_llm_runtime_packaging.md.
#
#  * One package per architecture (x86_64, aarch64), not noarch: the bundle is
#    machine code.
#
#  * rpm must be told to leave the bundle alone. By default rpmbuild scans
#    every shared object for dependencies (and would then require, from the
#    distribution, libraries the bundle already carries), strips binaries
#    (which breaks the manylinux libraries, the same reason strip is off in
#    desktop.spec on Linux) and extracts debug info. AutoReqProv, the empty
#    __os_install_post and the disabled debug package switch all three off.
#
#  * Only one weak dependency: the Vulkan loader. Without it the application
#    runs on the processor, slower and not broken.
#
#  USAGE:
#    cd sw_artifacts
#    bash packaging/linux/build-rpm.sh --bundle-dir dist/SpendifAi \
#         [--version X.Y.Z] [--arch x86_64|aarch64|amd64|arm64]
#
#  PREREQUISITES:
#    rpm-build (sudo dnf install rpm-build, or sudo apt install rpm)
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

VERSION=""
ARCH="x86_64"
RELEASE="1"
BUNDLE_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle-dir) BUNDLE_DIR="$2"; shift 2 ;;
    --version)    VERSION="$2";    shift 2 ;;
    --arch)       ARCH="$2";       shift 2 ;;
    *)            echo "Unknown arg: $1"; exit 1 ;;
  esac
done

# The workflow speaks Debian architecture names; rpm wants its own.
case "$ARCH" in
  amd64)  ARCH="x86_64" ;;
  arm64)  ARCH="aarch64" ;;
  x86_64|aarch64) ;;
  *) echo "Unsupported architecture: ${ARCH}"; exit 1 ;;
esac

if [[ -z "$VERSION" ]]; then
  if [[ -f "${REPO_ROOT}/VERSION" ]]; then
    VERSION="$(tr -d '[:space:]' < "${REPO_ROOT}/VERSION")"
  else
    VERSION="0.0.0"
  fi
fi

echo "> Building spendifai-${VERSION}-${RELEASE}.${ARCH}.rpm"

if ! command -v rpmbuild &>/dev/null; then
  echo "x rpmbuild not found. Install it:"
  echo "  Fedora/RHEL: sudo dnf install rpm-build"
  echo "  Ubuntu/Debian (cross-build): sudo apt install rpm"
  exit 1
fi

[[ -n "$BUNDLE_DIR" ]] || BUNDLE_DIR="${REPO_ROOT}/dist/SpendifAi"
if [[ ! -x "${BUNDLE_DIR}/SpendifAi" ]]; then
  echo "x No bundle at ${BUNDLE_DIR} (SpendifAi missing or not executable)."
  echo "  Build one with:"
  echo "    uv run --no-sync --extra desktop pyinstaller desktop.spec --noconfirm --clean"
  echo "  or point at one with:  --bundle-dir <path>"
  exit 1
fi

# ── Stage the payload exactly as it will be installed ───────────────────────
BUILD_DIR="${REPO_ROOT}/build/rpm"
STAGE="${BUILD_DIR}/stage"
RPM_TOPDIR="${BUILD_DIR}/rpmbuild"
rm -rf "${BUILD_DIR}"
mkdir -p "${STAGE}/opt/spendifai" "${STAGE}/usr/share/applications" \
         "${STAGE}/usr/share/icons/hicolor/256x256/apps" \
         "${RPM_TOPDIR}"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}

INSTALL_ROOT="${STAGE}/opt/spendifai"
cp -a "${BUNDLE_DIR}/." "${INSTALL_ROOT}/"

# The accelerators are plugins that nothing links to: any copy can drop them
# without an error, and this is one of those copies.
for lib in libggml-base.so libggml-cpu.so; do
  [[ -n "$(find "${INSTALL_ROOT}" -name "${lib}" -print -quit)" ]] || {
    echo "x ${lib} is not in the payload: the bundle is incomplete."
    exit 1
  }
done
if [[ -z "$(find "${INSTALL_ROOT}" -name "libggml-vulkan.so" -print -quit)" ]]; then
  echo "! No Vulkan backend in the payload: this package will run on the processor only."
fi

# The version the in-app update check compares against travels in the bundle.
STAMP=$(find "${INSTALL_ROOT}" -name "_build_info.py" -print -quit)
[[ -n "$STAMP" ]] || { echo "x No build stamp in the bundle: it cannot say which version it is."; exit 1; }
grep -q "BUILD_VERSION = \"${VERSION}\"" "${STAMP}" || \
  echo "! The bundle was stamped with another version: $(grep BUILD_VERSION "${STAMP}" | head -1)"

cp "${SCRIPT_DIR}/launch.sh" "${INSTALL_ROOT}/launch.sh"
# How this copy got here, read by services/update_service.py to print the
# right upgrade command. A packaged file, so rpm owns it and removes it.
echo "rpm" > "${INSTALL_ROOT}/.install_method"

ICON_SRC="${REPO_ROOT}/packaging/macos/spendifai_256.png"
cp "$ICON_SRC" "${INSTALL_ROOT}/spendifai.png"
cp "$ICON_SRC" "${STAGE}/usr/share/icons/hicolor/256x256/apps/spendifai.png"

cat > "${STAGE}/usr/share/applications/spendifai.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=Spendif.ai
Comment=Personal finance manager with local AI categorisation
Exec=/opt/spendifai/launch.sh
Icon=spendifai
Terminal=false
Categories=Office;Finance;
StartupNotify=true
StartupWMClass=spendifai
Keywords=finance;budget;bank;expense;
DESKTOP

find "${INSTALL_ROOT}" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
find "${INSTALL_ROOT}" -name "*.pyc" -delete 2>/dev/null || true

# Permissions: directories and programs 755, data and shared objects 644. A
# blanket 644 strips the executable bit from the launcher and the package then
# installs perfectly and cannot start.
find "${INSTALL_ROOT}" -type d -exec chmod 755 {} +
find "${INSTALL_ROOT}" -type f -perm -u+x ! -name "*.so" ! -name "*.so.*" -exec chmod 755 {} +
find "${INSTALL_ROOT}" -type f \( ! -perm -u+x -o -name "*.so" -o -name "*.so.*" \) -exec chmod 644 {} +
chmod 755 "${INSTALL_ROOT}/launch.sh" "${INSTALL_ROOT}/SpendifAi"

# ── Spec ────────────────────────────────────────────────────────────────────
cat > "${RPM_TOPDIR}/SPECS/spendifai.spec" <<SPEC
Name:           spendifai
Version:        ${VERSION}
Release:        ${RELEASE}
Summary:        Personal finance manager with local AI categorisation
License:        LicenseRef-PolyForm-Noncommercial-1.0.0
URL:            https://github.com/spendifai/spendif-ai
BuildArch:      ${ARCH}

# The bundle carries its own libraries: no automatic Requires/Provides, no
# strip, no debug package. See the header of build-rpm.sh.
AutoReqProv:    no
%global debug_package %{nil}
%global __os_install_post %{nil}
%global _build_id_links none

Recommends:     vulkan-loader

%description
Spendif.ai aggregates bank statements (CSV/XLSX) into a unified ledger with
automatic categorisation by a local language model (llama.cpp). It carries its
own Python and its own dependencies, and opens its interface in the default
browser. Runs fully offline.

%install
cp -a ${STAGE}/. %{buildroot}/

%post
gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
update-desktop-database /usr/share/applications 2>/dev/null || true

%postun
gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
update-desktop-database /usr/share/applications 2>/dev/null || true

%files
%defattr(-,root,root,-)
/opt/spendifai/
/usr/share/applications/spendifai.desktop
/usr/share/icons/hicolor/256x256/apps/spendifai.png

%changelog
* $(LC_ALL=C date '+%a %b %d %Y') Luigi Corsaro <lcorsaro69@gmail.com> - ${VERSION}-${RELEASE}
- Self-contained bundle, the same as the .deb; interface in the browser.
SPEC

# --target pins both the architecture and the OS: built on macOS through
# Homebrew's rpm the header would otherwise say darwin, and dnf refuses it.
echo "> Running rpmbuild..."
rpmbuild \
  --target "${ARCH}-linux" \
  --define "_topdir ${RPM_TOPDIR}" \
  --define "_target_os linux" \
  --define "_host_os linux" \
  -bb "${RPM_TOPDIR}/SPECS/spendifai.spec"

RPM_OUTPUT=$(find "${RPM_TOPDIR}/RPMS" -name "*.rpm" -type f | head -1)
[[ -n "$RPM_OUTPUT" ]] || { echo "x rpmbuild did not produce an RPM. Check the output above."; exit 1; }
FINAL_RPM="${REPO_ROOT}/build/$(basename "$RPM_OUTPUT")"
mv "$RPM_OUTPUT" "$FINAL_RPM"
echo "ok Package built: ${FINAL_RPM} ($(du -h "$FINAL_RPM" | cut -f1))"
echo "   Install:   sudo dnf install ${FINAL_RPM}"
echo "   Uninstall: sudo dnf remove spendifai"

rm -rf "${BUILD_DIR}"
