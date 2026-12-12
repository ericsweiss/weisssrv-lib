# weisssrv.infra.base

Foundational system configuration applied to all managed hosts. Provides essential packages, Proxmox repository setup, SSH hardening, fail2ban intrusion prevention, user management, timezone configuration, and DNS settings.

## What this role manages

**Packages.** On a PVE host it disables the enterprise repos and enables
`pve-no-subscription` as a deb822 stanza pinned to the Proxmox archive keyring
through `Signed-By`. It installs `base_common_packages` everywhere and
`base_vm_packages` on KVM guests only.

**Admin user.** It creates the admin account with passwordless sudo, validated
with `visudo`. The SSH key list is additive by default: dropping a key does not
revoke it, and the run still reports converged. Set
`base_ssh_authorized_keys_exclusive: true` to make the list authoritative, which
also removes keys installed outside Ansible. The list is deployed in one call,
joined with real newlines; a literal backslash-n would collapse every key into
one malformed line. An empty list under `exclusive` is refused, because it
would strip every key from the host.

**SSH hardening.** A `00-hardening.conf` drop-in disables root login, password
and keyboard-interactive auth and X11 forwarding, and sets `MaxAuthTries 3` and
keepalives. First match wins, so it beats cloud-init drop-ins. The candidate is
merged with the host's real config in a temp dir and checked with `sshd -t`
before install. Afterwards `sshd -T` must show exactly one `Port`, so a stale
port line fails the run instead of leaving the old port open.
`ssh_permit_root_login` is normalized to sshd's spelling first, because an
unquoted YAML `no` arrives as a boolean.

**Fail2ban.** The sshd jail runs everywhere, the pveproxy jail where enabled,
and the recidive jail on physical hosts and VMs. Unprivileged LXC containers
lack `CAP_NET_ADMIN`, so they use `banaction = route` and skip recidive.
`base_fail2ban_ignoreip` networks are never banned.

**DNS.** The shared `resolv_conf` role writes an immutable `/etc/resolv.conf`.
A resolver host gets `127.0.0.1` once `dig @127.0.0.1` answers, and
`base_bootstrap_dns_servers` until then. Every other host gets `dns_servers`.
Unprivileged LXC containers cannot set the immutable flag, so the role warns
there.

**System.** It sets the timezone, using the symlink method in containers. It
masks `openipmi.service` on hosts without IPMI, whose init script otherwise
leaves systemd degraded. It turns unattended-upgrades off on every guest and
container, writing the `20auto-upgrades` knobs even when the package is absent.
NIC offloads belong to `weisssrv.infra.nic_tuning`.

**Attended steps.** Two further entry points change a host's OpenSSH package
and its cloud-init host keys. Nothing in the role's main flow reaches them, and
each acts only when a run that names the host asks for it; see
[Attended steps](#attended-steps).

## Configuration

### Required Variables

These are **collection-wide site inputs** — several roles read them, so they
are deliberately not role-prefixed:

```yaml
admin_user: ops                  # `root` (the default) manages no admin user
admin_email: ops@example.com     # used by fail2ban notifications
ssh_port: 22
ssh_permit_root_login: "no"      # "prohibit-password" where migration needs it
                                 # unquoted no/yes (YAML booleans) are accepted too
ssh_password_authentication: false
ssh_pubkey_authentication: true

# `from=` restrictions are strongly recommended
ssh_authorized_keys:
  - 'from="10.0.0.0/24,100.64.0.0/10" ssh-ed25519 AAAA... admin'

dns_servers: [10.0.0.150, 10.0.0.160]
timezone: Etc/UTC
```

`tasks/ssh.yml` refuses to write the hardening drop-in when the combination
would lock SSH out: `ssh_permit_root_login: "no"` **and**
`ssh_password_authentication: false` **and** no managed admin user with a key
(`admin_user` left at `root`, or `ssh_authorized_keys` empty). Any one of those
three is a surviving login path — password authentication counts because it
keeps every pre-existing account reachable, which is how a host whose keys come
from cloud-init or image baking stays reachable. Either provision the account
and key, relax `ssh_permit_root_login`, or leave password auth on.

The condition is `base_ssh_login_path_survives` in `defaults/main.yml` — one
expression, asserted by `tasks/ssh.yml` and driven case-by-case by the
accept/reject matrix in `molecule/default/verify.yml` (which loads that same
defaults file), so the guard cannot drift from its tests.

### Variables

Every key in `defaults/main.yml`. The first group aliases a collection-wide site
input, so a site can set either name.

| Variable | Purpose | Default |
|---|---|---|
| `base_admin_user` | Admin account the role creates, sudo-enables and keys; `root` manages no admin user | `admin_user`, else `root` |
| `base_admin_email` | Address fail2ban notifications go to | `admin_email`, else `root@localhost` |
| `base_ssh_port` | Port the hardening drop-in sets, and the port the sshd jail watches | `ssh_port`, else `22` |
| `base_ssh_permit_root_login` | `PermitRootLogin` value as the site spells it | `ssh_permit_root_login`, else `no` |
| `base_ssh_permit_root_login_effective` | The same value normalized to sshd's spelling; used for rendering and comparison | derived |
| `base_ssh_password_authentication` | `PasswordAuthentication` | `ssh_password_authentication`, else `false` |
| `base_ssh_pubkey_authentication` | `PubkeyAuthentication` | `ssh_pubkey_authentication`, else `true` |
| `base_ssh_service_name` | sshd unit name used by the restart handler | `ssh` |
| `base_ssh_authorized_keys` | Keys installed for the admin user | `ssh_authorized_keys`, else `[]` |
| `base_ssh_authorized_keys_exclusive` | Make the key list authoritative | `false` |
| `base_ssh_login_path_survives` | Lockout guard expression asserted by `tasks/ssh.yml` | derived |
| `base_timezone` | System timezone | `timezone`, else `Etc/UTC` |
| `base_common_packages` | Packages installed on every host | curl, wget, neovim, htop, tmux, git, jq, unzip, rsync, net-tools, dnsutils, ca-certificates, gnupg, lsb-release, sudo |
| `base_vm_packages` | Packages installed on KVM guests only | `[qemu-guest-agent]` |
| `base_dns_servers` | Resolvers written to `/etc/resolv.conf` on a non-resolver host | `dns_servers`, else `base_bootstrap_dns_servers` |
| `base_is_resolver_host` | This host runs the site resolver | `false` |
| `base_bootstrap_dns_servers` | Resolvers a resolver host uses until its own answers | `[1.1.1.1, 8.8.8.8]` |
| `base_resolver_probe_name` | Name the resolver probe queries | `example.com` |
| `base_fail2ban_enabled` | Install and configure fail2ban | `true` |
| `base_fail2ban_ignoreip` | Never-banned networks; add the site LAN and any VPN range | `[127.0.0.1/8, ::1]` |
| `base_fail2ban_default_bantime`, `base_fail2ban_default_findtime`, `base_fail2ban_default_maxretry` | Jail defaults in `jail.local` | `1h`, `10m`, `5` |
| `base_fail2ban_sshd_enabled` | sshd jail | `true` |
| `base_fail2ban_sshd_port` | Port the sshd jail watches | `base_ssh_port` |
| `base_fail2ban_sshd_maxretry`, `base_fail2ban_sshd_bantime`, `base_fail2ban_sshd_findtime` | sshd jail tuning | `5`, `1h`, `10m` |
| `base_fail2ban_recidive_enabled` | Repeat-offender jail; off on containers | `true` |
| `base_fail2ban_recidive_bantime`, `base_fail2ban_recidive_findtime`, `base_fail2ban_recidive_maxretry` | Recidive jail tuning | `1w`, `1d`, `3` |
| `base_fail2ban_pveproxy_enabled` | pveproxy jail; enable on Proxmox hosts | `false` |
| `base_fail2ban_pveproxy_port` | Port the pveproxy jail watches | `8006` |
| `base_fail2ban_pveproxy_maxretry`, `base_fail2ban_pveproxy_bantime`, `base_fail2ban_pveproxy_findtime` | pveproxy jail tuning | `5`, `1h`, `10m` |
| `base_fail2ban_email_enabled` | Send ban notifications through the local relay | `false` |
| `base_fail2ban_email_dest`, `base_fail2ban_email_sender` | Notification addresses | `base_admin_email`, `fail2ban@<host>` |
| `base_fail2ban_email_action` | fail2ban action used for notifications | `%(action_mwl)s` |
| `base_skip_ssh_config` | Skip the sshd hardening drop-in | `false` |
| `base_skip_dns_config` | Skip `/etc/resolv.conf` management | `false` |
| `base_skip_timezone_config` | Skip the timezone | `false` |
| `base_skip_sudoers_validation` | Skip `visudo -cf` on the admin sudoers file | `false` |
| `base_attended_apply` | Lets an attended entry point act; every one refuses while it is false | `false` |
| `base_attended_hosts` | The hosts the attended run names; an entry point refuses any other host | `[]` |
| `base_openssh_package_state` | `backports` or `distro` for `tasks_from: openssh-package` | `""` (refused) |
| `base_openssh_backport_version` | The approved backports version, for example `1:10.6p2-1~bpo13+1` | `""` (refused for `backports`) |
| `base_openssh_packages` | The packages the step saves, installs, holds and pins | `openssh-client`, `openssh-server`, `openssh-sftp-server`, `openssh-common` |
| `base_openssh_backports_uri` | Archive the backports source names | `http://deb.debian.org/debian` |
| `base_openssh_backports_suite` | Backports suite of the source and of the negative pin; `backports` refuses one that names no codename | `<distribution codename>-backports` (from gathered facts) |
| `base_openssh_backports_keyring` | `Signed-By` keyring of the backports source | `/usr/share/keyrings/debian-archive-keyring.gpg` |
| `base_openssh_package_revert_seconds` | Delay of the package revert timer | `600` |
| `base_ssh_host_key_guard_node` | Inventory name of the Proxmox node holding the guest, for `tasks_from: ssh-host-key-guard` | `""` (refused) |
| `base_ssh_host_key_guard_vmid` | The guest's VM id on that node | `""` (refused) |

## Attended steps

`tasks/openssh-package.yml` and `tasks/ssh-host-key-guard.yml` are entry points
for an attended playbook (`include_role` with `tasks_from`). No deploy path
calls them, and every new input defaults to off, so a normal run of the role
writes none of their files. Each starts with the same refusal: it acts only
with `base_attended_apply: true`, on a host listed in `base_attended_hosts`, and
with that host alone in its batch (`serial: 1`). The package step refuses check
mode (`weisssrv-apt-sim` is its dry run); the guard's check mode reads the
snippets and reports the file it would write.

```yaml
- name: Move OpenSSH on one named host
  hosts: "{{ target }}"
  serial: 1
  tasks:
    - name: Run the OpenSSH package step
      ansible.builtin.include_role:
        name: weisssrv.infra.base
        tasks_from: openssh-package
      vars:
        base_attended_apply: true
        base_attended_hosts: "{{ target.split(',') }}"
        base_openssh_package_state: backports
        base_openssh_backport_version: "1:10.6p2-1~bpo13+1"
```

### OpenSSH package step (`tasks_from: openssh-package`)

`backports` moves the host to the approved backport, in this order, which keeps
a routine `apt-get upgrade` from ever installing the backport by itself:

1. Refuses unless the host runs its distribution's OpenSSH, neither
   `weisssrv-ssh-revert.timer` nor `weisssrv-openssh-rollback.timer` is enabled,
   no package rollback or install is running (its units, or the rollback
   script's lock), no rollback has run since the `distro` state last accepted
   one (the start mark below), and `/usr/sbin/policy-rc.d` is absent (it would
   stop the package scripts restarting sshd). Installs `/usr/local/sbin/weisssrv-apt-sim` and runs it:
   the install is simulated, and the backport set and the installed set are
   downloaded, checked by apt against the signed index, into
   `/var/lib/weisssrv/openssh-debs/<version>/` (root, 0700, with a
   `SHA256SUMS` each, exposed as `base_openssh_package_saved`). Installs
   `/usr/local/sbin/weisssrv-openssh-rollback`, records the installed version and
   the listener's banner as its target, and arms the package revert timer
   (`weisssrv-openssh-rollback.timer`, enabled under `timers.target`, so it also
   fires after a reboot; `base_openssh_package_revert_seconds`).
2. Installs the saved backport files with the archive sources off for that one
   command (`Dir::Etc::SourceList=/dev/null`, an empty `SourceParts`), as the
   transient unit `weisssrv-openssh-install` on the host, so a dropped session
   cannot interrupt dpkg, and polls the unit until it ends.
3. Confirms the install unit succeeded, the backport is installed and
   `ssh.service` was restarted by the package scripts. On any failure in 2 or
   3 it starts the rollback script at once as the transient unit
   `weisssrv-openssh-rollback-run`, polls it and stops with its result; while
   the install unit is still running it starts nothing and leaves the timer to
   roll back. Otherwise it stops with the timer still armed and
   `base_openssh_package_pending_cancel` set: the attended run proves a
   brand-new login (no shared connection) and cancels the timer from it
   (`systemctl disable --now`, `daemon-reload`, `is-enabled` not `enabled`).

Run again on a host already on the approved version, the step does 4 and 5.
It refuses while either timer is enabled, while a package rollback or install
is running, once a rollback has started since the target was recorded (the
timer disables itself when it fires, so its run leaves the start mark
`/var/lib/weisssrv/openssh-debs/rollback-started` instead), and on a host
without the rollback script, its target and the saved `openssh-server` package
of the version the target records (a backport installed some other way would
be held and pinned with no way back).

4. Holds `base_openssh_packages`.
5. Writes `/etc/apt/preferences.d/weisssrv-openssh` (the approved version at
   990, every other version from the backports suite at -1, the GSSAPI
   variants included), then `/etc/apt/sources.list.d/weisssrv-openssh-backports.sources`.
   A failure here removes both files again, so no host keeps the source and the
   preferences without the held package.

`distro` returns the host to the recorded distribution version. It refuses
while `weisssrv-ssh-revert.timer` is enabled, while
`/etc/ssh/sshd_config.d/20-weisssrv-pqsig.conf` exists (removing it and
restarting sshd is the attended run's own first step, under its sshd revert),
or without the rollback script and its target. It then starts
`weisssrv-openssh-rollback --packages-only` on the host as the transient unit
`weisssrv-openssh-rollback-run`, so a dropped session cannot stop it halfway,
and polls the unit until it ends. A host already on a distribution version
(not a backport), with neither apt file and no OpenSSH hold, is left alone, so
a security update made after the rollback is never replaced by the saved one.
Once the host is back it clears the start mark: a rollback the run did not ask
for (the timer's, the install's own, or one through the hypervisor) blocks
`backports` until a `distro` run has accepted it.

### `weisssrv-openssh-rollback`

Run by the package revert timer, by the step above, or by hand as root when SSH
itself is down (for example `pct exec <id> -- /usr/local/sbin/weisssrv-openssh-rollback`
or `qm guest exec <id> --timeout 900 -- …` from the hypervisor). It works from
the saved files only, so it needs neither the archive nor the network.

| Invocation | Does |
|---|---|
| no argument | 1 removes `20-weisssrv-pqsig.conf`, recreates `/run/sshd`, runs `sshd -t` and restarts sshd; 2 removes the preferences and the source; 3 releases the OpenSSH holds; 4 installs the saved distribution packages with the archive sources off and `--allow-downgrades`; 5 verifies |
| `--packages-only` | 2 to 5, after the caller did 1; refused while `20-weisssrv-pqsig.conf` exists |
| `--record` | Writes the target (`/var/lib/weisssrv/openssh-debs/rollback-target`: the installed version and the listener's banner) and clears the start mark; refused for a backports version or without a saved `openssh-server` package |

Every mode takes the lock `/run/lock/weisssrv-openssh-rollback` first and
refuses while another run holds it, so the timer, the package step and a hand
run never overlap. The no-argument and `--packages-only` modes refuse while
`weisssrv-ssh-revert.timer` is enabled, so no sshd revert can land after the
downgrade; `--record` does not look at it (the package step refuses an armed
timer before it records). Past their refusals they write the start mark
`/var/lib/weisssrv/openssh-debs/rollback-started`, and they disable the package
revert timer only after step 5 has verified, so a run the step or a hand
started that is cut, killed or lost to a reboot leaves the timer armed to run
once more. The timer's own run does not repeat: its service disables the timer
before the script starts, so a rollback that keeps failing cannot run again at
every boot.

The restart in step 1 resets `ssh.service` and, ignoring the result where the
unit is not loaded, `ssh.socket`. It restarts `ssh.service` when `ssh.socket`
is not enabled, is active, or `/var/lib/weisssrv/ssh-listener-standalone`
exists; otherwise it stops `ssh.service` and starts `ssh.socket`, then
`ssh.service`. It never restarts `ssh.socket` under a running service and never
names `sshd.service`. A failed restart there does not stop the downgrade, which
is what repairs a sshd that dies at start. When `sshd -t` fails, the run stops
before any package change unless a backport is installed and nothing answers
on `127.0.0.1`: a backport binary that cannot even check its configuration is
what the downgrade repairs, so the run goes on without a restart, and a
listener that is up is never touched.

Before step 4, a dpkg run that was interrupted (`dpkg --audit` reports
packages, or `/var/lib/dpkg/updates` holds files) is completed with
`dpkg --configure -a`, since apt refuses every install until then; the install
waits up to 120 s for the dpkg lock. A distribution version above the recorded
one (a security update made after an earlier rollback) is kept, and step 5
then expects that version and its own banner. After step 4, a host whose
`ssh.socket` is enabled, inactive and not recorded standalone gets the restart
rule once more, because the package scripts leave the socket inactive and
`ssh.service` standalone. Step 5 requires the expected version installed, a
candidate that is not a backport, a security suite in the version table, no
OpenSSH hold, and the expected banner on `127.0.0.1` at sshd's port; a listener
that does not answer is restarted once. Output goes to stdout and, outside
systemd, the journal.

| Exit | Meaning |
|---|---|
| 0 | rolled back and verified, or the target recorded |
| 1 | a step or the verification failed; the log names it |
| 2 | usage error |
| 3 | refused; nothing was changed |

### `weisssrv-apt-sim`

`weisssrv-apt-sim -v VERSION [-p "PKGS"] [-d DIR] [-s SOURCES] [-r PREFS] [-k]`
copies the host's apt sources, preferences and configuration into a temporary
directory, adds the candidate source (`-s`, default the Debian backports suite)
and preferences (`-r`, `@VERSION@` replaced; default the pin above) to the
copies only, clears the update and dpkg hooks there, and has apt update,
simulate the install of `PKGS` (default the four OpenSSH packages) at
`VERSION`, and simulate a routine upgrade, all against the copies. `-d` also
downloads that set and the installed OpenSSH set into `DIR/<version>/`. A
manifest of `/etc/apt`, `/var/lib/apt`, `/var/cache/apt`, `/var/log/apt` and
`/var/lib/dpkg` before and after proves the host's own apt state unchanged. It
runs as root or unprivileged; `-k` keeps the temporary directory.

The copies start without indexes, so the update runs with `--error-on=any`: a
source that fails to update, even transiently, ends the run before any check,
which would otherwise see the other sources only (the host's apt state is still
compared). The four OpenSSH packages
move together, so a name of `PKGS` without `VERSION` fails the plan, and is
named, when it is one of the four or is installed on the host (in any state but
not-installed or config-files): installing the rest would leave mixed versions
or a missing dependency, so nothing is then simulated or downloaded. Any other
name without `VERSION`, such as a GSS-API variant, `openssh-tests` or `ssh` on
a host that lacks it, is left out and listed.

| Exit | Meaning |
|---|---|
| 0 | the install changes only the set, no other backport would follow in an upgrade, and the host's apt state is unchanged |
| 1 | the host's apt state changed during the run (a concurrent apt run can cause this) |
| 2 | the plan is not as expected: the version is missing for every package, for one of the four or for a package installed on the host, another package would change, or another backport would follow |
| 3 | usage error, a failed index update, or an apt or download error |

### cloud-init host key guard (`tasks_from: ssh-host-key-guard`)

On a cloud-init guest whose instance id changes, cloud-init deletes every
`/etc/ssh/ssh_host_*key*` and regenerates only its default types. The step
writes `/etc/cloud/cloud.cfg.d/99-weisssrv-keep-ssh-host-keys.cfg`
(`#cloud-config`, `ssh_deletekeys: false`), validated with
`cloud-init schema --config-file` before it is moved into place, and restarts
nothing. User data and vendor data override that file, so it first reads the
guest's `cicustom` snippets on its Proxmox node (`qm config`, `pvesm path`,
read-only) and refuses if a user or vendor snippet names `ssh_deletekeys` or
`ssh_genkeytypes`, or cannot be read. The same `qm config` read proves the VM
id is this guest: its `smbios1` uuid must equal the guest's
`/sys/class/dmi/id/product_uuid` (case aside), and the step refuses when they
differ or either is missing. It also refuses a host without cloud-init.
The guard keeps host keys only; the keys cloud-init gives accounts are a
separate matter.

## Dependencies

None — this is the foundational role. It includes
`weisssrv.infra.resolv_conf` for /etc/resolv.conf.
