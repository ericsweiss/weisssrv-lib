# `terraform validate` evaluates no caller values, so this file is the only
# thing that exercises the validations, preconditions and derived attributes.
# Every run is `command = plan` with computed values mocked at plan time.
mock_provider "unifi" {
  override_during = plan

  # One known id for every mocked network, so zone membership and the
  # Internal-membership check are known at plan time.
  mock_resource "unifi_network" {
    defaults = { id = "net-mock" }
  }

  # The controller's derived reflector set, read back as the mocked network id
  # so the mDNS scope check is known at plan time.
  mock_resource "unifi_setting" {
    defaults = { mdns = { enabled_for_network_ids = ["net-mock"] } }
  }
}

variables {
  networks = {
    default = {
      name   = "Default"
      subnet = "10.0.1.1/24"
      dhcp = {
        start       = "10.0.1.100"
        stop        = "10.0.1.199"
        dns_servers = ["10.0.1.150", "10.0.1.160"]
      }
    }
    iot = {
      name          = "IoT"
      vlan          = 30
      subnet        = "10.0.30.1/24"
      domain_name   = "example.internal"
      igmp_snooping = true
      dhcp = {
        start       = "10.0.30.50"
        stop        = "10.0.30.249"
        dns_servers = ["10.0.1.150", "10.0.1.160"]
      }
    }
    guest = {
      name   = "Guest"
      vlan   = 40
      subnet = "10.0.40.1/24"
      dhcp = {
        start = "10.0.40.50"
        stop  = "10.0.40.249"
      }
    }
    # No `dhcp` block: DHCP is served elsewhere, so `dhcp_server` must plan as
    # null rather than as a scope with no addresses in it.
    transit = {
      name            = "Transit"
      vlan            = 50
      subnet          = "10.0.50.1/24"
      internet_access = false
    }
  }

  zones = {
    iot   = { networks = ["iot"] }
    guest = { networks = ["guest"] }
  }

  policies = [
    {
      name     = "iot-to-dns"
      protocol = "tcp_udp"
      source   = { zone = "iot" }
      destination = {
        zone = "internal"
        ips  = ["10.0.1.150", "10.0.1.160"]
        port = "53"
      }
    },
    {
      name        = "internal-to-iot"
      source      = { zone = "internal" }
      destination = { zone = "iot", networks = ["iot"] }
    },
    # Source-side match lists: a matching_target disagreeing with the populated
    # list is an apply-time 400 the plan cannot show.
    {
      name        = "iot-camera-to-nvr"
      protocol    = "tcp"
      source      = { zone = "iot", ips = ["10.0.30.3"], port = "554" }
      destination = { zone = "internal", ips = ["10.0.1.20"], port = "554" }
    },
    # A deny: `create_allow_respond` is derived, so this entry's default `true`
    # must NOT reach the controller as an auto-created reverse ALLOW.
    {
      name        = "guest-to-internal-block"
      action      = "BLOCK"
      logging     = true
      source      = { zone = "guest", networks = ["guest"] }
      destination = { zone = "internal" }
    },
  ]

  wlans = {
    # No `bands`: the console-owned half of the band input, alongside `guest`'s
    # enforced one. Nothing here can assert it (see the run below).
    iot = {
      ssid                 = "example-iot"
      network              = "iot"
      passphrase           = "iot-passphrase"
      wpa3                 = false
      allow_2ghz_high_perf = true
    }
    guest = {
      ssid         = "example-guest"
      network      = "guest"
      passphrase   = "guest-passphrase"
      l2_isolation = true
      bands        = ["2g", "5g"]
    }
  }

  clients = {
    hue = {
      mac      = "00:17:88:7E:C7:A2"
      name     = "hue-bridge"
      fixed_ip = "10.0.30.3"
      network  = "iot"
    }
    # Name-only: no reservation, so `network_id` must plan as null rather than
    # as the sentinel the lookup falls back to.
    laptop = {
      mac  = "00:17:88:7E:C7:A3"
      name = "laptop"
    }
    # Plans the no-override branch for a default-network reservation. Like
    # `laptop`, the null network_id is unknown at plan and cannot be asserted.
    switch = {
      mac      = "00:17:88:7E:C7:A4"
      name     = "switch"
      fixed_ip = "10.0.1.2"
      network  = "default"
    }
  }

  port_forwards = {
    https = { wan_port = "443", ip = "10.0.1.100", port = "443", logging = true }
    wg    = { protocol = "udp", wan_port = "51820", ip = "10.0.1.99", port = "51820" }
  }

  site_settings = {
    igmp_snooping_networks = ["iot"]
  }
}

run "a_whole_site_plans_clean" {
  command = plan

  assert {
    condition     = keys(unifi_network.this) == ["default", "guest", "iot", "transit"]
    error_message = "Every networks entry must plan one unifi_network."
  }

  assert {
    condition     = keys(unifi_firewall_zone.this) == ["guest", "iot"]
    error_message = "Custom zones are keyed by their display name; built-ins are data sources, never resources."
  }

  # `network_ids` is the only way this module puts a network into a custom zone, so
  # an empty list is a segmentation that plans and applies as a no-op.
  assert {
    condition = (
      length(unifi_firewall_zone.this["iot"].network_ids) == 1
      && length(unifi_firewall_zone.this["guest"].network_ids) == 1
    )
    error_message = "Each zone must carry the network ids of exactly the `networks` keys it lists — an empty network_ids applies cleanly and segments nothing."
  }

  # Only the built-ins a policy names are read: an unreferenced default whose
  # display name is wrong on this controller would otherwise fail every plan.
  assert {
    condition     = keys(data.unifi_firewall_zone.builtin) == ["internal"]
    error_message = "Built-in zones must be read only when a policy endpoint names them."
  }

  assert {
    condition = (
      unifi_network.this["iot"].dhcp_server.start == "10.0.30.50"
      && unifi_network.this["iot"].dhcp_server.stop == "10.0.30.249"
    )
    error_message = "dhcp.start/stop must reach dhcp_server in that order — swapping them plans and applies without complaint."
  }

  assert {
    condition     = unifi_network.this["transit"].dhcp_server == null
    error_message = "A network with no `dhcp` block must plan no dhcp_server at all, not an empty scope."
  }

  assert {
    condition = (
      unifi_network.this["transit"].internet_access == false
      && unifi_network.this["guest"].internet_access == true
      && unifi_network.this["iot"].domain_name == "example.internal"
      && unifi_network.this["iot"].igmp_snooping == true
      && unifi_network.this["guest"].igmp_snooping == false
    )
    error_message = "internet_access, domain_name and the per-network igmp_snooping toggle must reach the network they were declared on."
  }

  # The three attributes above are what the controller resets on every write
  # under the provider default `setting_preference = "auto"`.
  assert {
    condition = alltrue([
      for network in unifi_network.this : network.setting_preference == "manual"
    ])
    error_message = "Every network must write setting_preference = \"manual\" — under \"auto\" the controller owns dhcp dns.enabled, domain_name and igmp_snooping and strips them back to its defaults."
  }

  # A DHCP DNS list is the only thing that turns the option on; an empty list
  # is sent as null, which the provider can converge (provider issue 429).
  assert {
    condition     = unifi_network.this["iot"].dhcp_server.dns.enabled
    error_message = "A non-empty dhcp.dns_servers must set dhcp_server.dns.enabled."
  }

  assert {
    condition     = !unifi_network.this["guest"].dhcp_server.dns.enabled
    error_message = "An empty dhcp.dns_servers must leave dhcp_server.dns.enabled false."
  }

  assert {
    condition     = unifi_network.this["default"].vlan == null
    error_message = "A network with no vlan (the built-in Default) must plan without one."
  }

  # matching_target is derived from which match list is populated; a mismatch is
  # an apply-time 400 from the controller, invisible at plan.
  assert {
    condition = (
      unifi_firewall_policy.this["iot-to-dns"].source.matching_target == "ANY"
      && unifi_firewall_policy.this["iot-to-dns"].destination.matching_target == "IP"
      && unifi_firewall_policy.this["iot-to-dns"].destination.port_matching_type == "SPECIFIC"
    )
    error_message = "An endpoint with `ips` and a port must derive matching_target = IP and port_matching_type = SPECIFIC; one with neither must derive ANY."
  }

  # No assertion on the unset port_matching_type: it is Optional+Computed, so a
  # plan leaves it unknown and the controller assigns ANY.
  assert {
    condition     = unifi_firewall_policy.this["internal-to-iot"].destination.matching_target == "NETWORK"
    error_message = "An endpoint with `networks` must derive matching_target = NETWORK."
  }

  # The SOURCE endpoint derives from the same expression, and both of its
  # branches are as unforgiving at apply time as the destination's.
  assert {
    condition = (
      unifi_firewall_policy.this["iot-camera-to-nvr"].source.matching_target == "IP"
      && unifi_firewall_policy.this["iot-camera-to-nvr"].source.port_matching_type == "SPECIFIC"
      && unifi_firewall_policy.this["guest-to-internal-block"].source.matching_target == "NETWORK"
    )
    error_message = "A source endpoint must derive matching_target/port_matching_type from its own match list, not inherit the destination's."
  }

  assert {
    condition = (
      unifi_firewall_policy.this["guest-to-internal-block"].action == "BLOCK"
      && unifi_firewall_policy.this["guest-to-internal-block"].create_allow_respond == false
      && unifi_firewall_policy.this["guest-to-internal-block"].logging == true
      && unifi_firewall_policy.this["internal-to-iot"].create_allow_respond == true
    )
    error_message = "create_allow_respond is honoured for ALLOW only — a BLOCK/REJECT must write false, or the controller creates a reverse ALLOW that outlives the deny and never appears in state."
  }

  # The inversion is the whole point of the input name: allow_2ghz_high_perf
  # true means the AP must NOT steer capable clients off 2.4 GHz.
  assert {
    condition = (
      unifi_wlan.this["iot"].no2ghz_oui == false
      && unifi_wlan.this["guest"].no2ghz_oui == true
    )
    error_message = "allow_2ghz_high_perf must invert onto no2ghz_oui, and default to the controller's own posture (steer to 5 GHz)."
  }

  assert {
    condition = (
      unifi_wlan.this["iot"].pmf_mode == "disabled"
      && unifi_wlan.this["iot"].wpa3.support == false
      && unifi_wlan.this["guest"].pmf_mode == "optional"
      && unifi_wlan.this["guest"].wpa3.transition == true
    )
    error_message = "wpa3 = false must be plain WPA2 with PMF disabled; wpa3 = true must be transition mode with PMF optional (PMF cannot be disabled under WPA3)."
  }

  # A `bands` list is terraform-owned: it must reach the WLAN verbatim, because
  # the whole point of setting it is that every apply re-asserts it.
  assert {
    condition     = unifi_wlan.this["guest"].wlan_bands == toset(["2g", "5g"])
    error_message = "A `bands` list must land on wlan_bands unchanged."
  }

  # Guest client isolation is the reason the input exists, and it sits next to a
  # same-typed default-false neighbour that a swap would hide.
  assert {
    condition = (
      unifi_wlan.this["guest"].l2_isolation == true
      && unifi_wlan.this["guest"].hide_ssid == false
      && unifi_wlan.this["iot"].l2_isolation == false
    )
    error_message = "l2_isolation must land on the WLAN that declared it (guest client isolation), and `hide` must not be wired to it."
  }

  # No assertion on `laptop`: both attributes are Optional+Computed, so an unset
  # one is unknown at plan. It is in the fixture to plan the null branch.
  assert {
    condition = (
      unifi_client.this["hue"].fixed_ip == "10.0.30.3"
      && unifi_client.this["hue"].allow_existing == true
    )
    error_message = "A client reservation must plan the fixed_ip it declared and adopt the existing client rather than creating one."
  }

  assert {
    condition = (
      unifi_setting.site.igmp_snooping.enabled
      && length(unifi_setting.site.igmp_snooping.network_ids) == 1
    )
    error_message = "A non-empty igmp_snooping_networks must enable site IGMP snooping for exactly those networks."
  }

  assert {
    condition = (
      unifi_setting.site.mgmt.auto_upgrade.enabled == false
      && unifi_setting.site.usg.upnp.enabled == false
      && unifi_setting.site.usg.upnp.nat_pmp_enabled == false
      && unifi_setting.site.network_optimization.enabled == false
      && unifi_setting.site.ips.ips_mode == "ids"
    )
    error_message = "site_settings defaults must be the hardened posture: no auto-upgrade, no UPnP/NAT-PMP, no network optimization, IDS detection-only."
  }

  assert {
    condition     = unifi_port_forward.this["wg"].wan.interface == "wan" && unifi_port_forward.this["wg"].forward.port == "51820"
    error_message = "Port forwards must land on the primary WAN with the declared forward target."
  }

  assert {
    condition     = unifi_port_forward.this["https"].logging == true && unifi_port_forward.this["wg"].logging == false
    error_message = "Port-forward logging must wire per-forward: true where set, default false where omitted."
  }

  # The positive half of the counted QoS lookup; the gateway-only run below is
  # the zero half.
  assert {
    condition     = length(data.unifi_client_qos_rate.default) == 1
    error_message = "A site with WLANs must read the client QoS rate — `unifi_wlan.user_group_id` is Required with no default."
  }
}

run "rejects_a_subnet_in_network_form" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.0/24"
      }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_an_unparseable_subnet" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1"
      }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_a_vlan_outside_the_range" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 4095
        subnet = "10.0.30.1/24"
      }
    }
  }

  expect_failures = [var.networks]
}

# The lower bound is its own comparison, and 0 is what a generator that treats
# "no VLAN" as a number rather than an omission emits.
run "rejects_a_vlan_of_zero" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 0
        subnet = "10.0.30.1/24"
      }
    }
  }

  expect_failures = [var.networks]
}

# The vlan-uniqueness check skips nulls, so only this rule catches a forgotten
# `vlan`.
run "rejects_a_second_untagged_network" {
  command = plan

  variables {
    networks = {
      default = { name = "Default", subnet = "10.0.1.1/24" }
      iot     = { name = "IoT", subnet = "10.0.30.1/24" }
    }
  }

  expect_failures = [var.networks]
}

# The lone-untagged case a count rule could never see: one entry, no `vlan`,
# and not the reserved key.
run "rejects_a_lone_untagged_network_under_another_key" {
  command = plan

  variables {
    networks = {
      mgmt = { name = "Mgmt", subnet = "10.0.1.1/24" }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_duplicate_network_vlans" {
  command = plan

  variables {
    networks = {
      iot     = { name = "IoT", vlan = 30, subnet = "10.0.30.1/24" }
      iot_dup = { name = "IoT copy", vlan = 30, subnet = "10.0.31.1/24" }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_duplicate_network_names" {
  command = plan

  variables {
    networks = {
      iot     = { name = "IoT", vlan = 30, subnet = "10.0.30.1/24" }
      iot_dup = { name = "IoT", vlan = 31, subnet = "10.0.31.1/24" }
    }
  }

  expect_failures = [var.networks]
}

# Two VLANs on one range: the vlan and name rules both pass, and the controller
# rejects the second network partway through the apply.
run "rejects_duplicate_network_subnets" {
  command = plan

  variables {
    networks = {
      iot     = { name = "IoT", vlan = 30, subnet = "10.0.30.1/24" }
      iot_dup = { name = "IoT spare", vlan = 31, subnet = "10.0.30.2/24" }
    }
  }

  expect_failures = [var.networks]
}

# A partial overlap: neither subnet duplicates the other, and the wider one
# swallows the narrower.
run "rejects_overlapping_network_subnets" {
  command = plan

  variables {
    networks = {
      lan = { name = "LAN", vlan = 10, subnet = "10.0.0.1/16" }
      iot = { name = "IoT", vlan = 30, subnet = "10.0.30.1/24" }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_the_vlan_only_purpose" {
  command = plan

  variables {
    networks = {
      transit = {
        name    = "Transit"
        vlan    = 50
        subnet  = "10.0.50.1/24"
        purpose = "vlan-only"
      }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_a_malformed_dhcp_address" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/24"
        dhcp = {
          start = "10.0.30.50/24"
          stop  = "10.0.30.249"
        }
      }
    }
  }

  expect_failures = [var.networks]
}

# Four dotted decimal octets and not an address: only the `cidrhost` half
# rejects it.
run "rejects_an_out_of_range_dhcp_octet" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/24"
        dhcp = {
          start = "10.0.30.50"
          stop  = "10.0.30.999"
        }
      }
    }
  }

  expect_failures = [var.networks]
}

# A descending pool passes every shape and range check and serves no leases.
run "rejects_a_descending_dhcp_pool" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/24"
        dhcp = {
          start = "10.0.30.249"
          stop  = "10.0.30.50"
        }
      }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_a_malformed_leasetime" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/24"
        dhcp = {
          start     = "10.0.30.50"
          stop      = "10.0.30.249"
          leasetime = "24 hours"
        }
      }
    }
  }

  expect_failures = [var.networks]
}

# The shorthand forms the provider documents must survive the shape check.
run "accepts_shorthand_leasetimes" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/24"
        dhcp   = { start = "10.0.30.50", stop = "10.0.30.249", leasetime = "24h" }
      }
      guest = {
        name   = "Guest"
        vlan   = 40
        subnet = "10.0.40.1/24"
        dhcp   = { start = "10.0.40.50", stop = "10.0.40.249", leasetime = "86400s" }
      }
    }
    zones         = {}
    policies      = []
    wlans         = {}
    clients       = {}
    port_forwards = {}
    site_settings = {}
  }

  assert {
    condition     = unifi_network.this["iot"].dhcp_server.leasetime == "24h"
    error_message = "A shorthand Go duration must reach the controller unchanged."
  }
}

run "rejects_an_unknown_network_purpose" {
  command = plan

  variables {
    networks = {
      iot = {
        name    = "IoT"
        vlan    = 30
        subnet  = "10.0.30.1/24"
        purpose = "hotspot"
      }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_more_than_four_dhcp_dns_servers" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/24"
        dhcp = {
          start       = "10.0.30.50"
          stop        = "10.0.30.249"
          dns_servers = ["1.1.1.1", "1.0.0.1", "9.9.9.9", "8.8.8.8", "8.8.4.4"]
        }
      }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_a_zone_naming_an_unknown_network" {
  command = plan

  variables {
    zones = {
      iot   = { networks = ["iot"] }
      guest = { networks = ["guests"] }
    }
  }

  expect_failures = [unifi_firewall_zone.this]
}

# A custom zone keyed like a built-in would shadow it in the merged lookup, and
# every policy naming that zone would silently point at the wrong one.
run "rejects_a_zone_colliding_with_a_builtin_key" {
  command = plan

  variables {
    zones = {
      iot      = { networks = ["iot"] }
      guest    = { networks = ["guest"] }
      internal = { networks = ["default"] }
    }
  }

  expect_failures = [unifi_firewall_zone.this]
}

# The key IS the name written to the controller, so the display-name spelling is
# the one an author reaching for a built-in would actually write.
run "rejects_a_zone_colliding_with_a_builtin_display_name" {
  command = plan

  variables {
    zones = {
      iot      = { networks = ["iot"] }
      Internal = { networks = ["default"] }
    }
  }

  expect_failures = [unifi_firewall_zone.this]
}

# `Hotspot` is a controller built-in the DEFAULT builtin_zone_names does not
# declare, so only the reserved-names list catches it.
run "rejects_a_zone_named_for_an_undeclared_builtin" {
  command = plan

  variables {
    zones = {
      iot     = { networks = ["iot"] }
      Hotspot = { networks = ["guest"] }
    }
  }

  expect_failures = [unifi_firewall_zone.this]
}

# The other half of the reserved set: a localised controller's built-in names
# are not in the literal six, so the check reads them from builtin_zone_names.
run "rejects_a_zone_colliding_with_an_overridden_builtin_name" {
  command = plan

  variables {
    builtin_zone_names = { internal = "Intern", external = "Extern", gateway = "Kanal" }
    zones = {
      iot   = { networks = ["iot"] }
      Kanal = { networks = ["guest"] }
    }
  }

  expect_failures = [unifi_firewall_zone.this]
}

# `guest` purpose sticks only inside the controller's own Hotspot zone; in a
# custom zone the controller rewrites it and the apply fails partway through.
run "rejects_a_guest_purpose_network_in_a_custom_zone" {
  command = plan

  variables {
    networks = {
      default = { name = "Default", subnet = "10.0.1.1/24" }
      guest   = { name = "Guest", vlan = 40, subnet = "10.0.40.1/24", purpose = "guest" }
    }
    zones    = { guest = { networks = ["guest"] } }
    policies = []
    wlans    = {}
    clients  = {}
    # The file-level fixture snoops `iot`, which this run's `networks` override
    # removes; left set, an unrelated precondition masks the zone assertion.
    site_settings = {}
  }

  expect_failures = [unifi_firewall_zone.this]
}

run "rejects_a_network_claimed_by_two_zones" {
  command = plan

  variables {
    zones = {
      iot   = { networks = ["iot"] }
      media = { networks = ["iot", "guest"] }
    }
  }

  expect_failures = [var.zones]
}

run "rejects_a_policy_naming_an_unknown_zone" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-nowhere"
        source      = { zone = "iot" }
        destination = { zone = "dmz" }
      },
    ]
  }

  expect_failures = [unifi_firewall_policy.this]
}

run "rejects_a_policy_naming_an_unknown_network" {
  command = plan

  variables {
    policies = [
      {
        name        = "internal-to-iot"
        source      = { zone = "internal" }
        destination = { zone = "iot", networks = ["iiot"] }
      },
    ]
  }

  expect_failures = [unifi_firewall_policy.this]
}

# A network belongs to exactly one zone, so an endpoint naming zone "iot" and
# network "guest" contradicts itself.
run "rejects_a_policy_network_outside_its_zone" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-guest"
        source      = { zone = "iot" }
        destination = { zone = "iot", networks = ["guest"] }
      },
    ]
  }

  expect_failures = [unifi_firewall_policy.this]
}

# The built-in half of the same rule, which runs in reverse: a network held by
# a custom zone is not reachable through `internal`.
run "rejects_a_builtin_endpoint_naming_a_custom_zone_network" {
  command = plan

  variables {
    policies = [
      {
        name        = "internal-to-iot"
        source      = { zone = "internal", networks = ["iot"] }
        destination = { zone = "iot" }
      },
    ]
  }

  expect_failures = [unifi_firewall_policy.this]
}

# The other direction of both rules: each endpoint names a network its own zone
# holds, so both must plan.
run "accepts_zone_consistent_network_endpoints" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-internal"
        source      = { zone = "iot", networks = ["iot"] }
        destination = { zone = "internal", networks = ["default"] }
      },
    ]
  }

  assert {
    condition = (
      unifi_firewall_policy.this["iot-to-internal"].source.matching_target == "NETWORK"
      && unifi_firewall_policy.this["iot-to-internal"].destination.matching_target == "NETWORK"
    )
    error_message = "An endpoint naming a network its own zone holds — and a built-in endpoint naming an unclaimed network — must both plan."
  }
}

run "rejects_duplicate_policy_names" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        source      = { zone = "iot" }
        destination = { zone = "internal" }
      },
      {
        name        = "iot-to-dns"
        source      = { zone = "iot" }
        destination = { zone = "gateway" }
      },
    ]
  }

  expect_failures = [var.policies]
}

# The controller returns FirewallPolicyCreateRespondTrafficPolicyNotAllowed at
# apply time, long after the plan looked fine.
run "rejects_create_allow_respond_on_icmp" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-ping-homelab"
        protocol    = "icmp"
        source      = { zone = "iot" }
        destination = { zone = "internal" }
      },
    ]
  }

  expect_failures = [var.policies]
}

run "rejects_create_allow_respond_on_icmpv6" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-ping6-homelab"
        protocol    = "icmpv6"
        source      = { zone = "iot" }
        destination = { zone = "internal" }
      },
    ]
  }

  expect_failures = [var.policies]
}

# The validation is scoped to ALLOW because main.tf derives the attribute, so
# an icmp deny left at the default `true` is accepted and still writes false.
run "accepts_icmp_denies_at_the_default_and_an_explicit_icmp_allow" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-ping-homelab-block"
        action      = "BLOCK"
        protocol    = "icmp"
        source      = { zone = "iot" }
        destination = { zone = "internal" }
      },
      {
        name        = "iot-ping6-homelab-reject"
        action      = "REJECT"
        protocol    = "icmpv6"
        source      = { zone = "iot" }
        destination = { zone = "internal" }
      },
      {
        name                 = "homelab-to-iot-icmp"
        protocol             = "icmp"
        create_allow_respond = false
        source               = { zone = "internal" }
        destination          = { zone = "iot" }
      },
    ]
  }

  assert {
    condition = (
      unifi_firewall_policy.this["iot-ping-homelab-block"].create_allow_respond == false
      && unifi_firewall_policy.this["iot-ping6-homelab-reject"].create_allow_respond == false
      && unifi_firewall_policy.this["homelab-to-iot-icmp"].create_allow_respond == false
    )
    error_message = "An icmp/icmpv6 deny must be accepted at the default and derive create_allow_respond = false, and an explicit false on an icmp ALLOW must pass validation."
  }
}

run "rejects_an_unknown_policy_protocol" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        protocol    = "sctp"
        source      = { zone = "iot" }
        destination = { zone = "internal" }
      },
    ]
  }

  expect_failures = [var.policies]
}

# One keyword away from the README's own DNS example: without a port-bearing
# protocol the controller drops the port and keeps the rule.
run "rejects_a_port_on_a_portless_protocol" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        source      = { zone = "iot" }
        destination = { zone = "internal", ips = ["10.0.1.150"], port = "53" }
      },
    ]
  }

  expect_failures = [var.policies]
}

run "rejects_a_malformed_policy_port" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        protocol    = "tcp_udp"
        source      = { zone = "iot" }
        destination = { zone = "internal", ips = ["10.0.1.150"], port = "dns" }
      },
    ]
  }

  expect_failures = [var.policies]
}

# Port 0 parses as a port list and is not a port. Each of the three below
# reaches the controller as a rule that can never match.
run "rejects_a_zero_policy_port" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        protocol    = "tcp_udp"
        source      = { zone = "iot" }
        destination = { zone = "internal", ips = ["10.0.1.150"], port = "0" }
      },
    ]
  }

  expect_failures = [var.policies]
}

run "rejects_a_policy_port_above_the_range" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        protocol    = "tcp_udp"
        source      = { zone = "iot" }
        destination = { zone = "internal", ips = ["10.0.1.150"], port = "70000" }
      },
    ]
  }

  expect_failures = [var.policies]
}

# The controller stores a descending range as an empty one rather than
# complaining.
run "rejects_a_descending_policy_port_range" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-web"
        protocol    = "tcp"
        source      = { zone = "iot" }
        destination = { zone = "internal", ips = ["10.0.1.150"], port = "443-80" }
      },
    ]
  }

  expect_failures = [var.policies]
}

# Comma lists and ascending ranges pass the bounds check on both a policy and
# a forward.
run "accepts_port_lists_and_ascending_ranges" {
  command = plan

  variables {
    policies = [
      {
        name        = "guest-to-gateway-dns"
        action      = "BLOCK"
        protocol    = "tcp_udp"
        source      = { zone = "guest" }
        destination = { zone = "gateway", port = "53,853" }
      },
      {
        name        = "iot-to-plex-discovery"
        protocol    = "tcp"
        source      = { zone = "iot" }
        destination = { zone = "internal", ips = ["10.0.1.20"], port = "32410-32414" }
      },
    ]
    port_forwards = {
      web = { wan_port = "8000-8100", ip = "10.0.1.100", port = "8000-8100" }
      alt = { wan_port = "80,443", ip = "10.0.1.100", port = "80,443" }
    }
  }

  assert {
    condition = (
      unifi_firewall_policy.this["guest-to-gateway-dns"].destination.port == "53,853"
      && unifi_port_forward.this["web"].wan.port == "8000-8100"
    )
    error_message = "A comma-separated list and an ascending range must pass the port bounds check on both policies and port forwards."
  }
}

run "rejects_a_malformed_policy_ip" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        protocol    = "tcp_udp"
        source      = { zone = "iot" }
        destination = { zone = "internal", ips = ["10.0.1.150", "10.0.1.999"], port = "53" }
      },
    ]
  }

  expect_failures = [var.policies]
}

run "rejects_an_endpoint_matching_both_ips_and_networks" {
  command = plan

  variables {
    policies = [
      {
        name   = "iot-to-dns"
        source = { zone = "iot" }
        destination = {
          zone     = "internal"
          ips      = ["10.0.1.150"]
          networks = ["default"]
        }
      },
    ]
  }

  expect_failures = [var.policies]
}

# matching_target derives from which list is non-null, not from what is in it,
# so an empty one stores a rule that matches no host.
run "rejects_an_empty_policy_ips_list" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        protocol    = "tcp_udp"
        source      = { zone = "iot" }
        destination = { zone = "internal", ips = [], port = "53" }
      },
    ]
  }

  expect_failures = [var.policies]
}

run "rejects_an_empty_policy_networks_list" {
  command = plan

  variables {
    policies = [
      {
        name        = "internal-to-iot"
        source      = { zone = "internal" }
        destination = { zone = "iot", networks = [] }
      },
    ]
  }

  expect_failures = [var.policies]
}

run "rejects_an_unknown_policy_action" {
  command = plan

  variables {
    policies = [
      {
        name        = "iot-to-dns"
        action      = "allow"
        source      = { zone = "iot" }
        destination = { zone = "internal" }
      },
    ]
  }

  expect_failures = [var.policies]
}

# `wlan_bands` is Optional+Computed: a null `bands` plans as unknown, so this
# only proves the null is legal.
run "accepts_a_wlan_with_no_band_set" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "iot-passphrase"
      }
    }
  }

  assert {
    condition     = length(unifi_wlan.this) == 1
    error_message = "A WLAN naming no bands must plan — an unset band set is the default, not a gap."
  }
}

# 6g passes module validation; ubiquiti-community/terraform-provider-unifi
# issue 406 owns the provider-side failure.
run "accepts_six_gigahertz_in_an_enforced_band_set" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "iot-passphrase"
        bands      = ["2g", "5g", "6g"]
      }
    }
  }

  assert {
    condition     = unifi_wlan.this["iot"].wlan_bands == toset(["2g", "5g", "6g"])
    error_message = "Module validation must not block 6g — provider issue 406 owns that failure — and an enforced band set must reach the WLAN as written."
  }
}

# An empty list is not "leave it to the console": it writes a band set naming no
# band, which is an SSID nothing can associate to.
run "rejects_an_empty_band_set" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "iot-passphrase"
        bands      = []
      }
    }
  }

  expect_failures = [var.wlans]
}

run "rejects_an_unknown_band" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "iot-passphrase"
        bands      = ["7g"]
      }
    }
  }

  expect_failures = [var.wlans]
}

run "rejects_a_short_passphrase" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "short"
      }
    }
  }

  expect_failures = [var.wlans]
}

# `passphrase` is Optional in the type so a later non-PSK `security` input is
# additive; the validation must still require it.
run "rejects_a_wlan_with_no_passphrase" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid    = "example-iot"
        network = "iot"
      }
    }
  }

  expect_failures = [var.wlans]
}

run "rejects_a_long_passphrase" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "0123456789012345678901234567890123456789012345678901234567890123"
      }
    }
  }

  expect_failures = [var.wlans]
}

# Eleven characters but not ASCII: only the charset rule rejects it. WPA-PSK
# is printable ASCII octets, and the sensitive diff hides which SSID broke.
run "rejects_a_non_ascii_passphrase" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "pässword123"
      }
    }
  }

  expect_failures = [var.wlans]
}

# The other side of the charset rule: a space is printable ASCII and legal in a
# passphrase, so the check must not have narrowed to alphanumerics.
run "accepts_a_passphrase_with_spaces" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "correct horse battery"
      }
    }
  }

  assert {
    condition     = length(unifi_wlan.this) == 1
    error_message = "A spaced passphrase is 8-63 printable ASCII and must plan."
  }
}

run "rejects_a_wlan_naming_an_unknown_network" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iiot"
        passphrase = "iot-passphrase"
      }
    }
  }

  expect_failures = [unifi_wlan.this]
}

run "rejects_a_fixed_ip_without_a_network" {
  command = plan

  variables {
    clients = {
      hue = {
        mac      = "00:17:88:7E:C7:A2"
        name     = "hue-bridge"
        fixed_ip = "10.0.30.3"
      }
    }
  }

  expect_failures = [var.clients]
}

# Config accepts a dash-separated MAC; `terraform import unifi_client` does not,
# and import is how an existing reservation is adopted.
run "rejects_a_dash_separated_mac" {
  command = plan

  variables {
    clients = {
      hue = {
        mac  = "00-17-88-7E-C7-A2"
        name = "hue-bridge"
      }
    }
  }

  expect_failures = [var.clients]
}

run "rejects_a_malformed_client_fixed_ip" {
  command = plan

  variables {
    clients = {
      hue = {
        mac      = "00:17:88:7E:C7:A2"
        name     = "hue-bridge"
        fixed_ip = "10.0.30.3/32"
        network  = "iot"
      }
    }
  }

  expect_failures = [var.clients]
}

run "rejects_an_out_of_range_client_fixed_ip" {
  command = plan

  variables {
    clients = {
      hue = {
        mac      = "00:17:88:7E:C7:A2"
        name     = "hue-bridge"
        fixed_ip = "10.0.30.999"
        network  = "iot"
      }
    }
  }

  expect_failures = [var.clients]
}

run "rejects_a_client_naming_an_unknown_network" {
  command = plan

  variables {
    clients = {
      hue = {
        mac      = "00:17:88:7E:C7:A2"
        name     = "hue-bridge"
        fixed_ip = "10.0.30.3"
        network  = "iiot"
      }
    }
  }

  expect_failures = [unifi_client.this]
}

run "rejects_an_unknown_port_forward_protocol" {
  command = plan

  variables {
    port_forwards = {
      wg = { protocol = "udp/tcp", wan_port = "51820", ip = "10.0.1.99", port = "51820" }
    }
  }

  expect_failures = [var.port_forwards]
}

run "rejects_an_unknown_port_forward_wan_interface" {
  command = plan

  variables {
    port_forwards = {
      wg = { protocol = "udp", wan_interface = "wan3", wan_port = "51820", ip = "10.0.1.99", port = "51820" }
    }
  }

  expect_failures = [var.port_forwards]
}

run "accepts_a_secondary_wan_port_forward" {
  command = plan

  variables {
    port_forwards = {
      wg = { protocol = "udp", wan_interface = "wan2", wan_port = "51820", ip = "10.0.1.99", port = "51820" }
    }
  }

  assert {
    condition     = unifi_port_forward.this["wg"].wan.interface == "wan2"
    error_message = "port_forwards[*].wan_interface must reach the forward's `wan` block."
  }
}

run "rejects_a_non_numeric_port_forward_port" {
  command = plan

  variables {
    port_forwards = {
      https = { wan_port = "443", ip = "10.0.1.100", port = "https" }
    }
  }

  expect_failures = [var.port_forwards]
}

run "rejects_a_zero_port_forward_port" {
  command = plan

  variables {
    port_forwards = {
      https = { wan_port = "0", ip = "10.0.1.100", port = "443" }
    }
  }

  expect_failures = [var.port_forwards]
}

run "rejects_a_port_forward_port_above_the_range" {
  command = plan

  variables {
    port_forwards = {
      https = { wan_port = "443", ip = "10.0.1.100", port = "70000" }
    }
  }

  expect_failures = [var.port_forwards]
}

run "rejects_a_descending_port_forward_range" {
  command = plan

  variables {
    port_forwards = {
      plex = { wan_port = "32414-32410", ip = "10.0.1.152", port = "32414-32410" }
    }
  }

  expect_failures = [var.port_forwards]
}

run "rejects_a_malformed_port_forward_ip" {
  command = plan

  variables {
    port_forwards = {
      plex = { wan_port = "32400", ip = "plex.internal", port = "32400" }
    }
  }

  expect_failures = [var.port_forwards]
}

run "rejects_an_out_of_range_port_forward_ip" {
  command = plan

  variables {
    port_forwards = {
      plex = { wan_port = "32400", ip = "192.168.0.999", port = "32400" }
    }
  }

  expect_failures = [var.port_forwards]
}

run "rejects_an_unknown_ips_mode" {
  command = plan

  variables {
    site_settings = {
      ips_mode = "IPS"
    }
  }

  expect_failures = [var.site_settings]
}

run "accepts_ips_mode_ips" {
  command = plan

  variables {
    site_settings = {
      ips_mode = "ips"
    }
  }

  assert {
    condition     = unifi_setting.site.ips.ips_mode == "ips"
    error_message = "site_settings.ips_mode = \"ips\" must pass validation and reach the site setting as written."
  }
}

run "accepts_ips_mode_ips_inline" {
  command = plan

  variables {
    site_settings = {
      ips_mode = "ipsInline"
    }
  }

  assert {
    condition     = unifi_setting.site.ips.ips_mode == "ipsInline"
    error_message = "site_settings.ips_mode = \"ipsInline\" must pass validation and reach the site setting as written."
  }
}

run "accepts_ips_mode_disabled" {
  command = plan

  variables {
    site_settings = {
      ips_mode = "disabled"
    }
  }

  assert {
    condition     = unifi_setting.site.ips.ips_mode == "disabled"
    error_message = "site_settings.ips_mode = \"disabled\" must pass validation and reach the site setting as written."
  }
}

run "rejects_igmp_snooping_on_an_unknown_network" {
  command = plan

  variables {
    site_settings = {
      igmp_snooping_networks = ["iiot"]
    }
  }

  expect_failures = [unifi_setting.site]
}

# Gateway-only: `wlans` defaults to `{}`, the one value that runs
# `nonsensitive()` over an unmarked result, and the empty igmp list must write
# no settings block at all.
run "a_gateway_only_site_plans_clean" {
  command = plan

  variables {
    wlans         = {}
    clients       = {}
    port_forwards = {}
    site_settings = {}
  }

  assert {
    condition     = length(unifi_wlan.this) == 0 && length(unifi_client.this) == 0 && length(unifi_port_forward.this) == 0
    error_message = "Empty wlans/clients/port_forwards must plan no resources — and `wlans = {}` must survive the nonsensitive() unwrap."
  }

  # The QoS rate is looked up by name, so an unconditional read fails the whole
  # plan on a site with no SSID to assign it to.
  assert {
    condition     = length(data.unifi_client_qos_rate.default) == 0
    error_message = "A site with no WLANs must skip the client QoS rate lookup entirely — a gateway-only site must not fail its plan on a localized rate name it never uses."
  }
}

run "rejects_an_empty_zone_membership" {
  command = plan

  variables {
    zones = {
      iot   = { networks = ["iot"] }
      empty = { networks = [] }
    }
  }

  expect_failures = [var.zones]
}

run "rejects_a_duplicate_client_mac" {
  command = plan

  variables {
    clients = {
      one = { mac = "AA:BB:CC:DD:EE:FF", name = "one" }
      two = { mac = "aa:bb:cc:dd:ee:ff", name = "two" }
    }
  }

  expect_failures = [var.clients]
}

run "rejects_a_duplicate_fixed_ip_in_one_network" {
  command = plan

  variables {
    clients = {
      one = { mac = "AA:BB:CC:DD:EE:01", name = "one", fixed_ip = "10.0.30.50", network = "iot" }
      two = { mac = "AA:BB:CC:DD:EE:02", name = "two", fixed_ip = "10.0.30.50", network = "iot" }
    }
  }

  expect_failures = [var.clients]
}

run "rejects_a_dhcp_pool_outside_the_subnet" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/24"
        dhcp   = { start = "10.0.31.50", stop = "10.0.31.249" }
      }
    }
  }

  expect_failures = [var.networks]
}

# A /25 LAN whose pool was written for a /24: the bounds parse, sit in order,
# and address another segment.
run "rejects_a_dhcp_stop_outside_a_narrow_subnet" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/25"
        dhcp   = { start = "10.0.30.50", stop = "10.0.30.200" }
      }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_a_dhcp_pool_covering_the_gateway" {
  command = plan

  variables {
    networks = {
      iot = {
        name   = "IoT"
        vlan   = 30
        subnet = "10.0.30.1/24"
        dhcp   = { start = "10.0.30.1", stop = "10.0.30.249" }
      }
    }
  }

  expect_failures = [var.networks]
}

run "rejects_a_malformed_reserved_cidr" {
  command = plan

  variables {
    reserved_cidrs = ["10.42.0.0"]
  }

  expect_failures = [var.reserved_cidrs]
}

# The reserved entry is wider than the network, so the overlap test has to mask
# both to the shorter prefix.
run "rejects_a_network_inside_a_reserved_cidr" {
  command = plan

  variables {
    reserved_cidrs = ["10.0.0.0/16"]
  }

  expect_failures = [unifi_network.this]
}

run "rejects_a_network_on_a_reserved_cidr" {
  command = plan

  variables {
    reserved_cidrs = ["10.0.30.0/24"]
  }

  expect_failures = [unifi_network.this]
}

run "accepts_reserved_cidrs_beside_every_network" {
  command = plan

  variables {
    reserved_cidrs = ["10.42.0.0/16", "10.43.0.0/16"]
  }

  assert {
    condition     = unifi_network.this["iot"].subnet == "10.0.30.1/24"
    error_message = "Reserved ranges that overlap nothing must leave the networks alone."
  }
}

run "rejects_a_fixed_ip_outside_its_network_subnet" {
  command = plan

  variables {
    clients = {
      hue = {
        mac      = "00:17:88:7E:C7:A2"
        name     = "hue-bridge"
        fixed_ip = "10.0.40.3"
        network  = "iot"
      }
    }
  }

  expect_failures = [unifi_client.this]
}

run "rejects_a_fixed_ip_inside_the_dhcp_pool" {
  command = plan

  variables {
    clients = {
      hue = {
        mac      = "00:17:88:7E:C7:A2"
        name     = "hue-bridge"
        fixed_ip = "10.0.30.60"
        network  = "iot"
      }
    }
  }

  expect_failures = [unifi_client.this]
}

# A reservation on a network with no `dhcp` block has no pool to collide with.
run "accepts_a_fixed_ip_on_a_network_without_dhcp" {
  command = plan

  variables {
    clients = {
      probe = {
        mac      = "00:17:88:7E:C7:A5"
        name     = "probe"
        fixed_ip = "10.0.50.10"
        network  = "transit"
      }
    }
  }

  assert {
    condition     = unifi_client.this["probe"].fixed_ip == "10.0.50.10"
    error_message = "A network serving no DHCP has no pool, so any in-subnet reservation is fine."
  }
}

# ---------------------------------------------------------------------------
# Write-only passphrases: nothing of the PSK reaches state, the version counter
# is what re-sends it.

run "wlan_passphrase_is_write_only" {
  command = plan

  assert {
    condition = alltrue([
      for key, w in unifi_wlan.this : w.passphrase == null && w.passphrase_wo_version == 1
    ])
    error_message = "Every WLAN must write passphrase_wo (never `passphrase`) with passphrase_wo_version 1 by default."
  }
}

run "passes_the_passphrase_version_through" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid               = "example-iot"
        network            = "iot"
        passphrase         = "iot-passphrase"
        passphrase_version = 3
      }
    }
  }

  assert {
    condition     = unifi_wlan.this["iot"].passphrase_wo_version == 3
    error_message = "wlans[*].passphrase_version must reach passphrase_wo_version unchanged — it is the rotation trigger."
  }
}

run "rejects_a_passphrase_version_of_zero" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid               = "example-iot"
        network            = "iot"
        passphrase         = "iot-passphrase"
        passphrase_version = 0
      }
    }
  }

  expect_failures = [var.wlans]
}

run "rejects_a_fractional_passphrase_version" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid               = "example-iot"
        network            = "iot"
        passphrase         = "iot-passphrase"
        passphrase_version = 1.5
      }
    }
  }

  expect_failures = [var.wlans]
}

# ---------------------------------------------------------------------------
# WPA3 mode and PMF: unset, both follow `wpa3` alone, so an existing entry
# plans unchanged; set, WPA3-only needs PMF required and WPA2 takes no WPA3 mode.

run "wpa3_mode_and_pmf_mode_unset_keep_the_wpa3_mapping" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "iot-passphrase"
        wpa3       = false
      }
      guest = {
        ssid       = "example-guest"
        network    = "guest"
        passphrase = "guest-passphrase"
      }
    }
  }

  assert {
    condition = (
      unifi_wlan.this["iot"].wpa3.support == false
      && unifi_wlan.this["iot"].wpa3.transition == false
      && unifi_wlan.this["iot"].pmf_mode == "disabled"
      && unifi_wlan.this["guest"].wpa3.support == true
      && unifi_wlan.this["guest"].wpa3.transition == true
      && unifi_wlan.this["guest"].pmf_mode == "optional"
    )
    error_message = "With wpa3_mode and pmf_mode unset, wpa3 = false must stay WPA2 with PMF disabled and wpa3 = true transition mode with PMF optional."
  }
}

run "wpa3_only_drops_transition_and_requires_pmf" {
  command = plan

  variables {
    wlans = {
      guest = {
        ssid       = "example-guest"
        network    = "guest"
        passphrase = "guest-passphrase"
        wpa3_mode  = "only"
      }
    }
  }

  assert {
    condition = (
      unifi_wlan.this["guest"].wpa3.support == true
      && unifi_wlan.this["guest"].wpa3.transition == false
      && unifi_wlan.this["guest"].pmf_mode == "required"
    )
    error_message = "wpa3_mode = \"only\" must turn transition off and default PMF to required."
  }
}

run "transition_mode_takes_pmf_required" {
  command = plan

  variables {
    wlans = {
      guest = {
        ssid       = "example-guest"
        network    = "guest"
        passphrase = "guest-passphrase"
        wpa3_mode  = "transition"
        pmf_mode   = "required"
      }
    }
  }

  assert {
    condition = (
      unifi_wlan.this["guest"].wpa3.transition == true
      && unifi_wlan.this["guest"].pmf_mode == "required"
    )
    error_message = "An explicit pmf_mode must reach the WLAN unchanged."
  }
}

run "wpa2_takes_pmf_optional" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "iot-passphrase"
        wpa3       = false
        pmf_mode   = "optional"
      }
    }
  }

  assert {
    condition = (
      unifi_wlan.this["iot"].wpa3.support == false
      && unifi_wlan.this["iot"].pmf_mode == "optional"
    )
    error_message = "A WPA2 WLAN must accept PMF optional."
  }
}

# WPA3-SAE requires management-frame protection: with no WPA2 fallback, PMF
# optional or disabled is a contradiction.
run "rejects_wpa3_only_without_pmf_required" {
  command = plan

  variables {
    wlans = {
      guest = {
        ssid       = "example-guest"
        network    = "guest"
        passphrase = "guest-passphrase"
        wpa3_mode  = "only"
        pmf_mode   = "optional"
      }
    }
  }

  expect_failures = [var.wlans]
}

run "rejects_pmf_disabled_under_wpa3" {
  command = plan

  variables {
    wlans = {
      guest = {
        ssid       = "example-guest"
        network    = "guest"
        passphrase = "guest-passphrase"
        pmf_mode   = "disabled"
      }
    }
  }

  expect_failures = [var.wlans]
}

run "rejects_a_wpa3_mode_on_a_wpa2_wlan" {
  command = plan

  variables {
    wlans = {
      iot = {
        ssid       = "example-iot"
        network    = "iot"
        passphrase = "iot-passphrase"
        wpa3       = false
        wpa3_mode  = "only"
      }
    }
  }

  expect_failures = [var.wlans]
}

run "rejects_an_unknown_wpa3_mode" {
  command = plan

  variables {
    wlans = {
      guest = {
        ssid       = "example-guest"
        network    = "guest"
        passphrase = "guest-passphrase"
        wpa3_mode  = "enterprise"
      }
    }
  }

  expect_failures = [var.wlans]
}

run "rejects_an_unknown_pmf_mode" {
  command = plan

  variables {
    wlans = {
      guest = {
        ssid       = "example-guest"
        network    = "guest"
        passphrase = "guest-passphrase"
        pmf_mode   = "mandatory"
      }
    }
  }

  expect_failures = [var.wlans]
}

# ---------------------------------------------------------------------------
# mDNS reflection scope: the site setting carries the mode, every network's
# own flag is derived from the list, and the list has to name real networks.

run "mdns_scope_writes_the_site_setting_and_each_networks_flag" {
  command = plan

  variables {
    site_settings = {
      igmp_snooping_networks = ["iot"]
      mdns = {
        enabled_for = "some"
        networks    = ["iot"]
      }
    }
  }

  assert {
    condition = (
      unifi_setting.site.mdns.enabled_for == "some"
      && unifi_setting.site.mdns.mode == "all"
      && unifi_network.this["iot"].multicast_dns == true
      && unifi_network.this["default"].multicast_dns == false
    )
    error_message = "mdns.enabled_for = some must write the site block and set multicast_dns true on exactly the listed networks."
  }
}

run "mdns_all_leaves_every_networks_flag_unwritten" {
  command = plan

  variables {
    site_settings = {
      igmp_snooping_networks = ["iot"]
      mdns = {
        enabled_for = "all"
      }
    }
  }

  assert {
    condition     = unifi_setting.site.mdns.enabled_for == "all"
    error_message = "mdns.enabled_for = all must reach the site setting."
  }
}

run "rejects_an_unknown_mdns_enabled_for" {
  command = plan

  variables {
    site_settings = {
      mdns = { enabled_for = "most" }
    }
  }

  expect_failures = [var.site_settings]
}

run "rejects_an_unknown_mdns_mode" {
  command = plan

  variables {
    site_settings = {
      mdns = { enabled_for = "all", mode = "everything" }
    }
  }

  expect_failures = [var.site_settings]
}

run "rejects_mdns_some_without_networks" {
  command = plan

  variables {
    site_settings = {
      mdns = { enabled_for = "some" }
    }
  }

  expect_failures = [var.site_settings]
}

run "rejects_mdns_services_outside_custom_mode" {
  command = plan

  variables {
    site_settings = {
      mdns = { enabled_for = "all", predefined_services = ["google_chromecast"] }
    }
  }

  expect_failures = [var.site_settings]
}

run "rejects_an_mdns_network_that_does_not_exist" {
  command = plan

  variables {
    site_settings = {
      mdns = { enabled_for = "some", networks = ["lab"] }
    }
  }

  expect_failures = [unifi_setting.site]
}

# ---------------------------------------------------------------------------
# Internal-membership check: the fixture's policies name internal (so the data
# read exists) and every mocked network carries the id `net-mock`.

run "warns_when_a_custom_zone_network_is_still_in_internal" {
  command = plan

  override_data {
    target = data.unifi_firewall_zone.builtin["internal"]
    values = { id = "zone-internal", network_ids = ["net-elsewhere", "net-mock"] }
  }

  expect_failures = [check.custom_zones_left_internal]
}

run "passes_when_internal_holds_only_its_own_networks" {
  command = plan

  override_data {
    target = data.unifi_firewall_zone.builtin["internal"]
    values = { id = "zone-internal", network_ids = ["net-elsewhere"] }
  }

  assert {
    condition     = length(unifi_firewall_zone.this["iot"].network_ids) == 1
    error_message = "The clean case must plan with the check silent and the zone membership intact."
  }
}

# ---------------------------------------------------------------------------
# Switch ports: network keys resolve to ids, the nested groups default to the
# empty object the controller reads back, and the shape rules hold.

run "switch_ports_resolve_network_keys" {
  command = plan

  variables {
    switch_ports = {
      usw-7 = {
        device_mac        = "74:f9:2c:a6:a2:57"
        index             = 7
        name              = "Port 7"
        forward           = "customize"
        native_network    = "iot"
        tagged_vlan_mgmt  = "custom"
        excluded_networks = ["default"]
        poe_mode          = "off"
      }
    }
  }

  assert {
    condition = (
      unifi_device_port.this["usw-7"].native_networkconf_id == "net-mock"
      && contains(unifi_device_port.this["usw-7"].excluded_networkconf_ids, "net-mock")
      && unifi_device_port.this["usw-7"].op_mode == "switch"
      && unifi_device_port.this["usw-7"].poe_mode == "off"
    )
    error_message = "A switch port must resolve its network keys to ids and default op_mode to switch."
  }
}

run "rejects_a_switch_port_with_a_dashed_mac" {
  command = plan

  variables {
    switch_ports = { p = { device_mac = "74-f9-2c-a6-a2-57", index = 1 } }
  }

  expect_failures = [var.switch_ports]
}

run "rejects_a_switch_port_index_of_zero" {
  command = plan

  variables {
    switch_ports = { p = { device_mac = "74:f9:2c:a6:a2:57", index = 0 } }
  }

  expect_failures = [var.switch_ports]
}

run "rejects_an_unknown_forward_mode" {
  command = plan

  variables {
    switch_ports = { p = { device_mac = "74:f9:2c:a6:a2:57", index = 1, forward = "bogus" } }
  }

  expect_failures = [var.switch_ports]
}

run "rejects_an_unknown_tagged_vlan_mgmt" {
  command = plan

  variables {
    switch_ports = { p = { device_mac = "74:f9:2c:a6:a2:57", index = 1, tagged_vlan_mgmt = "none" } }
  }

  expect_failures = [var.switch_ports]
}

run "rejects_excluded_networks_outside_custom_tagging" {
  command = plan

  variables {
    switch_ports = { p = { device_mac = "74:f9:2c:a6:a2:57", index = 1, tagged_vlan_mgmt = "auto", excluded_networks = ["default"] } }
  }

  expect_failures = [var.switch_ports]
}

run "rejects_one_port_declared_twice" {
  command = plan

  variables {
    switch_ports = {
      a = { device_mac = "74:f9:2c:a6:a2:57", index = 1 }
      b = { device_mac = "74:F9:2C:A6:A2:57", index = 1 }
    }
  }

  expect_failures = [var.switch_ports]
}

run "rejects_a_switch_port_on_an_unknown_network" {
  command = plan

  variables {
    switch_ports = { p = { device_mac = "74:f9:2c:a6:a2:57", index = 1, native_network = "lab" } }
  }

  expect_failures = [unifi_device_port.this]
}

run "rejects_an_egress_rate_limit_without_kbps" {
  command = plan

  variables {
    switch_ports = { p = { device_mac = "74:f9:2c:a6:a2:57", index = 1, egress_rate_limit = { enabled = false } } }
  }

  expect_failures = [var.switch_ports]
}

run "rejects_an_egress_rate_limit_under_64_kbps" {
  command = plan

  variables {
    switch_ports = { p = { device_mac = "74:f9:2c:a6:a2:57", index = 1, egress_rate_limit = { enabled = true, kbps = 10 } } }
  }

  expect_failures = [var.switch_ports]
}
