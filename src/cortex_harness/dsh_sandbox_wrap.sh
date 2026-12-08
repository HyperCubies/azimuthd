#!/bin/bash -p
# DSH passes its generic profile before "--". Its host-root bind must never
# participate in a public projection. Only the host-generated argv is accepted.
set -eu
here=${BASH_SOURCE[0]%/*}
mounts=()
argv_file=bwrap-layout.argv
if [[ "${1:-}" == --fs-worker ]]; then
  argv_file=bwrap-fs-layout.argv
  shift
fi
while IFS= read -r -d '' arg; do
  mounts+=("$arg")
done < "$here/$argv_file"
while [ "$#" -gt 0 ] && [ "$1" != -- ]; do shift; done
[ "$#" -gt 1 ] && [ "${#mounts[@]}" -gt 0 ] || { echo 'bwrap: missing compiled layout or command' >&2; exit 125; }
shift
if [[ "$argv_file" == bwrap-layout.argv && -n "${CORTEX_PUBLIC_WORKDIR:-}" ]]; then
  mounts+=(--chdir "$CORTEX_PUBLIC_WORKDIR")
fi
exec "${mounts[@]}" -- "$@"
