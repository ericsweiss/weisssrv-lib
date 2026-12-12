#!/usr/bin/env bash
# Returns OpenSSH to the distribution packages saved before a backport install,
# from files on this host with the archive sources off, and verifies the result.
# Modes, steps, output and exit codes: the base role README.
set -Eeuo pipefail
PATH="${PATH:+$PATH:}/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export LC_ALL=C DEBIAN_FRONTEND=noninteractive

root="${OPENSSH_ROLLBACK_ROOT:-}"
debs="$root/var/lib/weisssrv/openssh-debs"
target_file="$debs/rollback-target"
started_file="$debs/rollback-started"
lock_file="$root/run/lock/weisssrv-openssh-rollback"
standalone="$root/var/lib/weisssrv/ssh-listener-standalone"
pqsig="$root/etc/ssh/sshd_config.d/20-weisssrv-pqsig.conf"
prefs="$root/etc/apt/preferences.d/weisssrv-openssh"
source_file="$root/etc/apt/sources.list.d/weisssrv-openssh-backports.sources"
privsep="$root/run/sshd"
dpkg_updates="$root/var/lib/dpkg/updates"
held_pattern='^openssh-(client|server|sftp-server|common)(:[a-z0-9]+)?$'
tag=weisssrv-openssh-rollback
empty=""

say() {
  echo "$tag: $*"
  # Under systemd stdout already reaches the journal.
  [ -n "${INVOCATION_ID:-}" ] || logger -t "$tag" -- "$*" 2>/dev/null || true
}
refuse() { say "REFUSED: $*"; exit 3; }
fail() { say "FAILED: $*"; exit 1; }
cleanup() { [ -z "$empty" ] || rm -rf "$empty"; }
on_error() { say "FAILED: line $2 exited $1"; exit 1; }
trap cleanup EXIT
trap 'on_error "$?" "$LINENO"' ERR

usage() { echo >&2 "usage: $tag [--packages-only | --record]"; exit 2; }
mode=full
[ "$#" -le 1 ] || usage
case "${1:-}" in
  "") ;;
  --packages-only) mode=packages ;;
  --record) mode=record ;;
  *) usage ;;
esac

set_dir_for() { printf '%s/%s' "$debs" "$(printf '%s' "$1" | tr ':~' '_-')"; }

ssh_port() {
  local port
  port="$(sshd -T 2>/dev/null | awk '$1 == "port" { print $2; exit }' || true)"
  printf '%s' "${port:-22}"
}

# The first line the listener on 127.0.0.1 sends, without its CR; empty when
# nothing answers.
read_banner() {
  local line
  line="$(timeout 5 bash -c 'exec 3<>"/dev/tcp/127.0.0.1/$1" && IFS= read -r l <&3 && printf "%s" "$l"' \
    _ "$(ssh_port)" 2>/dev/null || true)"
  printf '%s' "${line%$'\r'}"
}

wait_banner() {
  local answer=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    answer="$(read_banner)"
    [ -z "$answer" ] || break
    sleep 1
  done
  printf '%s' "$answer"
}

socket_enabled() { [ "$(systemctl is-enabled ssh.socket 2>/dev/null || true)" = enabled ]; }

# The restart rule. The ssh.socket reset fails where that unit is not loaded,
# so its result is ignored. Never restart ssh.socket while ssh.service runs,
# and never name sshd.service: the socket layout has no such unit.
restart_listener() {
  systemctl reset-failed ssh.service
  systemctl reset-failed ssh.socket 2>/dev/null || true
  if ! socket_enabled || systemctl is-active --quiet ssh.socket || [ -e "$standalone" ]; then
    systemctl restart ssh.service
  else
    systemctl stop ssh.service
    systemctl start ssh.socket
    systemctl start ssh.service
  fi
}

record() {
  local installed set_dir answer tmp
  installed="$(dpkg-query -W -f='${Version}' openssh-server)"
  case "$installed" in
    *~bpo*) refuse "openssh-server $installed is a backport; the target must be a distribution version" ;;
  esac
  set_dir="$(set_dir_for "$installed")"
  compgen -G "$set_dir/openssh-server_*.deb" >/dev/null \
    || refuse "no saved openssh-server package in $set_dir"
  answer="$(read_banner)"
  [ -n "$answer" ] || refuse "no listener answers on 127.0.0.1:$(ssh_port)"
  install -d -m 0700 "$debs"
  rm -f "$started_file"
  tmp="$(mktemp "$debs/.rollback-target.XXXXXX")"
  printf 'version=%s\nbanner=%s\n' "$installed" "$answer" > "$tmp"
  chmod 0600 "$tmp"
  mv -f "$tmp" "$target_file"
  say "recorded rollback target $installed ($answer)"
}

[ "$(id -u)" = 0 ] || refuse "run as root"
# One run at a time: the timer, the package step and a hand run share this lock.
mkdir -p "${lock_file%/*}"
exec 9>"$lock_file"
flock -n 9 || refuse "another weisssrv-openssh-rollback run holds $lock_file"
if [ "$mode" = record ]; then
  record
  exit 0
fi

[ -f "$target_file" ] || refuse "no rollback target recorded in $target_file"
version="" banner=""
while IFS= read -r line; do
  case "$line" in
    version=*) version="${line#version=}" ;;
    banner=*) banner="${line#banner=}" ;;
  esac
done < "$target_file"
if [ -z "$version" ] || [ -z "$banner" ]; then
  refuse "$target_file names no version or no banner"
fi
set_dir="$(set_dir_for "$version")"
compgen -G "$set_dir/*.deb" >/dev/null || refuse "no saved packages in $set_dir"
# A revert that fired after the downgrade would restore 10.6-only files.
if [ "$(systemctl is-enabled weisssrv-ssh-revert.timer 2>/dev/null || true)" = enabled ]; then
  refuse "weisssrv-ssh-revert.timer is armed; let it fire or cancel it first"
fi
if [ "$mode" = packages ] && [ -e "$pqsig" ]; then
  refuse "$pqsig is present; remove it under the sshd revert first"
fi

say "rolling back to $version ($mode)"
# The package step refuses to pin a host once a rollback has started on it.
: > "$started_file"

if [ "$mode" = full ]; then
  say "step 1: remove the post-quantum drop-in, check and restart sshd"
  rm -f "$pqsig"
  install -d -m 0755 "$privsep"
  if sshd -t; then
    # A sshd that dies at start is what the downgrade below repairs.
    restart_listener || say "the restart failed; the downgrade follows"
  else
    # A backport binary that fails its own check while nothing listens is
    # what the downgrade repairs; a listener that is up is never touched.
    installed="$(dpkg-query -W -f='${Version}' openssh-server)"
    case "$installed" in
      *~bpo*) [ -z "$(read_banner)" ] \
        || fail "sshd -t rejects the configuration and a listener answers; nothing was downgraded" ;;
      *) fail "sshd -t rejects the configuration; nothing was downgraded" ;;
    esac
    say "sshd -t fails on the backport $installed and nothing answers; the downgrade follows without a restart"
  fi
fi

say "step 2: remove the apt preferences and the backports source"
rm -f "$prefs" "$source_file"

say "step 3: release the holds"
held="$(apt-mark showhold | grep -E "$held_pattern" || true)"
if [ -n "$held" ]; then
  # shellcheck disable=SC2086 # one package name per word
  apt-mark unhold $held
fi

# apt refuses every install after an interrupted dpkg run until it is configured.
if [ -n "$(dpkg --audit 2>&1 || true)" ] || compgen -G "$dpkg_updates/*" >/dev/null; then
  say "dpkg reports an interrupted run; configuring the unpacked packages first"
  dpkg --force-confdef --force-confold --configure -a || say "dpkg --configure -a failed; the install follows"
fi

# A newer distribution build (a security update after the rollback) is kept.
installed="$(dpkg-query -W -f='${Version}' openssh-server)"
expect="$version"
case "$installed" in
  *~bpo*) ;;
  *) if dpkg --compare-versions "$installed" gt "$version"; then expect="$installed"; fi ;;
esac
if [ "$expect" = "$version" ]; then
  say "step 4: install the saved $version packages with the archive sources off"
  empty="$(mktemp -d)"
  apt-get install -y --allow-downgrades -o DPkg::Lock::Timeout=120 \
    -o Dir::Etc::SourceList=/dev/null -o Dir::Etc::SourceParts="$empty" \
    -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
    "$set_dir"/*.deb
else
  say "step 4: openssh-server $installed is a distribution version above $version; nothing to install"
fi
# The package scripts leave ssh.socket inactive and ssh.service standalone.
if socket_enabled && ! systemctl is-active --quiet ssh.socket && [ ! -e "$standalone" ]; then
  say "ssh.socket is enabled and inactive; returning the listener to ssh.socket"
  restart_listener || say "the return to ssh.socket failed"
fi

say "step 5: verify"
now="$(dpkg-query -W -f='${Version}' openssh-server)"
[ "$now" = "$expect" ] || fail "openssh-server is $now, not $expect"
policy="$(apt-cache policy openssh-server)"
candidate="$(awk '$1 == "Candidate:" { print $2; exit }' <<<"$policy")"
case "$candidate" in
  "" | "(none)" | *~bpo*) fail "the openssh-server candidate is '$candidate'" ;;
esac
grep -q -- '-security' <<<"$policy" || fail "no security suite lists openssh-server"
held="$(apt-mark showhold | grep -E "$held_pattern" || true)"
[ -z "$held" ] || fail "still held: $held"
want="$banner"
# Debian's banner ends in the package revision, so a kept newer build has its own.
[ "$expect" = "$version" ] || want="${banner% Debian-*} Debian-${expect##*-}"
answer="$(wait_banner)"
if [ -z "$answer" ]; then
  # The package scripts restart the listener; a refused start is retried once.
  say "no listener answers after the install; restarting it once"
  restart_listener || true
  answer="$(wait_banner)"
fi
[ "$answer" = "$want" ] || fail "the listener answers '$answer', not '$want'"
# Only a verified rollback ends the timer: a run that was cut leaves it armed.
systemctl disable --now weisssrv-openssh-rollback.timer >/dev/null 2>&1 || true
say "rolled back to $expect; the listener answers $answer"
