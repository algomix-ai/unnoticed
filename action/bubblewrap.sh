#!/bin/bash
set -euo pipefail

if [[ ! -x /usr/bin/bwrap ]]; then
  sudo -n apt-get update
  sudo -n apt-get install -y bubblewrap
fi

probe() {
  /usr/bin/bwrap --unshare-user --unshare-all --disable-userns --cap-drop ALL \
    --ro-bind / / -- /bin/true
}

if ! probe; then
  # Ubuntu 24.04 may require an explicit userns grant. Load a profile
  # only for the packaged executable, without changing the host sysctl.
  sudo -n /usr/sbin/apparmor_parser -r <<'PROFILE'
abi <abi/4.0>,
profile unnoticed-bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
}
PROFILE
  probe
fi
