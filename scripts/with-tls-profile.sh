#!/usr/bin/env bash
# Run one command with OPENSSL_CONF set to one TLS client profile, for that
# command only. Usage: with-tls-profile.sh <profile> <command> [args...]
# Contract and exit codes: docs/SCRIPTS.md.
set -euo pipefail

if [ "$#" -lt 2 ]; then
    echo "usage: $0 <profile> <command> [args...]" >&2
    exit 2
fi
profile=$1
shift

# A plain name only, so the profile cannot resolve outside its directory.
if ! [[ "$profile" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    echo "ERROR: profile name '$profile' is not a plain name ([A-Za-z0-9._-], no leading dot)" >&2
    exit 2
fi

dir=${WEISSSRV_TLS_PROFILE_DIR:-/etc/weisssrv/tls}
# Absolute, so a command that changes directory still reads the same file.
case $dir in
    /*) ;;
    *) dir=$PWD/$dir ;;
esac
file="$dir/$profile.cnf"
# OpenSSL reads a missing or empty file as no policy and keeps its defaults
# silently, so both stop the job here instead.
if [ ! -f "$file" ] || [ ! -r "$file" ]; then
    echo "ERROR: TLS client profile $file is missing or unreadable" >&2
    exit 2
fi
if [ ! -s "$file" ]; then
    echo "ERROR: TLS client profile $file is empty" >&2
    exit 2
fi

echo "with-tls-profile: $profile ($file)" >&2
OPENSSL_CONF=$file exec "$@"
