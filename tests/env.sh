# Source this before running the HA-based tests (ha_smoke.py, dev_ha.py) on systems where Python
# wheels cannot find libstdc++ and zlib (NixOS): . tests/env.sh
# Set TEST_LIB_PATH to a colon-separated list of lib directories to choose them yourself; otherwise
# they are fetched with nix when it is available. On other systems this does nothing.
if [ -z "${TEST_LIB_PATH:-}" ] && command -v nix >/dev/null 2>&1; then
  TEST_LIB_PATH=$(nix build --no-link --print-out-paths 'nixpkgs#stdenv.cc.cc.lib' 'nixpkgs#zlib' 2>/dev/null \
    | sed 's|$|/lib|' | paste -sd: -)
fi
if [ -n "${TEST_LIB_PATH:-}" ]; then
  export LD_LIBRARY_PATH="$TEST_LIB_PATH${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
