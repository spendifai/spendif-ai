#!/usr/bin/env bash
# =============================================================================
#  smoke-launch.sh - install a Linux package in a clean container and start it
#  the way the desktop icon does, then ask the server whether it answers.
#
#  WHY IT EXISTS
#    From v0.3.2 to 2026.12.1 no Linux package started, and every check in CI
#    was green. They proved that the package installed, that its files were in
#    place and that the bundled interpreter could import the inference library.
#    None of them ran the launcher. This one does, and passes only when the
#    application's own server answers on its health endpoint.
#
#  HOW
#    1. The package is installed with the distribution's own tool, in a
#       container with network, and the result is committed as an image.
#    2. That image runs again with --network none, so the model download of the
#       first start fails at once instead of pulling gigabytes, while the
#       server on the loopback still answers.
#    3. A non-root user runs /opt/spendifai/launch.sh, the Exec= of the desktop
#       entry. No display is given: on Linux the launcher opens the browser and
#       never touches a window, and this proves it needs none.
#    4. The port is read from the launcher's log, and the health endpoint is
#       queried through bash's /dev/tcp, so the test adds no package to the
#       image it is testing.
#
#  USAGE
#    bash smoke-launch.sh --image debian:12 --package build/spendifai_X_amd64.deb
#    bash smoke-launch.sh --image fedora:41 --package build/spendifai-X.x86_64.rpm
#    bash smoke-launch.sh --image archlinux:base --package build/arch/spendifai-X-x86_64.pkg.tar.zst
#
#  The install command is chosen from the package extension. --platform is
#  passed to docker (e.g. linux/arm64) when the image cached on the machine is
#  of another architecture than the package; CI runners are native and omit it.
# =============================================================================
set -euo pipefail

IMAGE=""
PACKAGE=""
TIMEOUT_S=180
PLATFORM_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --image)   IMAGE="$2"; shift 2 ;;
    --package) PACKAGE="$2"; shift 2 ;;
    --timeout) TIMEOUT_S="$2"; shift 2 ;;
    --platform) PLATFORM_ARGS=(--platform "$2"); shift 2 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$IMAGE" && -n "$PACKAGE" ]] || { echo "usage: $0 --image <image> --package <file>" >&2; exit 2; }
[[ -r "$PACKAGE" ]] || { echo "No package at ${PACKAGE}" >&2; exit 2; }

PKG_DIR="$(cd "$(dirname "$PACKAGE")" && pwd)"
PKG_NAME="$(basename "$PACKAGE")"

case "$PKG_NAME" in
  *.deb)         INSTALL="apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq /pkg/${PKG_NAME}" ;;
  *.rpm)         INSTALL="dnf install -y -q /pkg/${PKG_NAME}" ;;
  *.pkg.tar.zst) INSTALL="pacman -Syu --noconfirm >/dev/null && pacman -U --noconfirm /pkg/${PKG_NAME}" ;;
  *) echo "Cannot tell how to install ${PKG_NAME}" >&2; exit 2 ;;
esac

INSTALLED_IMAGE="spendifai-smoke:$$"
INSTALL_CONTAINER="spendifai-smoke-install-$$"
trap 'docker rm -f "$INSTALL_CONTAINER" >/dev/null 2>&1 || true; docker rmi -f "$INSTALLED_IMAGE" >/dev/null 2>&1 || true' EXIT

echo "==> Installing ${PKG_NAME} on ${IMAGE}"
docker run "${PLATFORM_ARGS[@]}" --name "$INSTALL_CONTAINER" -v "${PKG_DIR}:/pkg:ro" "$IMAGE" bash -euo pipefail -c "
  ${INSTALL}
  test -x /opt/spendifai/launch.sh
  test -x /opt/spendifai/SpendifAi
  useradd -m tester
"
docker commit "$INSTALL_CONTAINER" "$INSTALLED_IMAGE" >/dev/null

echo "==> Starting it from the desktop entry, as a user, with no network and no display"
# The container itself runs as the user: su is not in every base image
# (fedora:41 has none), docker's --user is.
docker run "${PLATFORM_ARGS[@]}" --rm --network none --user tester -e HOME=/home/tester -w /home/tester \
  -e TIMEOUT_S="$TIMEOUT_S" "$INSTALLED_IMAGE" bash -uo pipefail -c '
  LOG=/home/tester/.spendifai/spendifai-launcher.log
  env -u DISPLAY /opt/spendifai/launch.sh >/tmp/launch.out 2>&1 &
  launcher_pid=$!

  port=""
  answered=""
  for ((i = 0; i < TIMEOUT_S; i++)); do
    sleep 1
    if [[ -z "$port" && -f "$LOG" ]]; then
      port=$(sed -n "s/^main(): free port = \([0-9][0-9]*\)$/\1/p" "$LOG" | tail -1)
    fi
    # A launcher that has already exited will never answer: stop waiting.
    if ! kill -0 "$launcher_pid" 2>/dev/null; then
      echo "the launcher exited after ${i} s"
      break
    fi
    if [[ -n "$port" ]] && exec 3<>"/dev/tcp/127.0.0.1/${port}" 2>/dev/null; then
      printf "GET /_stcore/health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n" >&3
      reply=$(timeout 5 cat <&3 || true)
      exec 3<&- 3>&-
      if grep -q "^ok" <<<"$(printf "%s" "$reply" | tr -d "\r" | tail -1)"; then
        answered="yes"
        break
      fi
    fi
  done

  echo "--- launcher log (tail) ---"
  tail -40 "$LOG" 2>/dev/null || cat /tmp/launch.out
  echo "---------------------------"

  if [[ -z "$answered" ]]; then
    echo "FAIL: the server did not answer (port: ${port:-never logged})"
    exit 1
  fi
  if ! grep -q "the interface opens in the browser" "$LOG"; then
    echo "FAIL: the server answered, but the launcher did not take the browser path"
    exit 1
  fi
  echo "OK: the application started and its server answered on port ${port}"
'
