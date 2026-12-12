# unifi-network

A UniFi site's networks, firewall zones and zone-based policies, WLANs, client
reservations, port forwards and hardened site settings — as code, against the
`ubiquiti-community/unifi` provider.

The module is the **shape**; the VLAN/zone/policy inventory is site data the
caller supplies (a cluster instance's `terraform/unifi` root). It manages
objects, and switch ports one at a time through `switch_ports`; no device is
adopted or configured here — see "What this module cannot manage".

## Consuming it

The tag below is an example: use the tag your repo pins (docs/VERSIONING.md).

```hcl
module "network" {
  source = "git::https://git.ericsweiss.com/eric/weisssrv-lib.git//terraform/modules/unifi-network?ref=v0.31.0"

  networks = {
    # `subnet` is GATEWAY form: the host part is the gateway address.
    default = {
      name   = "Default"
      subnet = "10.0.1.1/24"
      dhcp   = { start = "10.0.1.100", stop = "10.0.1.199", dns_servers = local.dns_ips }
    }
    iot = {
      name          = "IoT"
      vlan          = 30
      subnet        = "10.0.30.1/24"
      domain_name   = "example.internal"
      igmp_snooping = true
      dhcp          = { start = "10.0.30.50", stop = "10.0.30.249", dns_servers = local.dns_ips }
    }
  }

  # Ranges outside the controller's world that no VLAN above may overlap.
  reserved_cidrs = ["10.42.0.0/16", "10.43.0.0/16"]

  # One zone per network: inter-zone traffic is denied by default, so every
  # allowance below is explicit and nothing depends on rule order.
  zones = {
    iot = { networks = ["iot"] }
  }

  policies = [
    {
      name     = "iot-to-dns"
      protocol = "tcp_udp"
      source   = { zone = "iot" }
      destination = {
        zone = "internal" # a builtin_zone_names key
        ips  = local.dns_ips
        port = "53"
      }
    },
  ]

  wlans = {
    iot = {
      ssid                 = "example-iot"
      network              = "iot"
      passphrase           = var.wlan_passphrase_iot
      wpa3                 = false # ESP32-class gear: plain WPA2, PMF off
      allow_2ghz_high_perf = true  # do not steer capable clients off 2.4 GHz
      # No `bands`: the console owns the band set, which is what lets a 6 GHz
      # toggle made in the UI survive an apply. Set it to enforce one instead.
    }
  }

  clients = {
    hue = { mac = "00:17:88:7e:c7:a2", name = "hue-bridge", fixed_ip = "10.0.30.3", network = "iot" }
  }

  port_forwards = {
    wg = { protocol = "udp", wan_port = "51820", ip = "10.0.1.99", port = "51820" }
  }

  site_settings = {
    igmp_snooping_networks = ["iot"]
  }
}
```

The provider and backend are the **root module's** job — a reusable module can
declare neither:

```hcl
provider "unifi" {
  api_url = var.unifi_api_url # https://<gateway>, no /api path
  api_key = var.unifi_api_key # UniFi OS -> Control Plane -> Integrations -> API Key
  # The console serves its own self-signed certificate on the LAN address.
  allow_insecure = true
}

terraform {
  backend "http" {} # configured via TF_HTTP_* (ci/templates/terraform-http-backend.yml)
}
```

`unifi_api_key` and every WLAN passphrase are injected as `TF_VAR_*` from the
caller's secrets backend at apply time, never defaulted and never committed to
git.
A key that resolves to an empty string authenticates as nobody and the plan
fails at the first data read — declare the variables `sensitive` with a
non-emptiness validation in the root, so the failure names the missing item.

`passphrase` reaches the controller as the write-only `passphrase_wo`, so no
PSK is written to Terraform state; a saved plan file still carries the `TF_VAR`
values, so do not keep one. State versions written before the module used
write-only arguments still hold the keys they were given.

## Inputs

| Input | Type | Default | Notes |
|---|---|---|---|
| `networks` | map(object) | — | Keyed by identity string; the key is what every other input references. `subnet` is gateway form (`10.0.30.1/24`). The built-in Default network is keyed **`default`**. Field rules: the variable description in `variables.tf`. |
| `reserved_cidrs` | list(string) | `[]` | Ranges outside this controller's own networks that no managed network may overlap: the k3s pod and service CIDRs, and any neighbouring site's range. The LAN is itself a `networks` entry, so the overlap rule on that variable already covers it. Checked on `unifi_network`, which names the colliding pair, because a variable validation cannot read another variable at this module's Terraform floor. |
| `zones` | map(object) | `{}` | Custom firewall zones keyed by DISPLAY NAME; `networks` lists `networks` keys, each of which may appear in at most one zone, and every member must be a `corporate` network. Membership is a full replacement on every apply. The key may not be a name reserved for a built-in — `Internal`, `External`, `Gateway`, `Hotspot`, `Vpn`, `Dmz`, or any name `builtin_zone_names` declares. |
| `builtin_zone_names` | map(string) | `{internal="Internal", external="External", gateway="Gateway"}` | Short name → the controller's display name. Only the entries a policy endpoint actually names are read, so an unused one costs nothing; confirm the display names of the ones you use against the live controller. |
| `policies` | list(object) | `[]` | `name` (unique — it is the resource key), `action` (`ALLOW`), `protocol` (`all`), `source`/`destination` `{zone, ips, networks, port}`, `create_allow_respond`, `logging`. `zone` resolves against `zones` **and** `builtin_zone_names`. Field rules: `variables.tf`. |
| `wlans` | map(object) | `{}` | **sensitive**; the passphrase is write-only and never in state (see "Consuming it"). `{ssid, network, passphrase, passphrase_version, wpa3, wpa3_mode, pmf_mode, l2_isolation, allow_2ghz_high_perf, hide, bands}`. `passphrase_version` (default 1) re-sends the passphrase when it moves ("Rotating a WLAN passphrase"). `security = "wpapsk"` is fixed. `wpa3 = true` is transition mode with PMF optional and `false` plain WPA2 with PMF disabled; `wpa3_mode = "only"` drops the WPA2 fallback and takes PMF `required` (its default there), and `pmf_mode` overrides the PMF default except that WPA3 never takes `disabled`. Unset, `wpa3_mode` and `pmf_mode` change nothing. `bands` decides who owns the band set — see below. Field rules: `variables.tf`. |
| `qos_rate_name` | string | `"Default"` | Client QoS rate (old "user group") every WLAN is assigned to; `unifi_wlan.user_group_id` is Required with no default. Read only when `wlans` is non-empty, so a gateway-only site never fails a plan on a rate name it does not use. |
| `clients` | map(object) | `{}` | `{mac (colon form), name, fixed_ip, network, note}`. `fixed_ip` requires `network`, must lie inside that network's SUBNET and must sit OUTSIDE its DHCP pool. Both are plan-time errors on `unifi_client`: the controller leases the pool out dynamically, so a reservation inside it races those leases. |
| `port_forwards` | map(object) | `{}` | `{protocol, wan_interface, wan_port, ip, port, logging}`; ports are strings, so ranges and lists work — each port 1-65535, each range ascending. `wan_interface` is `wan` (default), `wan2` or `both`; any source. `logging` (default `false`) toggles the gateway's per-forward WAN hit logging. |
| `site_settings` | object | hardened baseline | `auto_upgrade=false`, `network_optimization=false`, `upnp=false` (also NAT-PMP), `ips_mode="ids"`, `igmp_snooping_networks=[]` — the empty list leaves the site's IGMP-snooping toggle **unmanaged**, see below. `ips_mode` is create-time intent only ("Apply is supervised"). `mdns` (default unset, console-owned) scopes the site's mDNS reflector: `{enabled_for, mode, predefined_services, networks}`, see "mDNS reflection". |
| `switch_ports` | map(object) | `{}` | One `unifi_device_port` per entry: `{device_mac, index, name, forward, native_network, tagged_vlan_mgmt, tagged_networks, excluded_networks, voice_network, …}` plus every other override field the provider exposes (`variables.tf`). Network fields take `networks` keys. Declare every field the live entry holds — see "Switch ports". |

Two input names deliberately do not match the provider attribute they drive:

- **`wlans[*].allow_2ghz_high_perf`** is the inverse of `no2ghz_oui`. UniFi's
  toggle is "connect high-performance clients to 5 GHz only"; the input says
  what it *permits*, and defaults `false` so an unset WLAN keeps the
  controller's own posture. Set it `true` on an IoT SSID.
- **`site_settings.upnp`** drives `usg.upnp.enabled` *and*
  `usg.upnp.nat_pmp_enabled`: leaving NAT-PMP on while UPnP is off still lets a
  LAN host punch its own hole.

`wlans[*].bands` chooses an OWNER for the band set rather than a value.
Unset — the default — the module writes nothing: `wlan_bands` is Optional +
Computed, so the console keeps whatever bands it has and a band enabled in the
UI survives every apply. Give it a list and terraform owns the set instead,
re-asserting it on every apply and reverting a UI change.

Leaving `bands` unset is how a 6 GHz SSID works: see "6 GHz, in code" below.

`site_settings.igmp_snooping_networks` is opt-in, not a toggle: a non-empty list
writes the `igmp_snooping` block and enables snooping for exactly those
networks, and the empty default writes **no block at all**, so adopting this
module never turns off snooping a site configured in the UI. Emptying the list
again stops managing the setting rather than disabling it — reset it in the
console if that is what you meant.

## What this module does not validate

Every address input is checked for SHAPE (bare IPv4, IPv4 CIDR, gateway-form
subnet), for octet RANGE — `10.0.30.999` is four dotted octets and is rejected —
and for CONTAINMENT, by masking both addresses to the same prefix.
`networks[*].dhcp.start`/`.stop` must lie inside their own network's subnet and
clear of its gateway, `clients[*].fixed_ip` must lie inside its network's subnet
and outside its DHCP pool, no two `networks` subnets may overlap, and none may
overlap a `reserved_cidrs` entry. A renumber therefore fails the plan until the
subnet, its pool and its reservations all change in one edit.

What is left to the controller is what only it knows: whether a `clients` MAC
has ever been seen on the wire, and whether a `port_forwards` target answers on
the port it forwards.

IPv6 is not configured, and that is a posture, not an omission: no input touches
any `ipv6_*` attribute, so every managed network keeps the provider default
`ipv6_interface_type = "none"` and hands out no GUA. A site that wants IPv6 has
to add the v6 attributes here *and* the v6 counterparts of every allowlist below
the gateway (host firewall sets, ingress allowlists, network policies) in the
same change — an IPv4-only allowlist under a v6-capable client is an open door
that no plan shows.

## Outputs

`network_ids`, `zone_ids` (custom zone keys **and** the built-in keys the
policies reference, in the one namespace policies resolve against), `wlan_ids`.

## What this module cannot manage

The provider's limits at v0.65.0 and what this module leaves to the console by
design. Everything here is a UI step or a runbook
step in the consuming repo — none of it is drift this module will report.
Issue and PR numbers refer to the
[ubiquiti-community/terraform-provider-unifi](https://github.com/ubiquiti-community/terraform-provider-unifi/issues)
tracker.

| Not managed | Why |
|---|---|
| **Policy ORDER** | `unifi_firewall_policy.index` is read-only; the controller appends every new policy to the end of its zone-pair and the Integration API exposes no reorder (provider issue 407). The zone-per-network model is what makes that safe: entries are allowances against a default deny, not a first-match list. |
| **Devices** | `unifi_device` adopts only (it cannot create a device) and the module does not declare it; a port is managed through `switch_ports` instead, which never touches the device's other ports. |
| **6 GHz, in code** | `6g` in a band set this module WRITES is untested here against the provider's fix for issue 406. Enable it in the console and leave `wlans[*].bands` unset — the module then writes no band set, so the console's stays (Inputs, above). |
| **Per-SSID band steering** | `bandsteering_mode` lives on `unifi_device`; the WLAN attribute of that name is deprecated (provider issue 388). `allow_2ghz_high_perf` is the closest per-SSID control. |
| **A network's zone from the network side** | `unifi_network.firewall_zone_id` competes with `unifi_firewall_zone.networks` for the same controller field; zone membership is set only from `zones`. |
| **Built-in zones as resources** | Importable by name (`name=Internal`), but Internal is the controller's catch-all and External holds the WAN, and an update with no `network_ids` sends an empty list. They are read through `data.unifi_firewall_zone`, and the `custom_zones_left_internal` check warns when a custom zone's network is still listed in Internal. |
| **WLAN AP-group membership** | The controller assigns the default AP group on every WLAN write and reads it back. The module never sets `ap_group` and `ignore_changes`es it, along with `minrate_setting_preference`. Set AP groups and minimum data rates in the console. |
| **Virtual-network overrides on the default network** | The controller rejects them (`api.err.VirtualNetworkOverrideUnsupportedForDefaultNetwork`), so a client whose `network` is the `default` key is written as a bare fixed-IP reservation with no override. Clients on any other network still steer. |
| **An empty DHCP DNS list** | Written as `[]` the controller never converges it (provider issue 429), so an empty `dhcp.dns_servers` sends null and leaves clients on the gateway's own resolver. |
| **`unifi_port_forward.enabled`** | Deprecated in the provider and taken from the controller when unset, so the module leaves it alone. A forward exists while its `port_forwards` entry does. |
| **A passphrase changed in the console** | Write-only values are never read back, so the plan cannot see a PSK the console changed; bumping `passphrase_version` re-sends the declared key. |
| **Day-2 IPS mode** | `lifecycle { ignore_changes = [ips] }` on `unifi_setting.site` makes the whole `ips` block create-time intent: an imported site never receives it, and changing `site_settings.ips_mode` plans nothing. Set it in the console ("Apply is supervised"). |

Two behaviours to verify on the controller rather than assume:

- **Does a custom zone take its network out of `Internal`?** The provider issues
  exactly one API call, for the zone it manages: it neither moves nor detects
  anything else. After the first custom-zone apply, read the built-in zone's
  membership and check the network left it — from the caller, that data source
  is inside the module:

  ```bash
  terraform state show 'module.network.data.unifi_firewall_zone.builtin["internal"]'
  ```

  If the network did not leave, it sits in two zones and policy evaluation is
  ambiguous. (The lookup key is a `builtin_zone_names` key, and only the keys a
  policy references are read at all.)

  Because that answer is unverified, a policy endpoint may not name a network
  through a zone that does not hold it: a `networks` list on a custom-zone
  endpoint must be that zone's own membership, and one on a **built-in**
  endpoint may not name a network this module has placed in a custom zone. The
  module refuses the contradiction rather than betting on which way the
  controller resolves it.
- **The built-in zone display names.** `Internal` / `External` / `Gateway` are
  the defaults here; capitalisation matters and localised controllers differ. A
  wrong name fails the data read.

## Rotating a WLAN passphrase

The key is write-only, so a new value alone plans nothing. Change the
secret-store value and bump that WLAN's `passphrase_version` in the same change;
the plan shows only `passphrase_wo_version N -> N+1`, and the supervised apply
re-provisions that one SSID, whose clients re-join with the new key.

## mDNS reflection

`site_settings.mdns` writes the reflector's mode on `unifi_setting.site` and,
with `enabled_for = "some"`, each listed network's `multicast_dns` flag. The
provider never refreshes that per-network flag, so the controller's effective
set is read back from the site setting as the `mdns_network_ids` output, and
the `mdns_reflection_scope` check warns when it differs from the declared list.
UniFi OS gateways store the per-network flag but reflect by the site setting.

## Switch ports

`switch_ports` manages ports one at a time through `unifi_device_port`. The
controller has no per-port endpoint: the provider reads the device, replaces
that port's entry in `port_overrides` and writes the device back, carrying
forward only the fields its schema does not expose. Two consequences:

- **Declare every field the live entry holds.** An exposed field left unset is
  dropped from the live port on the first apply — `native_network` unset means
  the port loses its native VLAN override. Adopt a port before changing it:
  `import { to = module.network.unifi_device_port.this["<key>"], id =
  "<device_mac>/<index>" }` plus `terraform plan -generate-config-out=ports.tf`
  prints the values the controller holds; copy them into `switch_ports` (ids
  back to `networks` keys), and the adoption plan must read "N to import, 0 to
  change" before it is applied. Flip a value only after that.
- **Every write provisions the whole device.** A one-port change is a short
  blip on every port of that switch; change one device per apply, with a path
  to the controller that does not run through the port being changed.

`stp_edge_state` and `tagged_networks` are managed only when set (the provider
keeps the port's current value otherwise); `op_mode` defaults to `switch` and
is written only when it differs. `egress_rate_limit` is written only when
declared, and then with `kbps` (64 or more) beside `enabled`: the controller
rejects a device write whose limit has no value, and the provider sends `0` for
an undeclared `kbps`. Removing an entry stops managing the port and
leaves it as it is. Never declare a port both here and in a
`unifi_device.port_override` block.

## Changing a client

Provider issue 428: every in-place UPDATE of a `unifi_client` fails with
`inconsistent result after apply: .last_ip`. Renaming a reservation or moving
its address is therefore a replace:

```bash
terraform apply -replace='module.network.unifi_client.this["hue"]'
```

The client is re-adopted by MAC (`allow_existing`), so the device is untouched;
only the controller-side object is recreated.

## Destroy protection

`unifi_network` and `unifi_firewall_zone` carry `lifecycle.prevent_destroy`.
`lifecycle` blocks take no variables, so this is fixed for every consumer rather
than an input.

- Destroying a **network** drops every client on that VLAN.
- Destroying a **zone** silently returns its networks to the default zone: the
  segmentation is gone, but everything still routes — the failure mode with no
  symptom.

Both are also what a renamed map key plans, which is the point: a rename is a
`moved {}` block. Removing one deliberately is two steps —
`terraform state rm 'module.network.unifi_network.this["<key>"]'` (the live
object is untouched), then delete the entry.

Nothing else is protected, deliberately: a removed **policy** fails closed, and
`unifi_setting` has no delete at all (destroy drops the state entry and changes
nothing on the controller).

## Apply is supervised

This module writes the gateway's own segmentation. A bad apply is not a failed
pipeline, it is a LAN you cannot reach the controller from — so `apply` is a
human-run, plan-reviewed step, and CI runs at most a read-only drift plan.

Back the controller up (`.unf` export) before the first apply of a change that
touches networks or zones.

Three things to read in the first plan specifically:

- **The `unifi_setting.site` `mgmt` and `usg` lines.** "Only the blocks declared
  here are written" is block granularity: those two blocks also carry SSH,
  ui.com remote access, SYN cookies, the ALG modules and every conntrack
  timeout. Undeclared attributes survive because they are Optional+Computed and
  the provider round-trips them, which is a property of the provider rather than
  a promise this module can make. Any of them moving to `null`/`false` in the
  plan is a real change — pin it as an input instead of approving it.
- **The IDS selection.** `ips_mode` is CREATE-TIME INTENT only. UniFi Network
  accepts the API write and keeps its own value, so the module
  `ignore_changes`es the block; otherwise every apply flaps the write, errors
  "inconsistent result", and silently disables an IPS the operator enabled in
  the console. It is asserted only on a site this module creates, so an adopted
  (imported) site never receives it at all. **Day-2 IPS mode is console-owned:
  set it in Settings → Security and treat the input as documentation of
  intent.** The signature categories and inspected networks are UI-owned too; on
  a console where IDS has never been enabled there may be neither, in which case
  detection-only mode inspects nothing. Confirm the selection in the console
  before treating a quiet week as evidence for promoting `ids` to `ips`.
- **`setting_preference` moving `auto` -> `manual` on a network.** Expected, and
  the one change here you want: every network this module writes is pinned to
  `manual`. Under the provider default `auto` the controller owns the DHCP DNS
  option, `domain_name` and `igmp_snooping`, and resets all three to its own
  defaults on every write — so a converged site is silently unconfigured by the
  next apply, which then fails with `Provider produced inconsistent result after
  apply`. A site adopting this module sees the change once, in place.

## Adopting existing objects

Everything below already exists on a controller that has ever been configured;
import it rather than letting Terraform create a duplicate.

```bash
# Networks and WLANs import by name; the by-id form reads nothing for them.
terraform import 'module.network.unifi_network.this["default"]' name=Default
terraform import 'module.network.unifi_network.this["iot"]' name=IoT
terraform import 'module.network.unifi_wlan.this["home"]' name=Home

# Zones import as <site>:<id>; policies and port forwards as the bare <id>.
terraform import 'module.network.unifi_firewall_zone.this["iot"]' default:bf505ec5-e948-4803-8ec6-8a50fe03b6d4
terraform import 'module.network.unifi_firewall_policy.this["home-to-iot"]' 7b7b2a05-e65b-4709-91ea-42f971b63426
terraform import 'module.network.unifi_port_forward.this["plex"]' 2ac7f25a-bc42-47d9-9d8d-3401a02d861b

# Clients import by MAC, and the MAC must contain colons.
terraform import 'module.network.unifi_client.this["hue"]' 00:17:88:7e:c7:a2

# The settings resource's id IS the site name.
terraform import module.network.unifi_setting.site default
```

Ids come from the controller's API (`rest/networkconf`, `rest/portforward`,
`rest/wlanconf` under `/proxy/network/api/s/<site>/`; `firewall/zone` and
`firewall-policies` under `/proxy/network/v2/api/site/<site>/`) or the object's
URL in the UI. Built-in zones are never imported.

A UniFi Network major upgrade can assign every object a new id (the 24-hex
ObjectIds became UUIDs with Network 11). A plan then fails with `Unexpected
Identity Change` on networks, port forwards and WLANs and plans every zone and
policy as a create. The controller is intact and the state is stale: `terraform
state rm` each resource the plan names and import it again with the forms above
until the plan reads "No changes". Never apply the create plan.

## Provider pin

`~> 0.65.0`, pinned to the minor as [../README.md](../README.md) describes. The
provider is a rewrite of `paultyng/unifi`, and its pre-1.0 minors move schemas:
0.60 nests every prefixed attribute group (`wpa3`, `dhcp_server.dns`,
`usg.upnp`, `mgmt.auto_upgrade`), and 0.64 reads an unset attribute from the
controller instead of planning a static default. A minor bump therefore lands
here and in each consumer's `.terraform.lock.hcl` together, with a live plan
that reads "No changes" before either merges.

## Tests

```bash
cd terraform/modules/unifi-network
terraform init -backend=false
terraform test
```

The `required_version` floor is the test harness's: [../README.md](../README.md).

`tests/validation.tftest.hcl` covers every variable validation and every
cross-map precondition, plus the derived attributes that have no other
guard: `matching_target` and `port_matching_type` on **both** endpoints, the
ALLOW-only `create_allow_respond`, the write-only passphrase and its version counter, the `mdns` scope and its derived network flags, the two `check` blocks (with the computed values mocked at plan time), the `switch_ports` key resolution and shape rules, `dhcp_server.dns.enabled` and the DHCP
start/stop pair, the pinned `setting_preference`, zone `network_ids`
membership, `l2_isolation`, the `no2ghz_oui`
inversion, the WPA3/PMF pairing with its `wpa3_mode` and `pmf_mode` overrides, the conditional `igmp_snooping` block and the
two conditional data reads (the built-in zones, and the client QoS rate a
gateway-only site must skip).
`terraform validate` evaluates no caller values, so it runs none of them; the
runs are plan-only against a `mock_provider`, so they need no controller and
create no state. CI runs the same command through `ci/validate/terraform.yml`
with `test: true`.

A new `validation` block or `precondition` needs a new `run` in the same change:
nothing else in the repo can execute one, and a mock plan is the only place a
derived attribute is observable before it reaches a controller.

The port-list and bare-IPv4 regexes are repeated in every validation that needs
them; [../README.md](../README.md) explains why. Edit every copy together.
