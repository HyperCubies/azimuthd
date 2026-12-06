#!/bin/bash
# Cortex public-group shell wrapper for native DSH.
#
# DSH's own workspace-write profile only fences writes (`--ro-bind / /` plus a
# bind of the workspace). Public QQ groups additionally need the host paths that
# `cortex_qq.native_policy._public_filesystem_permissions` seals to be
# unreadable from shell children, and no route to host-internal ports. The
# masks are produced by that one policy and applied here, after the root
# read-only bind so the workspace bind that follows can reopen it.
set -u

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
masks=()
if [ -f "$here/bwrap-masks.txt" ]; then
  while IFS=$'\t' read -r kind path; do
    [ -n "${path:-}" ] || continue
    if [ "$kind" = "dir" ]; then
      masks+=(--tmpfs "$path")
    else
      masks+=(--ro-bind /dev/null "$path")
    fi
  done < "$here/bwrap-masks.txt"
fi

args=("$@")
sep=-1
for i in "${!args[@]}"; do
  if [ "${args[$i]}" = "--" ]; then
    sep=$i
    break
  fi
done
if [ "$sep" -lt 0 ]; then
  sep=${#args[@]}
fi
head=("${args[@]:0:$sep}")
tail=("${args[@]:$((sep + 1))}")

insert=0
if [ "${head[0]:-}" = "--ro-bind" ] && [ "${head[1]:-}" = "/" ] && [ "${head[2]:-}" = "/" ]; then
  insert=3
fi

exec bwrap --unshare-net \
  "${head[@]:0:$insert}" ${masks[@]+"${masks[@]}"} "${head[@]:$insert}" \
  -- "${tail[@]}"
