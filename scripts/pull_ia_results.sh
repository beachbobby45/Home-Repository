#!/usr/bin/env bash
# Fast-forward the private ia-results clone (fills + account snapshots only).
# Clone with the Mac's existing git credentials. No new token is read or printed.
# If the repo is not there yet, log a warning and exit 0 so the worker keeps running.
set -u

DIR="${IA_RESULTS_DIR:-${HOME}/ia-results}"
SSH_URL="git@github.com:beachbobby45/ia-results.git"
HTTPS_URL="https://github.com/beachbobby45/ia-results.git"

warn() {
  echo "warning: $*" >&2
}

export GIT_TERMINAL_PROMPT=0
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new}"

if [[ -d "${DIR}/.git" ]]; then
  if git -C "${DIR}" pull --ff-only --quiet; then
    exit 0
  fi
  warn "git pull --ff-only failed in ${DIR}"
  exit 0
fi

if [[ -e "${DIR}" ]]; then
  warn "ia-results path exists but is not a git clone: ${DIR}"
  exit 0
fi

parent="$(dirname "${DIR}")"
mkdir -p "${parent}" 2>/dev/null || {
  warn "could not create ${parent}"
  exit 0
}

if git clone --quiet "${SSH_URL}" "${DIR}"; then
  exit 0
fi
warn "ssh clone failed; trying https"
if git clone --quiet "${HTTPS_URL}" "${DIR}"; then
  exit 0
fi
warn "ia-results repo is absent or not readable yet (${DIR})"
exit 0
