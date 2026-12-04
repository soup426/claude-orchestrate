#!/usr/bin/env bash
# Stands in for systemd-run inside the worker sandbox (sandbox_wrap.py binds it over the real one there). The whole
# sandbox already runs in the memory cap's scope, and it has no user bus to start another, so the typed cap prefix
# `systemd-run <options> -- <command>` runs <command> directly. Any other form is refused.
while [ $# -gt 0 ] && [ "$1" != -- ]; do shift; done
[ $# -gt 0 ] && shift
if [ $# -eq 0 ]; then   # no `--`, or nothing after it: refuse rather than pass a Check that ran nothing
  echo "systemd-run (worker sandbox): only 'systemd-run <options> -- <command>' works here; this sandbox already runs inside the memory cap" >&2
  exit 2
fi
exec "$@"
