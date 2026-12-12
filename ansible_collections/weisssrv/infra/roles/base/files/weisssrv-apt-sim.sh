#!/bin/bash
# Simulates installing one exact package version from an added apt source, and
# optionally downloads that set and the installed set, without writing anything
# apt or dpkg own on this host. Usage, output and exit codes: the base role README.
set -u
# The packages that move together. A name of PKGS without VERSION fails the plan when it is one of
# them or is installed here, since the install would mix versions; any other name is left out.
SET="openssh-client openssh-server openssh-sftp-server openssh-common"
VERSION=""; PKGS=$SET; DL=""; SRC=""; PREF=""; KEEP=0
while getopts "v:p:d:s:r:k" o; do case $o in v) VERSION=$OPTARG;; p) PKGS=$OPTARG;; d) DL=$OPTARG;; s) SRC=$OPTARG;;
  r) PREF=$OPTARG;; k) KEEP=1;; *) echo "usage: $0 -v VERSION [-p PKGS] [-d DIR] [-s SOURCES] [-r PREFS] [-k]" >&2; exit 3;; esac; done
[ -n "$VERSION" ] || { echo "usage: $0 -v VERSION [-p PKGS] [-d DIR] [-s SOURCES] [-r PREFS] [-k]" >&2; exit 3; }
export LC_ALL=C
WATCH="${APT_SIM_WATCH:-/etc/apt /var/lib/apt /var/cache/apt /var/log/apt /var/lib/dpkg}"
manifest() {  # path, type, mode, owner, size, mtime (ns) for every entry, then sha256 of every readable file
  # shellcheck disable=SC2086 # WATCH is a list of paths
  find $WATCH -xdev -printf '%p\t%y\t%m\t%U:%G\t%s\t%T@\n' 2>/dev/null | sort
  # shellcheck disable=SC2086
  find $WATCH -xdev -type f -readable -print0 2>/dev/null | sort -z | xargs -0 -r sha256sum 2>/dev/null
}
finish() {  # every run past the first manifest ends here, so the host's apt state is always compared
  manifest > "$T/manifest.after"
  echo; echo "# host apt state manifest after: $(wc -l < "$T/manifest.after") lines, sha256 $(sha256sum < "$T/manifest.after" | cut -c1-16)"
  if cmp -s "$T/manifest.before" "$T/manifest.after"; then echo "CHECK: $WATCH UNCHANGED (path, mode, owner, size, mtime, sha256)"
  else echo "HOST APT STATE CHANGED:"; diff "$T/manifest.before" "$T/manifest.after" | head -30; RC=1; fi
  echo "RESULT rc=$RC"
  exit "$RC"
}
listed() { case " $2 " in *" $1 "*) return 0;; esac; return 1; }
T=$(mktemp -d /tmp/apt-sim.XXXXXX) || exit 3
cleanup() { if [ $KEEP = 1 ]; then echo "kept $T"; else rm -rf "$T"; fi; }
trap cleanup EXIT
echo "# weisssrv-apt-sim $(date -u +%FT%TZ) host=$(hostname) user=$(id -un) uid=$(id -u) version=$VERSION"
echo "# $(cat /etc/debian_version 2>/dev/null) arch=$(dpkg --print-architecture) apt=$(dpkg-query -W -f='${Version}' apt)"
manifest > "$T/manifest.before"
echo "# host apt state manifest before: $(wc -l < "$T/manifest.before") lines, sha256 $(sha256sum < "$T/manifest.before" | cut -c1-16)"

mkdir -p "$T/etc/sources.list.d" "$T/etc/preferences.d" "$T/etc/apt.conf.d" "$T/lists/partial" \
         "$T/cache/archives/partial" "$T/log" "$T/dl"
cp -a /etc/apt/sources.list.d/. "$T/etc/sources.list.d/" 2>/dev/null
if [ -f /etc/apt/sources.list ]; then cp /etc/apt/sources.list "$T/etc/sources.list"; else : > "$T/etc/sources.list"; fi
cp -a /etc/apt/preferences.d/. "$T/etc/preferences.d/" 2>/dev/null
if [ -f /etc/apt/preferences ]; then cp /etc/apt/preferences "$T/etc/preferences"; else : > "$T/etc/preferences"; fi
cp -a /etc/apt/apt.conf.d/. "$T/etc/apt.conf.d/" 2>/dev/null
# The candidate source and preferences are added to the copies only.
if [ -n "$SRC" ]; then cp "$SRC" "$T/etc/sources.list.d/weisssrv-sim-backports.sources"; else
cat > "$T/etc/sources.list.d/weisssrv-sim-backports.sources" <<'EOF'
Types: deb
URIs: http://deb.debian.org/debian
Suites: trixie-backports
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
fi
if [ -n "$PREF" ]; then sed "s/@VERSION@/$VERSION/" "$PREF" > "$T/etc/preferences.d/weisssrv-openssh"; else
cat > "$T/etc/preferences.d/weisssrv-openssh" <<EOF
Package: openssh-client openssh-server openssh-sftp-server openssh-common
Pin: version $VERSION
Pin-Priority: 990

Package: openssh-client openssh-server openssh-sftp-server openssh-common openssh-client-gssapi openssh-server-gssapi
Pin: release n=trixie-backports
Pin-Priority: -1
EOF
fi
# Everything apt may write is redirected; hooks from the copied apt.conf.d are cleared (they would run on update).
CLEAR=""
for k in APT::Update::Pre-Invoke APT::Update::Post-Invoke APT::Update::Post-Invoke-Success APT::Update::Post-Invoke-Stats \
         DPkg::Pre-Invoke DPkg::Post-Invoke DPkg::Pre-Install-Pkgs APT::Periodic; do CLEAR="$CLEAR#clear $k;"$'\n'; done
OVR="$CLEAR"$(cat <<EOF
Dir::Etc::sourcelist "$T/etc/sources.list";
Dir::Etc::sourceparts "$T/etc/sources.list.d/";
Dir::Etc::preferences "$T/etc/preferences";
Dir::Etc::preferencesparts "$T/etc/preferences.d/";
Dir::State::lists "$T/lists/";
Dir::Cache "$T/cache/";
Dir::Cache::archives "$T/cache/archives/";
Dir::Cache::pkgcache "$T/cache/pkgcache.bin";
Dir::Cache::srcpkgcache "$T/cache/srcpkgcache.bin";
Dir::Log "$T/log/";
Debug::NoLocking "true";
APT::Get::List-Cleanup "false";
EOF
)
printf '%s\n' "$OVR" > "$T/etc/apt.conf.d/zzzz-weisssrv-sim"
{ [ -f /etc/apt/apt.conf ] && cat /etc/apt/apt.conf; printf '%s\n' "$OVR"; } > "$T/etc/apt.conf"   # main file is read last
printf 'Dir::Etc::parts "%s/etc/apt.conf.d/";\nDir::Etc::main "%s/etc/apt.conf";\n%s\n' "$T" "$T" "$OVR" > "$T/apt-sim.conf"
if [ "$(id -u)" = 0 ] && id _apt >/dev/null 2>&1; then  # let the _apt download sandbox write into the temp dirs
  chmod 755 "$T"; chown -R _apt:root "$T/lists" "$T/cache" "$T/dl"; fi
A() { APT_CONFIG="$T/apt-sim.conf" "$@"; }
echo; echo "== effective configuration (apt-config dump, redirected keys and hooks)"
A apt-config dump | grep -iE '^(Dir::Etc::(sourcelist|sourceparts|preferences|preferencesparts|parts|main)|Dir::State::lists|Dir::Cache( |::archives|::pkgcache)|Dir::Log |APT::Update::(Pre|Post)-Invoke|DPkg::(Pre|Post)-Invoke|DPkg::Pre-Install-Pkgs|Debug::NoLocking)' | sed "s#$T#\$T#g"
echo; echo "== sources seen by the simulation (\$T copies)"; ls -1 "$T/etc/sources.list.d" "$T/etc/preferences.d" | sed 's/^/   /'
echo; echo "== apt-get update into \$T/lists"
# The copies start without indexes: a source that fails, even transiently, would be missing from every check.
A apt-get update --error-on=any 2>&1 | sed "s#$T#\$T#g" | grep -vE '^(Get|Hit|Ign):[0-9]+ .*(Translation|Contents)' | tail -25; UPRC=${PIPESTATUS[0]}
echo "apt-get update rc=$UPRC"
if [ "$UPRC" != 0 ]; then echo "== the index update failed, so no check runs"; RC=3; finish; fi
echo; echo "== apt-cache policy (release priorities)"; A apt-cache policy 2>&1 | grep -E 'release|^ *[0-9-]+ http|Pinned|^ +[a-z].* -> ' | head -40
echo; echo "== apt-cache policy for the OpenSSH binaries"
A apt-cache policy openssh-client openssh-server openssh-sftp-server openssh-common openssh-client-gssapi openssh-server-gssapi ssh openssh-tests 2>&1
RC=0; WANT=""; MISSING=""; LEFT=""
# Installed here: any state but not-installed or config-files, so a half-configured package counts.
# shellcheck disable=SC2086 # PKGS is a list of names
HAVE=$(dpkg-query -W -f='${db:Status-Abbrev} ${Package}=${Version}\n' $PKGS 2>/dev/null | awk 'substr($1, 2, 1) !~ /[nc]/ { sub(/=.*/, "", $2); printf "%s ", $2 }')
for p in $PKGS; do
  # apt-cache show pkg=ver exits 0 even when the version does not exist, so compare the Version field
  if A apt-cache show "$p=$VERSION" 2>/dev/null | grep -qxF "Version: $VERSION"; then WANT="$WANT $p=$VERSION"
  elif listed "$p" "$SET $HAVE"; then MISSING="$MISSING $p"; else LEFT="$LEFT $p"; fi
done
echo; echo "== packages available at $VERSION:${WANT:- none}"
[ -n "$LEFT" ] && echo "== left out, neither installed here nor of the set:$LEFT"
if [ -n "$MISSING" ]; then echo "== NOT available at $VERSION, installed here or of the set:$MISSING"; RC=2; fi
if [ -z "$WANT" ]; then echo "== version $VERSION not found for any package; the attended install would fail like this:"
  # shellcheck disable=SC2046 # one pkg=version per word
  A apt-get -s install $(for p in $PKGS; do printf '%s=%s ' "$p" "$VERSION"; done) 2>&1 | grep -E '^E:'
  # shellcheck disable=SC2086
  ( cd "$T/dl" && A apt-get download "$(echo $PKGS | awk '{print $1}')=$VERSION" ) 2>&1 | grep -E '^E:' | sed 's/^/download: /'
  RC=2; fi
if [ -n "$WANT" ] && [ -z "$MISSING" ]; then
  echo; echo "== apt-get -s install$WANT  (what the attended install installs)"
  # shellcheck disable=SC2086 # one pkg=version per word
  A apt-get -s install $WANT > "$T/sim-install.txt" 2>&1; SRC_RC=$?
  grep -E '^(Inst|Remv|Conf|E:|W:)|newly installed|upgraded|NOTE' "$T/sim-install.txt"; echo "rc=$SRC_RC"
  [ $SRC_RC = 0 ] || RC=3
  EXP=" $(for w in $WANT; do printf '%s ' "${w%%=*}"; done)"
  # an Inst of a package outside the set, or any Remv, is unexpected (awk: portable to every bash)
  UNEXP=$(awk -v set="$EXP" '/^(Inst|Remv)/{ if ($1=="Remv" || index(set, " " $2 " ")==0) print $1, $2 }' "$T/sim-install.txt")
  if [ -n "$UNEXP" ]; then echo "UNEXPECTED changes beyond the install set:"; echo "$UNEXP" | sed 's/^/   /'; RC=2
  elif [ $SRC_RC = 0 ]; then echo "CHECK: only the install set changes (no other package installed, upgraded or removed)"; fi
  echo; echo "== apt-get -s upgrade with the candidate configuration (what a routine upgrade would do once the files exist)"
  A apt-get -s upgrade > "$T/sim-upgrade.txt" 2>&1
  grep -E '^(Inst|Remv)|kept back|held|upgraded' "$T/sim-upgrade.txt" | head -40
  OTHERBPO=$(grep -E '^Inst' "$T/sim-upgrade.txt" | grep -i backports | awk -v set="$EXP" 'index(set, " " $2 " ")==0 {print $2}')
  if [ -n "$OTHERBPO" ]; then echo "OTHER backports packages in a routine upgrade: $OTHERBPO"; RC=2; else echo "CHECK: no package outside the install set comes from backports in a routine upgrade"; fi
fi
if [ -n "$DL" ] && [ -n "$WANT" ] && [ -z "$MISSING" ]; then
  echo; echo "== download the target set ($VERSION) and the installed set into $DL"
  CUR=$(dpkg-query -W -f='${db:Status-Abbrev} ${Package}=${Version}\n' 'openssh-*' ssh 2>/dev/null | awk '$1=="ii"{print $2}')
  for set in target current; do
    if [ $set = target ]; then LIST=$WANT; else LIST=$CUR; fi
    # shellcheck disable=SC2086 # one pkg=version per word
    v=$(printf '%s\n' $LIST | head -1 | sed 's/^[^=]*=//'); vd=$(printf '%s' "$v" | tr ':~' '_-')
    # shellcheck disable=SC2086
    rm -rf "$T/dl"/*; ( cd "$T/dl" && A apt-get download $LIST ) > "$T/dl.log" 2>&1; DRC=$?
    grep -E '^(Get|Err|E:|W:)' "$T/dl.log" | sed "s#$T#\$T#g" | cut -c1-200; echo "apt-get download ($set) rc=$DRC"
    if [ $DRC = 0 ]; then install -d -m 0700 "$DL/$vd"; cp "$T/dl"/*.deb "$DL/$vd/"; chmod 0600 "$DL/$vd"/*.deb
      ( cd "$DL/$vd" && sha256sum *.deb | tee SHA256SUMS ); else RC=3; fi
  done
fi
finish
