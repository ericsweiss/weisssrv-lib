variable "networks" {
  description = <<-EOT
    Networks (VLANs) keyed by a stable identity string. The key is the state
    address AND the name every other input references (`zones`, `policies`,
    `wlans`, `clients`, `site_settings.igmp_snooping_networks`), so renaming one
    is a `moved {}` block — the resource carries `prevent_destroy`, which
    refuses the destroy half of a rename.

    `subnet` is written in GATEWAY form: the host part is the gateway address,
    so `10.0.30.1/24` is the network 10.0.30.0/24 with the gateway on .1. A
    network-address form (`10.0.30.0/24`) is rejected below — the controller
    would take .0 as the gateway.

    The controller's built-in Default network is keyed `default`, and that key
    is the ONLY entry allowed to omit `vlan`; every other entry needs one. The
    key is part of the module's contract, not a convention — reserving it is
    what makes a single forgotten `vlan` visible, since one untagged network is
    otherwise indistinguishable from the built-in.

    `dhcp.dns_servers` drives `dhcp_server.dns.enabled`: a non-empty list turns
    the DHCP DNS option on, an empty list leaves clients on the gateway's own
    resolver. An empty list is the only way to express "no DHCP DNS": provider
    issue 429 means an explicit `[]` written to the controller never converges,
    so the module sends null instead.

    Omitting `dhcp` entirely writes no `dhcp_server` block at all: the network
    is served by a relay or by another server, and the controller keeps whatever
    it already has.

    `dhcp.leasetime` is a Go duration string. Write the normalized `24h0m0s`
    form: the controller reads that form back, and a shorthand such as `24h`
    can round-trip as a standing diff.

    `dhcp.start` and `dhcp.stop` must lie inside this network's own `subnet`,
    and the pool must not cover the gateway address: a lease handing out the
    gateway takes the router off the segment. Both are checked here.
  EOT
  type = map(object({
    name = string
    vlan = optional(number)
    # CIDR in gateway form (host part = gateway address).
    subnet = string
    # `guest` sticks only inside the controller's own Hotspot zone; a guest VLAN
    # in a custom zone is `corporate` plus policies. `vlan-only` is rejected
    # below, because `subnet` is required here (README).
    purpose         = optional(string, "corporate")
    domain_name     = optional(string)
    internet_access = optional(bool, true)
    # Per-network IGMP snooping. On Network 10.3+ the effective toggle is the
    # site-level `site_settings.igmp_snooping_networks` list; this one stays for
    # older controllers.
    igmp_snooping = optional(bool, false)
    dhcp = optional(object({
      enabled     = optional(bool, true)
      start       = string
      stop        = string
      dns_servers = optional(list(string), [])
      leasetime   = optional(string, "24h0m0s")
    }))
  }))

  validation {
    condition = alltrue([
      for key, n in var.networks :
      can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}/[0-9]{1,2}$", n.subnet)) && can(cidrhost(n.subnet, 0))
    ])
    error_message = "networks[*].subnet must be an IPv4 CIDR, e.g. \"10.0.30.1/24\"."
  }

  # `10.0.30.0/24` applies cleanly and hands every DHCP client .0 as its
  # gateway.
  validation {
    condition = alltrue([
      for key, n in var.networks :
      can(cidrhost(n.subnet, 0)) ? split("/", n.subnet)[0] != cidrhost(n.subnet, 0) : true
    ])
    error_message = "networks[*].subnet must be in GATEWAY form — the host part is the gateway address, so write \"10.0.30.1/24\", not the network address \"10.0.30.0/24\"."
  }

  validation {
    condition = alltrue([
      for key, n in var.networks :
      n.vlan == null ? true : (n.vlan >= 1 && n.vlan <= 4094)
    ])
    error_message = "networks[*].vlan must be 1-4094 (omit it only for the controller's built-in Default network)."
  }

  # The vlan-uniqueness rule below skips nulls, so only the reserved `default`
  # key may omit `vlan`.
  validation {
    condition = alltrue([
      for key, n in var.networks : n.vlan != null || key == "default"
    ])
    error_message = "Only the `networks[\"default\"]` entry may omit `vlan` — that key is the controller's built-in Default network. Any other untagged entry shares the management network's wire instead of getting a segment of its own."
  }

  validation {
    condition = alltrue([
      for key, n in var.networks :
      contains(["corporate", "guest"], n.purpose)
    ])
    error_message = "networks[*].purpose must be corporate or guest. The provider's third value, vlan-only, is not modelled here: it is the shape with NO gateway (`third_party_gateway`), while this module makes `subnet` required and validates it in gateway form. Use corporate for a guest VLAN that lives in a custom firewall zone — the controller rewrites `guest` to `corporate` outside its own Hotspot zone and the apply then fails."
  }

  # The map key is the resource address, so nothing else objects to two entries
  # sharing a vlan id, a name or a range: the collision surfaces as a controller
  # error partway through the apply.
  validation {
    condition     = length([for n in var.networks : n.vlan if n.vlan != null]) == length(distinct([for n in var.networks : n.vlan if n.vlan != null]))
    error_message = "networks[*].vlan must be unique — two networks on one VLAN id is a controller error partway through the apply."
  }

  validation {
    condition     = length(var.networks) == length(distinct([for n in var.networks : n.name]))
    error_message = "networks[*].name must be unique — the name is what the controller UI and every `name=` import resolve against."
  }

  # CIDRs are disjoint or nested, so masking both to the SHORTER prefix is an
  # exact overlap test. An entry that failed the shape check above is skipped,
  # and the `j > i` arm compares each pair once.
  validation {
    condition = length(flatten([
      for i, a in values(var.networks) : [
        for j, b in values(var.networks) : "${a.name}/${b.name}"
        if j > i
        && can(cidrhost(a.subnet, 0))
        && can(cidrhost(b.subnet, 0))
        && cidrhost("${cidrhost(a.subnet, 0)}/${min(tonumber(split("/", a.subnet)[1]), tonumber(split("/", b.subnet)[1]))}", 0)
        == cidrhost("${cidrhost(b.subnet, 0)}/${min(tonumber(split("/", a.subnet)[1]), tonumber(split("/", b.subnet)[1]))}", 0)
      ]
    ])) == 0
    error_message = "networks[*].subnet must not overlap another entry's — two networks sharing addresses apply cleanly and then route each other's traffic, and an exact duplicate is a controller error partway through the apply."
  }

  validation {
    condition = alltrue([
      for key, n in var.networks :
      n.dhcp == null ? true : length(n.dhcp.dns_servers) <= 4
    ])
    error_message = "networks[*].dhcp.dns_servers takes at most 4 addresses (controller limit)."
  }

  # Regex fixes the shape, cidrhost the range: "10.0.30.999" is four octets and
  # not an address.
  validation {
    condition = alltrue(flatten([
      for key, n in var.networks : n.dhcp == null ? [true] : [
        for address in concat([n.dhcp.start, n.dhcp.stop], n.dhcp.dns_servers) :
        can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}$", address)) && can(cidrhost("${address}/32", 0))
      ]
    ]))
    error_message = "networks[*].dhcp start, stop and dns_servers must be bare IPv4 addresses with every octet in 0-255 — \"10.0.30.999\" has the right shape and is not an address."
  }

  # Ordering, as on the policy and port-forward ranges below. A pair that failed
  # the shape check above is skipped so `tonumber` is never reached.
  validation {
    condition = alltrue([
      for key, n in var.networks : n.dhcp == null ? true : (
        !alltrue([
          for address in [n.dhcp.start, n.dhcp.stop] :
          can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}$", address)) && can(cidrhost("${address}/32", 0))
          ]) ? true : (
          sum([for i, octet in split(".", n.dhcp.start) : tonumber(octet) * pow(256, 3 - i)])
          <= sum([for i, octet in split(".", n.dhcp.stop) : tonumber(octet) * pow(256, 3 - i)])
        )
      )
    ])
    error_message = "networks[*].dhcp.start must not be above .stop — a descending pool serves no leases."
  }

  # cidrhost masks an address to the prefix, so an address is inside a subnet
  # exactly when both mask to one network address. Entries that failed a shape
  # check above are skipped.
  validation {
    condition = alltrue(flatten([
      for key, n in var.networks : n.dhcp == null || !can(cidrhost(n.subnet, 0)) ? [true] : [
        for address in [n.dhcp.start, n.dhcp.stop] :
        !can(cidrhost("${address}/32", 0)) ? true : (
          cidrhost("${address}/${split("/", n.subnet)[1]}", 0) == cidrhost(n.subnet, 0)
        )
      ]
    ]))
    error_message = "networks[*].dhcp.start and .stop must lie inside that network's own `subnet` — the controller serves no lease from a pool outside the segment."
  }

  # The gateway is the host part of `subnet`. Inside the pool it goes out as a
  # lease and the segment loses its router.
  validation {
    condition = alltrue([
      for key, n in var.networks : n.dhcp == null ? true : (
        !alltrue([
          for address in [n.dhcp.start, n.dhcp.stop, split("/", n.subnet)[0]] :
          can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}$", address)) && can(cidrhost("${address}/32", 0))
          ]) ? true : (
          sum([for i, octet in split(".", split("/", n.subnet)[0]) : tonumber(octet) * pow(256, 3 - i)])
          < sum([for i, octet in split(".", n.dhcp.start) : tonumber(octet) * pow(256, 3 - i)])
          ||
          sum([for i, octet in split(".", split("/", n.subnet)[0]) : tonumber(octet) * pow(256, 3 - i)])
          > sum([for i, octet in split(".", n.dhcp.stop) : tonumber(octet) * pow(256, 3 - i)])
        )
      )
    ])
    error_message = "networks[*].dhcp must not cover the gateway address — the host part of `subnet` is the gateway, and a pool spanning it hands the router's address to a client."
  }

  # Shape only: shorthand such as "24h" is legal but can drift (description).
  validation {
    condition = alltrue([
      for key, n in var.networks :
      n.dhcp == null ? true : (
        n.dhcp.leasetime != "" && can(regex("^([0-9]+h)?([0-9]+m)?([0-9]+s)?$", n.dhcp.leasetime))
      )
    ])
    error_message = "networks[*].dhcp.leasetime must be a Go duration string (\"24h0m0s\", \"24h\", \"86400s\")."
  }
}

variable "reserved_cidrs" {
  description = <<-EOT
    Ranges outside this controller's own networks that no managed network may
    overlap: the k3s pod and service CIDRs, and any neighbouring site's range.
    A VLAN overlapping one of them applies cleanly and then routes cluster
    traffic onto the wrong wire. The LAN is itself a `networks` entry, so the
    overlap rule on that variable already covers it.

    Checked on `unifi_network`, not here, because a variable validation cannot
    read another variable at this module's Terraform floor. Entries may be
    written in any form — they are compared as network addresses.
  EOT
  type        = list(string)
  default     = []

  validation {
    condition = alltrue([
      for cidr in var.reserved_cidrs :
      can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}/[0-9]{1,2}$", cidr)) && can(cidrhost(cidr, 0))
    ])
    error_message = "reserved_cidrs entries must be IPv4 CIDRs, e.g. \"10.42.0.0/16\"."
  }
}

variable "zones" {
  description = <<-EOT
    Custom firewall zones, keyed by the zone's DISPLAY NAME on the controller
    (the key is the state address and the name shown in the UI). Each value
    lists `networks` keys.

    Zone-per-network is the intended shape: inter-zone traffic is denied by
    default, so every allowance is an explicit `policies` entry and nothing is
    load-bearing on rule order.

    The key may not be a name the controller reserves for a built-in zone
    (`Internal`, `External`, `Gateway`, `Hotspot`, `Vpn`, `Dmz`, plus whatever
    `builtin_zone_names` declares), and every member network must be
    `corporate`: a `guest`-purpose network outside the controller's own Hotspot
    zone is rewritten to `corporate` and fails the apply. Both are checked on
    the resource, not here, because a variable validation cannot read another
    variable at this module's Terraform floor.

    Membership is a FULL REPLACEMENT on every update — the provider sends the
    whole `network_ids` list, and an unset list goes out empty — and it is the
    only place this module sets a network's zone: `unifi_network.firewall_zone_id`
    competes with the zone's own list for the same controller field, so the
    module leaves it unset. Whether the controller also removes that network
    from `Internal` is controller behaviour the provider neither performs nor
    detects; the `custom_zones_left_internal` check reads Internal back and
    warns when a member is still listed there (README).
  EOT
  type = map(object({
    networks = list(string)
  }))
  default = {}

  # Two zones claiming one network never converge: each apply sends its own full
  # membership list, so whichever runs last wins and the loser reports drift on
  # every plan afterwards.
  validation {
    condition     = length(flatten([for z in var.zones : z.networks])) == length(distinct(flatten([for z in var.zones : z.networks])))
    error_message = "Each `networks` key may appear in at most one `zones` entry — membership is a full replacement on every apply, so a network claimed by two zones flips between them and policy evaluation is ambiguous."
  }

  # An empty custom zone applies cleanly and segments nothing — policies naming
  # it look like enforcement while matching no traffic.
  validation {
    condition     = alltrue([for z in var.zones : length(z.networks) > 0])
    error_message = "Every `zones` entry must list at least one `networks` key — an empty custom zone applies successfully but segments nothing."
  }
}

variable "builtin_zone_names" {
  description = <<-EOT
    Controller built-in zones to REFERENCE (never manage), keyed by the short
    name `policies[*].source.zone` / `.destination.zone` uses -> the zone's
    display name on the controller.

    They are read through `data.unifi_firewall_zone` and never managed: a
    managed built-in would fight the controller over its membership list.

    Display names are controller- and locale-dependent (`Internal`, `External`,
    `Gateway`, `Hotspot`, `Vpn`, `Dmz` on a UniFi OS 10.x console). Confirm them
    against the live controller before the first apply — a wrong name fails the
    data read with a lookup error, not a policy error.

    Only the entries a `policies` endpoint actually names are read, so an
    unreferenced default whose display name is wrong on this controller costs
    nothing: adding a key here is free until a policy uses it.
  EOT
  type        = map(string)
  default     = { internal = "Internal", external = "External", gateway = "Gateway" }
}

variable "policies" {
  description = <<-EOT
    Zone-based firewall policies. `name` is the state address, so it must be
    unique and renaming one replaces the policy.

    ORDER IS NOT MANAGED. `unifi_firewall_policy.index` is read-only
    and the controller appends each new policy to the end of its zone-pair, so
    a rule that has to precede another is a UI step (README "What this module
    cannot manage"). The zone-per-network model keeps that from mattering: the
    entries here are allowances against a default deny, not a first-match list.

    `source.zone` / `destination.zone` name a `zones` key or a
    `builtin_zone_names` key — one namespace, resolved together.

    Set at most one of `ips` (literal addresses/CIDRs) or `networks`
    (`networks` keys) per endpoint; neither means any host in that zone. `port`
    is a string so lists and ranges work: "53", "80,443", "32410-32414", and it
    needs a port-bearing `protocol` (validated below).

    `create_allow_respond` writes the matching established/related return rule
    and defaults on, which is what an ALLOW almost always wants. It is honoured
    for `action = "ALLOW"` only: a BLOCK or REJECT always writes false, because
    the companion rule the controller would create is an ALLOW that Terraform
    never holds in state, never reports as drift, and that outlives the deny it
    was attached to. The controller also REJECTS it for `icmp`/`icmpv6`, so an
    `ALLOW` on those protocols must set it false (validated below) and pair
    with an explicit reverse policy. That validation is scoped to `ALLOW` for
    the same reason the derivation is: on a BLOCK or REJECT the attribute never
    reaches the controller, so an icmp deny left at the default is accepted and
    writes false.
  EOT
  type = list(object({
    name     = string
    action   = optional(string, "ALLOW")
    protocol = optional(string, "all")
    source = object({
      zone     = string
      ips      = optional(list(string))
      networks = optional(list(string))
      port     = optional(string)
    })
    destination = object({
      zone     = string
      ips      = optional(list(string))
      networks = optional(list(string))
      port     = optional(string)
    })
    create_allow_respond = optional(bool, true)
    logging              = optional(bool, false)
  }))
  default = []

  # for_each keys on `name`: a duplicate would silently drop a policy instead of
  # failing.
  validation {
    condition     = length(var.policies) == length(distinct([for p in var.policies : p.name]))
    error_message = "policies[*].name must be unique — the name is the resource key."
  }

  validation {
    condition = alltrue([
      for p in var.policies : contains(["ALLOW", "BLOCK", "REJECT"], p.action)
    ])
    error_message = "policies[*].action must be ALLOW, BLOCK or REJECT (upper case)."
  }

  validation {
    condition = alltrue([
      for p in var.policies :
      contains(["all", "tcp", "udp", "tcp_udp", "icmp", "icmpv6"], p.protocol)
    ])
    error_message = "policies[*].protocol must be one of all, tcp, udp, tcp_udp, icmp, icmpv6."
  }

  # FirewallPolicyCreateRespondTrafficPolicyNotAllowed, an apply-time 400.
  # Scoped to ALLOW because main.tf derives the attribute to false elsewhere.
  validation {
    condition = alltrue([
      for p in var.policies :
      contains(["icmp", "icmpv6"], p.protocol) && p.action == "ALLOW" ? !p.create_allow_respond : true
    ])
    error_message = "policies[*].create_allow_respond must be false for an ALLOW on protocol icmp/icmpv6 — the controller rejects the auto-created return rule. Write an explicit reverse policy instead."
  }

  # `matching_target` derives from which list is non-null, not from what is in
  # it, so an empty list stores a rule matching no host. Omitting both keys is
  # how "any host in that zone" is written.
  validation {
    condition = alltrue(flatten([
      for p in var.policies : [
        for endpoint in [p.source, p.destination] : (
          (endpoint.ips == null || endpoint.networks == null)
          && (endpoint.ips == null ? true : length(endpoint.ips) > 0)
          && (endpoint.networks == null ? true : length(endpoint.networks) > 0)
        )
      ]
    ]))
    error_message = "policies[*].source/destination may set one non-empty `ips` or `networks` list, not both — the provider derives one matching_target from whichever list is populated, so an empty one matches nothing and omitting both is how `any host in that zone` is written."
  }

  # A port on `all`/`icmp` has nothing to match: the controller either 400s the
  # apply or stores the policy with the port dropped, which is a rule far wider
  # than the one that was written.
  validation {
    condition = alltrue(flatten([
      for p in var.policies : [
        for endpoint in [p.source, p.destination] :
        endpoint.port == null ? true : contains(["tcp", "udp", "tcp_udp"], p.protocol)
      ]
    ]))
    error_message = "policies[*].source/destination.port requires protocol tcp, udp or tcp_udp — port matching is meaningless on `all`, `icmp` and `icmpv6`, and the controller drops the port rather than the rule."
  }

  # Same shapes port_forwards already validates: a typo here is an opaque
  # controller 400 during a supervised apply, after earlier policies landed.
  validation {
    condition = alltrue(flatten([
      for p in var.policies : [
        for endpoint in [p.source, p.destination] :
        endpoint.port == null ? true : can(regex("^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$", endpoint.port))
      ]
    ]))
    error_message = "policies[*].source/destination.port must be a port, a range (\"32410-32414\") or a comma-separated list."
  }

  # Bounds and ordering; a value that failed the shape check above is skipped so
  # `tonumber` is never reached and the shape message stands alone.
  validation {
    condition = alltrue(flatten([
      for p in var.policies : [
        for endpoint in [p.source, p.destination] :
        endpoint.port == null || !can(regex("^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$", endpoint.port)) ? true : alltrue([
          for segment in split(",", endpoint.port) : (
            alltrue([for bound in split("-", segment) : tonumber(bound) >= 1 && tonumber(bound) <= 65535])
            && (length(split("-", segment)) == 1 || tonumber(split("-", segment)[0]) <= tonumber(split("-", segment)[1]))
          )
        ])
      ]
    ]))
    error_message = "policies[*].source/destination.port must use ports in 1-65535, and a range must ascend — \"0\", \"70000\" and \"443-80\" all parse as a port list and match nothing on the controller."
  }

  validation {
    condition = alltrue(flatten([
      for p in var.policies : [
        for endpoint in [p.source, p.destination] :
        endpoint.ips == null ? [true] : [
          for address in endpoint.ips :
          can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}(/[0-9]{1,2})?$", address)) && can(cidrhost(strcontains(address, "/") ? address : "${address}/32", 0))
        ]
      ]
    ]))
    error_message = "policies[*].source/destination.ips must be bare IPv4 addresses or IPv4 CIDRs."
  }
}

variable "wlans" {
  description = <<-EOT
    WLANs keyed by identity string. The whole variable is sensitive because it
    carries `passphrase`; only the passphrase keeps that mark inside the module,
    so plans still show the SSIDs. The passphrase reaches the controller as the
    write-only `passphrase_wo`, so no PSK is ever written to Terraform state:
    it is sent on create and whenever `passphrase_version` moves. Rotating a key
    is therefore two edits in one change: the secret-store value and this
    counter (README "Rotating a WLAN passphrase"). A key changed in the console
    is invisible to the plan.

    Every WLAN here is WPA-PSK: `security = "wpapsk"` is fixed, because the
    module has no RADIUS inputs.

    `bands` decides who owns the band set. Left unset (the default, null) the
    attribute is never written, so the CONSOLE owns it and a band enabled in
    the UI survives every apply. Set to a list it is terraform-owned and
    re-asserted on every apply, reverting a UI change. `6g` is allowed in that
    list but untested here against the provider's fix for issue 406, so a 6 GHz
    SSID leaves `bands` unset and is toggled in the UI.

    `wpa3 = true` is WPA2/WPA3 transition mode with PMF optional. `false` is
    plain WPA2 with PMF disabled — what ESP32/Kasa-class gear needs.
    `wpa3_mode` refines `wpa3 = true`: "transition" keeps the WPA2 fallback,
    "only" drops it and defaults PMF to "required", the only value it accepts.
    `pmf_mode` ("disabled", "optional", "required") overrides the PMF default,
    except that WPA3 never takes "disabled". Both unset (null) keep the mapping
    above, so an existing entry plans unchanged.

    `allow_2ghz_high_perf = true` clears UniFi's "connect high-performance
    clients to 5 GHz only" (`no2ghz_oui`), i.e. it stops the AP steering capable
    clients off 2.4 GHz. It defaults FALSE, which is the controller's own
    default; set it true on an IoT SSID.
  EOT
  type = map(object({
    ssid    = string
    network = string
    # Optional in the TYPE only, so a later non-PSK `security` input is an
    # additive change; the validation below still requires it.
    passphrase = optional(string)
    # Bumped together with the secret-store value to re-send the passphrase.
    passphrase_version = optional(number, 1)
    wpa3               = optional(bool, true)
    # No defaults: null derives both from `wpa3` (main.tf).
    wpa3_mode = optional(string)
    pmf_mode  = optional(string)
    # Client isolation: guests can reach the gateway and the internet, not each
    # other.
    l2_isolation         = optional(bool, false)
    allow_2ghz_high_perf = optional(bool, false)
    hide                 = optional(bool, false)
    # No default: an unset `bands` must stay null, which is what leaves the
    # attribute unwritten and the band set with the console.
    bands = optional(list(string))
  }))
  default   = {}
  sensitive = true

  # No value from the map reaches the message: error_message is rendered even
  # for a sensitive variable.
  validation {
    condition = alltrue([
      for key, w in var.wlans :
      w.passphrase == null ? false : can(regex("^[\\x20-\\x7e]{8,63}$", w.passphrase))
    ])
    error_message = "wlans[*].passphrase is required and must be 8-63 printable ASCII characters, which is the WPA-PSK rule (a smart quote or an accented letter pasted from a password manager is not one). A secret-store field that was renamed resolves to an empty string, and a sensitive value's diff hides it — the apply would silently reset the SSID's key."
  }

  validation {
    condition = alltrue([
      for key, w in var.wlans : w.passphrase_version >= 1 && w.passphrase_version == floor(w.passphrase_version)
    ])
    error_message = "wlans[*].passphrase_version must be a whole number of 1 or more — it is the counter that re-sends the passphrase, so it only ever moves up."
  }

  # Same rule as above: the message names the field, never a value.
  validation {
    condition = alltrue([
      for key, w in var.wlans : length(w.bands) > 0 && alltrue([
        for band in w.bands : contains(["2g", "5g", "6g"], band)
      ])
      if w.bands != null
    ])
    error_message = "wlans[*].bands, when set, must be a non-empty list drawn from \"2g\", \"5g\" and \"6g\". Omit it to leave the band set to the console — an empty list is not that, it is a WLAN on no band at all."
  }

  validation {
    condition = alltrue([
      for key, w in var.wlans : w.wpa3_mode == null || contains(["transition", "only"], w.wpa3_mode)
    ])
    error_message = "wlans[*].wpa3_mode, when set, must be \"transition\" or \"only\"."
  }

  validation {
    condition = alltrue([
      for key, w in var.wlans : w.pmf_mode == null || contains(["disabled", "optional", "required"], w.pmf_mode)
    ])
    error_message = "wlans[*].pmf_mode, when set, must be \"disabled\", \"optional\" or \"required\"."
  }

  validation {
    condition     = alltrue([for key, w in var.wlans : w.wpa3 || w.wpa3_mode == null])
    error_message = "wlans[*].wpa3_mode needs wpa3 = true: a WPA2-only WLAN has no WPA3 mode."
  }

  # WPA3-SAE requires management-frame protection, and without the WPA2
  # fallback nothing may join with it off.
  validation {
    condition = alltrue([
      for key, w in var.wlans :
      !w.wpa3 || (w.pmf_mode != "disabled" && (w.wpa3_mode != "only" || w.pmf_mode == null || w.pmf_mode == "required"))
    ])
    error_message = "Under wpa3 = true, wlans[*].pmf_mode cannot be \"disabled\", and wpa3_mode = \"only\" takes pmf_mode \"required\" (its default when unset)."
  }
}

variable "qos_rate_name" {
  description = <<-EOT
    Name of the client QoS rate (the controller's user group) every WLAN is
    assigned to. `unifi_wlan.user_group_id` is Required with no default, and it is read
    from this name through `data.unifi_client_qos_rate`; "Default" is the stock
    controller name.

    The lookup runs only when `wlans` is non-empty. The stock name is
    controller- and locale-dependent, so a gateway-only site would otherwise
    fail every plan on a rate it never assigns to anything.
  EOT
  type        = string
  default     = "Default"
}

variable "clients" {
  description = <<-EOT
    Fixed-IP client reservations keyed by identity string. A client exists on
    the controller as soon as it is seen on the wire, so an entry here ADOPTS
    the existing client (`allow_existing`) rather than creating one.

    `fixed_ip` needs the `network` it belongs to (validated below). It must lie
    inside that network's SUBNET and OUTSIDE its `dhcp` pool, both checked on
    `unifi_client`: a reservation inside the pool races the dynamic leases the
    controller hands out of the same range.

    Provider issue 428: an in-place UPDATE of a client fails with "inconsistent
    result after apply: .last_ip". Change a name or an address with
    `terraform apply -replace='module.<name>.unifi_client.this["<key>"]'`.
  EOT
  type = map(object({
    mac      = string
    name     = string
    fixed_ip = optional(string)
    network  = optional(string)
    note     = optional(string, "Managed by Terraform")
  }))
  default = {}

  # Colon form only: the provider accepts dashes in config but REFUSES a
  # dash-separated MAC on import, and import is how an existing reservation is
  # adopted.
  validation {
    condition = alltrue([
      for key, c in var.clients :
      can(regex("^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", c.mac))
    ])
    error_message = "clients[*].mac must be a colon-separated MAC (aa:bb:cc:dd:ee:ff) — `terraform import unifi_client` rejects any other separator."
  }

  # Shape then range, as on the DHCP bounds above: a reservation that is four
  # dotted octets but not an address is a controller error during the apply.
  validation {
    condition = alltrue([
      for key, c in var.clients :
      c.fixed_ip == null ? true : (
        can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}$", c.fixed_ip)) && can(cidrhost("${c.fixed_ip}/32", 0))
      )
    ])
    error_message = "clients[*].fixed_ip must be a bare IPv4 address with every octet in 0-255."
  }

  validation {
    condition = alltrue([
      for key, c in var.clients : c.fixed_ip == null || c.network != null
    ])
    error_message = "clients[*].fixed_ip requires `network` — the controller needs the network the reservation belongs to, and one whose address does not lie inside that network's subnet is never served."
  }

  # The MAC is the controller-side identity: two entries with one MAC are two
  # Terraform resources fighting over one object (and MACs compare
  # case-insensitively there).
  validation {
    condition     = length(var.clients) == length(distinct([for c in var.clients : lower(c.mac)]))
    error_message = "clients[*].mac must be unique ignoring case — two entries for one MAC would make multiple Terraform resources manage the same controller object."
  }

  # One address, one client — a duplicated reservation inside a network is an
  # address conflict the controller happily configures.
  validation {
    condition = (
      length([for c in var.clients : c if c.fixed_ip != null])
      == length(distinct([
        # A null network keys as ""; the fixed_ip-requires-network rule reports it.
        for c in var.clients : "${c.network == null ? "" : c.network}:${c.fixed_ip}" if c.fixed_ip != null
      ]))
    )
    error_message = "clients[*].fixed_ip must be unique within each network — duplicate reservations assign one address to multiple clients."
  }
}

variable "port_forwards" {
  description = <<-EOT
    WAN port forwards keyed by identity string, which is also the forward's name
    in the UI. Ports are strings, so ranges and lists work ("32400",
    "32410-32414").

    `wan_interface` picks the WAN a forward lands on (`wan`, `wan2` or `both`)
    and defaults to the primary. Every forward accepts any source address:
    source restriction belongs in the firewall policies (and in the host's own
    firewall), not in a per-forward allowlist that nothing else can see.

    `logging` (default false) toggles the UniFi gateway's per-forward hit
    logging; enable it where the WAN-side connection log is wanted.
  EOT
  type = map(object({
    protocol      = optional(string, "tcp")
    wan_interface = optional(string, "wan")
    wan_port      = string
    ip            = string
    port          = string
    logging       = optional(bool, false)
  }))
  default = {}

  validation {
    condition = alltrue([
      for key, f in var.port_forwards : contains(["tcp", "udp", "tcp_udp"], f.protocol)
    ])
    error_message = "port_forwards[*].protocol must be tcp, udp or tcp_udp."
  }

  validation {
    condition = alltrue([
      for key, f in var.port_forwards : contains(["wan", "wan2", "both"], f.wan_interface)
    ])
    error_message = "port_forwards[*].wan_interface must be wan, wan2 or both — those are the interface names the provider accepts."
  }

  # Shape then range, as on the DHCP bounds and the client reservations: a
  # forward whose target is not an address is a WAN port that answers nothing.
  validation {
    condition = alltrue([
      for key, f in var.port_forwards :
      can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}$", f.ip)) && can(cidrhost("${f.ip}/32", 0))
    ])
    error_message = "port_forwards[*].ip must be a bare IPv4 address with every octet in 0-255 (the LAN target)."
  }

  validation {
    condition = alltrue(flatten([
      for key, f in var.port_forwards : [
        for port in [f.wan_port, f.port] : can(regex("^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$", port))
      ]
    ]))
    error_message = "port_forwards[*].wan_port and .port must be a port, a range (\"32410-32414\") or a comma-separated list."
  }

  # Bounds and ordering, exactly as on the policy ports above: a forward on port
  # 0 or 70000 is a WAN rule the gateway can never match, and a descending range
  # forwards nothing at all.
  validation {
    condition = alltrue(flatten([
      for key, f in var.port_forwards : [
        for port in [f.wan_port, f.port] :
        !can(regex("^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$", port)) ? true : alltrue([
          for segment in split(",", port) : (
            alltrue([for bound in split("-", segment) : tonumber(bound) >= 1 && tonumber(bound) <= 65535])
            && (length(split("-", segment)) == 1 || tonumber(split("-", segment)[0]) <= tonumber(split("-", segment)[1]))
          )
        ])
      ]
    ]))
    error_message = "port_forwards[*].wan_port and .port must use ports in 1-65535, and a range must ascend (\"32410-32414\", not \"32414-32410\")."
  }
}

variable "site_settings" {
  description = <<-EOT
    Site-wide controller settings. `unifi_setting` reads and writes ONLY the
    blocks declared here; every other setting on the site is left alone, and
    destroy is a state-only no-op (settings cannot be deleted, only reset).
    That is BLOCK granularity, not attribute granularity — the `mgmt` and `usg`
    blocks carry far more than the toggles below, and what keeps the rest intact
    is each attribute being Optional+Computed in the provider (main.tf).

    The defaults are the hardened posture. No unattended firmware upgrades: a
    gateway that reboots itself takes the whole site with it. No "network
    optimization", which re-enables features the controller deems beneficial.
    UPnP and NAT-PMP off: port forwards are declared, not requested by whatever
    is on the LAN. IDS in detection-only mode, as create-time intent only.

    `ips_mode` is CREATE-TIME INTENT only: the resource `ignore_changes`es the
    whole `ips` block, because UniFi Network accepts the API write and then
    keeps its own value. It is asserted only on a site this module CREATES, so
    an adopted (imported) site never receives it, and changing it after the
    first apply plans nothing. Set day-2 IPS mode in the console (README,
    "Apply is supervised").

    `igmp_snooping_networks` lists `networks` keys; a non-empty list enables
    site IGMP snooping for exactly those networks. On Network 10.3+ this
    site-level setting — not `networks[*].igmp_snooping` — is the effective one.
    The EMPTY default leaves the toggle unmanaged: the `igmp_snooping` block is
    not written at all, so adopting this module never turns off snooping that
    was configured in the UI. Emptying the list again stops managing the toggle
    rather than disabling it — reset it in the console.

    `mdns` is the site's mDNS reflector. Unset (the default) leaves it to the
    console. Set, `enabled_for` is `all`, `some` or `none`; with `some`,
    `networks` lists the `networks` keys reflected between, and the module
    writes each network's `multicast_dns` flag from that list. `mode` is which
    services are reflected (`all`, `auto`, or `custom` with
    `predefined_services` codes). The controller's effective set is read back
    as the `mdns_network_ids` output and checked by `mdns_reflection_scope`,
    because the provider never refreshes a network's own flag (README "mDNS
    reflection").
  EOT
  type = object({
    auto_upgrade           = optional(bool, false)
    network_optimization   = optional(bool, false)
    upnp                   = optional(bool, false)
    igmp_snooping_networks = optional(list(string), [])
    ips_mode               = optional(string, "ids")
    mdns = optional(object({
      enabled_for         = string
      mode                = optional(string, "all")
      predefined_services = optional(list(string))
      networks            = optional(list(string), [])
    }))
  })
  default = {}

  validation {
    condition     = var.site_settings.mdns == null ? true : contains(["all", "some", "none"], var.site_settings.mdns.enabled_for)
    error_message = "site_settings.mdns.enabled_for must be all, some or none."
  }

  validation {
    condition     = var.site_settings.mdns == null ? true : contains(["all", "auto", "custom"], var.site_settings.mdns.mode)
    error_message = "site_settings.mdns.mode must be all, auto or custom."
  }

  # `some` reflects between the listed networks and nothing else, so the list
  # and the mode have to agree.
  validation {
    condition     = var.site_settings.mdns == null ? true : (var.site_settings.mdns.enabled_for == "some") == (length(var.site_settings.mdns.networks) > 0)
    error_message = "site_settings.mdns.networks must be non-empty exactly when enabled_for is some — the list is what `some` reflects between."
  }

  validation {
    condition     = var.site_settings.mdns == null ? true : (var.site_settings.mdns.predefined_services == null ? true : var.site_settings.mdns.mode == "custom")
    error_message = "site_settings.mdns.predefined_services applies only with mode = custom."
  }

  validation {
    condition     = contains(["ids", "ips", "ipsInline", "disabled"], var.site_settings.ips_mode)
    error_message = "site_settings.ips_mode must be ids, ips, ipsInline or disabled (note the camel case on ipsInline)."
  }
}

variable "switch_ports" {
  description = <<-EOT
    Switch and gateway ports managed one at a time (`unifi_device_port`), keyed
    by identity string. `device_mac` (colon form) and `index` (1-based) name the
    port; everything else is the port's override entry.

    DECLARE EVERY FIELD THE LIVE ENTRY HOLDS. The provider replaces the port's
    whole override entry on every write and carries forward only the fields its
    schema does not expose, so an exposed field left unset here is dropped from
    the live port on the first apply. Adopt a port by importing it
    (`<device_mac>/<index>`) and copying the values `terraform plan
    -generate-config-out` reads back, then flip what should change. Every write
    re-provisions the whole device, so a port change is a short blip on every
    port of that switch (README "Switch ports").

    Network references are `networks` keys: `native_network`, `voice_network`,
    `tagged_networks`, `excluded_networks` (with `tagged_vlan_mgmt = "custom"`)
    and `multicast_router_networks`. The nested groups default to the empty
    object the controller reads back for a port that has none configured.
  EOT
  type = map(object({
    device_mac                = string
    index                     = number
    name                      = optional(string)
    forward                   = optional(string)
    native_network            = optional(string)
    tagged_vlan_mgmt          = optional(string)
    tagged_networks           = optional(list(string))
    excluded_networks         = optional(list(string))
    voice_network             = optional(string)
    multicast_router_networks = optional(list(string))
    port_profile_id           = optional(string)
    setting_preference        = optional(string)
    op_mode                   = optional(string, "switch")
    poe_mode                  = optional(string)
    speed                     = optional(number)
    fec_mode                  = optional(string)
    autoneg                   = optional(bool)
    full_duplex               = optional(bool)
    flow_control_enabled      = optional(bool)
    isolation                 = optional(bool)
    port_keepalive_enabled    = optional(bool)
    stp_port_mode             = optional(bool)
    stp_edge_state            = optional(string)
    aggregate_members         = optional(list(number))
    mirror_port_idx           = optional(number)
    dot1x = optional(object({
      ctrl         = optional(string)
      idle_timeout = optional(string)
    }), {})
    egress_rate_limit = optional(object({
      enabled = optional(bool)
      kbps    = optional(number)
    }))
    lldpmed = optional(object({
      enabled        = optional(bool)
      notify_enabled = optional(bool)
    }), {})
    port_security = optional(object({
      enabled     = optional(bool)
      mac_address = optional(list(string))
    }), {})
    stormctrl = optional(object({
      type = optional(string)
      bcast = optional(object({
        enabled = optional(bool)
        level   = optional(number)
        rate    = optional(number)
      }), {})
      mcast = optional(object({
        enabled = optional(bool)
        level   = optional(number)
        rate    = optional(number)
      }), {})
      ucast = optional(object({
        enabled = optional(bool)
        level   = optional(number)
        rate    = optional(number)
      }), {})
    }), {})
    priority_queue1_level = optional(number)
    priority_queue2_level = optional(number)
    priority_queue3_level = optional(number)
    priority_queue4_level = optional(number)
  }))
  default = {}

  # Colon form only, as on clients: the import id is `<device_mac>/<index>`.
  validation {
    condition = alltrue([
      for key, p in var.switch_ports : can(regex("^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", p.device_mac))
    ])
    error_message = "switch_ports[*].device_mac must be a colon-separated MAC (aa:bb:cc:dd:ee:ff) — it is half of the port's import id."
  }

  validation {
    condition     = alltrue([for key, p in var.switch_ports : p.index >= 1 && p.index == floor(p.index)])
    error_message = "switch_ports[*].index must be a whole number of 1 or more — the controller numbers ports from 1."
  }

  # One port, one entry: two entries for one port are two resources rewriting
  # the same override.
  validation {
    condition     = length(var.switch_ports) == length(distinct([for p in var.switch_ports : "${lower(p.device_mac)}/${p.index}"]))
    error_message = "switch_ports must not name one device port twice (device_mac/index, MAC compared ignoring case)."
  }

  validation {
    condition     = alltrue([for key, p in var.switch_ports : p.forward == null ? true : contains(["all", "native", "customize", "disabled"], p.forward)])
    error_message = "switch_ports[*].forward must be all, native, customize or disabled."
  }

  validation {
    condition     = alltrue([for key, p in var.switch_ports : p.tagged_vlan_mgmt == null ? true : contains(["auto", "block_all", "custom"], p.tagged_vlan_mgmt)])
    error_message = "switch_ports[*].tagged_vlan_mgmt must be auto, block_all or custom."
  }

  # The controller accepts a limit only with a value of 64 kbps or more, and the
  # provider writes 0 for an undeclared kbps; an omitted block is not written.
  validation {
    condition     = alltrue([for key, p in var.switch_ports : p.egress_rate_limit == null ? true : (p.egress_rate_limit.kbps != null && p.egress_rate_limit.kbps >= 64)])
    error_message = "switch_ports[*].egress_rate_limit needs kbps of 64 or more; omit the block to leave the port's limit as it is."
  }

  # An exclusion or tag list means nothing outside the custom selection, and a
  # port that lists one without it is a port whose tagging intent is unclear.
  validation {
    condition = alltrue([
      for key, p in var.switch_ports :
      (p.excluded_networks == null && p.tagged_networks == null) ? true : p.tagged_vlan_mgmt == "custom"
    ])
    error_message = "switch_ports[*].excluded_networks and .tagged_networks apply only with tagged_vlan_mgmt = custom."
  }

  validation {
    condition     = alltrue([for key, p in var.switch_ports : p.setting_preference == null ? true : contains(["auto", "manual"], p.setting_preference)])
    error_message = "switch_ports[*].setting_preference must be auto or manual."
  }

  validation {
    condition     = alltrue([for key, p in var.switch_ports : contains(["switch", "mirror", "aggregate"], p.op_mode)])
    error_message = "switch_ports[*].op_mode must be switch, mirror or aggregate."
  }

  validation {
    condition     = alltrue([for key, p in var.switch_ports : p.poe_mode == null ? true : contains(["auto", "pasv24", "passthrough", "off"], p.poe_mode)])
    error_message = "switch_ports[*].poe_mode must be auto, pasv24, passthrough or off."
  }

  validation {
    condition     = alltrue([for key, p in var.switch_ports : p.stp_edge_state == null ? true : contains(["auto", "enabled", "disabled"], p.stp_edge_state)])
    error_message = "switch_ports[*].stp_edge_state must be auto, enabled or disabled."
  }
}
