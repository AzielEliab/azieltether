#!/usr/bin/env bash
# AzielTether one-click install. Counted download via this project's Worker.
# The release tarball is checked against its pinned SHA-256 before unpack.
# Usage: curl -fsSL https://azieltether-download-tracker.vibelock.workers.dev/install.sh | bash
set -euo pipefail

HOST="${AZIELTETHER_HOME_HOST:-https://azieltether-download-tracker.vibelock.workers.dev}"
ASSET="${AZIELTETHER_HOME_ASSET:-azieltether-0.1.0.tar.gz}"
DEFAULT_ASSET="azieltether-0.1.0.tar.gz"
# Digest of workers/download-tracker/public/azieltether-0.1.0.tar.gz
PINNED_SHA256="500182fac4ac477042a088dab9088aa45bce2ebe8361e833b86a65463ad0ecd1"
WORKDIR="${AZIELTETHER_HOME:-$HOME/azieltether}"

if [ "${ASSET}" = "${DEFAULT_ASSET}" ]; then
  if [ -n "${AZIELTETHER_SHA256:-}" ]; then
    supplied="$(printf '%s' "${AZIELTETHER_SHA256}" | tr '[:upper:]' '[:lower:]')"
    if [ "${supplied}" != "${PINNED_SHA256}" ]; then
      echo "Refusing to install: supplied checksum does not match the pinned release." >&2
      exit 1
    fi
  fi
  EXPECTED="${PINNED_SHA256}"
else
  EXPECTED="$(printf '%s' "${AZIELTETHER_SHA256:-}" | tr '[:upper:]' '[:lower:]')"
  if [ -z "${EXPECTED}" ]; then
    echo "Refusing to install: checksum required before execution." >&2
    exit 1
  fi
fi

verify_sha256() {
  local file="$1"
  local expected="$2"
  local actual
  if [ ! -f "${file}" ]; then
    echo "Refusing to install: artifact missing." >&2
    return 1
  fi
  expected="$(printf '%s' "${expected}" | tr '[:upper:]' '[:lower:]')"
  if [ "${#expected}" -ne 64 ]; then
    echo "Refusing to install: checksum required before execution." >&2
    return 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "${file}" | awk '{print $1}')"
  else
    actual="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "${file}")"
  fi
  actual="$(printf '%s' "${actual}" | tr '[:upper:]' '[:lower:]')"
  if [ "${actual}" != "${expected}" ]; then
    echo "Refusing to install: checksum mismatch." >&2
    echo "expected ${expected}" >&2
    echo "actual   ${actual}" >&2
    return 1
  fi
  echo "Verified ${file} sha256 ${actual}"
}

if [ "${AZIELTETHER_VERIFY_ONLY:-}" = "1" ]; then
  verify_sha256 "${AZIELTETHER_VERIFY_FILE:?}" "${EXPECTED}"
  exit 0
fi

mkdir -p "$WORKDIR"
cd "$WORKDIR"

echo "Downloading counted tarball from ${HOST}/download (User-Agent Mozilla/5.0)…"
curl -fsSL -A 'Mozilla/5.0' "${HOST}/download?asset=${ASSET}" -o "${ASSET}"
if ! verify_sha256 "${ASSET}" "${EXPECTED}"; then
  rm -f "${ASSET}"
  exit 1
fi

tar -xzf "${ASSET}"
DIR="$(find . -maxdepth 1 -type d -name 'azieltether-*' | head -n 1)"
if [ -n "${DIR}" ]; then
  cd "${DIR}"
fi

python3 -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e .

echo
echo "Installed."
echo "Next: azieltether ui"
echo "Then open http://127.0.0.1:8874 and press Start chain."
echo "Author: Aziel Eliab."
