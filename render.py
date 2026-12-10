#!/usr/bin/env python3
"""Render a site profile into three RouterOS script sources and an installer."""

import argparse
import base64
import hashlib
import ipaddress
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
# Names go straight into RouterOS strings and commands. Exclude quoting and scripting characters.
NAME = re.compile(r"[A-Za-z0-9._-]{1,63}")
MAC = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")
PLACEHOLDER = re.compile(r"@@([A-Z0-9_]+)@@")
COMMON_NAMES = ("bridge", "uplink", "dhcp_server", "ssh_user")
LEGACY_NAMES = ("cfg_2ghz", "cfg_5ghz", "cfg_guest", "cfg_hotspot", "cfg_owe")
VLANS = ("main_vlan", "guest_vlan", "hotspot_vlan")
COMMON_FIELDS = {*COMMON_NAMES, "cap_identities"}


def identities(profile, field):
    entries = profile[field]
    if not isinstance(entries, list) or not all(
        isinstance(item, str) and NAME.fullmatch(item) for item in entries
    ):
        raise ValueError(f"{field} must be an array of CAP identity names")
    if len(set(entries)) != len(entries):
        raise ValueError(f"{field} contains duplicate identities")
    return ",".join(entries)


def vlan_id(value, field):
    if type(value) is not int or not 1 <= value <= 4094:
        raise ValueError(f"{field} must be an integer from 1 to 4094")
    return value


def network_values(networks):
    if not isinstance(networks, list) or not networks:
        raise ValueError("networks must contain at least one WLAN")

    config_vlans = {}
    for index, network in enumerate(networks):
        field = f"networks[{index}]"
        if not isinstance(network, dict) or set(network) != {"vlan", "configurations"}:
            raise ValueError(f"{field} must contain vlan and configurations")
        vlan = vlan_id(network["vlan"], f"{field}.vlan")
        configs = network["configurations"]
        if not isinstance(configs, list) or not configs:
            raise ValueError(f"{field}.configurations must contain at least one CAPsMAN configuration")
        for config in configs:
            if not isinstance(config, str) or not config.strip() or not config.isprintable():
                raise ValueError(f"{field}.configurations must use nonempty, printable names")
            if config in config_vlans:
                raise ValueError(f"CAPsMAN configuration {config!r} is listed more than once")
            config_vlans[config] = vlan

    # Configuration names are RouterOS data and may contain spaces, quotes or dollar signs.
    payload = base64.b64encode(json.dumps(config_vlans, ensure_ascii=False).encode()).decode("ascii")
    return {"CONFIG_VLANS": f'[:deserialize from=json value=[:convert from=base64 to=raw "{payload}"]]'}


def profile_values(profile, apply):
    if not isinstance(profile, dict):
        raise ValueError("profile must be an object")
    generic = "networks" in profile
    legacy_fields = {*LEGACY_NAMES, *VLANS, "gateway_mac", "gateway_ip", "single_band_caps"}
    fields = COMMON_FIELDS | ({"networks"} if generic else legacy_fields)
    if set(profile) != fields:
        raise ValueError(f"profile must contain exactly these fields: {', '.join(sorted(fields))}")

    values = {"APPLY": "true" if apply else "false"}
    for field in COMMON_NAMES + (() if generic else LEGACY_NAMES):
        value = profile[field]
        if not isinstance(value, str) or not NAME.fullmatch(value):
            raise ValueError(f"{field} must be a name with letters, digits, dot, underscore or hyphen")
        values[field.upper()] = value

    values["CAP_IDENTITIES"] = identities(profile, "cap_identities")
    if not values["CAP_IDENTITIES"]:
        raise ValueError("cap_identities must include at least one explicitly selected CAP")
    if generic:
        return values | network_values(profile["networks"])

    # Earlier profiles also own interface names and hotspot filters. Keep their rendering intact.
    for field in VLANS:
        values[field.upper()] = str(vlan_id(profile[field], field))
    if len({profile[field] for field in VLANS}) != len(VLANS):
        raise ValueError("the managed VLAN IDs must be distinct")
    if len({profile[field] for field in LEGACY_NAMES}) != len(LEGACY_NAMES):
        raise ValueError("the five CAPsMAN configuration names must be distinct")

    values["SINGLE_BAND_CAPS"] = identities(profile, "single_band_caps")
    if not set(profile["single_band_caps"]) <= set(profile["cap_identities"]):
        raise ValueError("single_band_caps must be a subset of cap_identities")

    mac = profile["gateway_mac"]
    if (not isinstance(mac, str) or not MAC.fullmatch(mac)
            or int(mac[:2], 16) & 1 or mac == "00:00:00:00:00:00"):
        raise ValueError("gateway_mac must be a unicast MAC address")
    ip = profile["gateway_ip"]
    if not isinstance(ip, str):
        raise ValueError("gateway_ip must be an IPv4 string")
    values.update(GATEWAY_MAC=mac.upper(), GATEWAY_IP=str(ipaddress.IPv4Address(ip)))
    return values


def install_block(name, source):
    # Base64 carries literal RouterOS source through import, including dollar signs and newlines.
    encoded = base64.b64encode(source.encode("utf-8")).decode("ascii")
    return f'''    :local n "{name}"
    :local src [:convert from=base64 to=raw "{encoded}"]
    :if ([:typeof [:parse $src]] != "code") do={{:error ("Invalid script: " . $n)}}
    :local entry [/system script find where name=$n]
    :if ([:len $entry] > 1) do={{:error ("Duplicate script: " . $n)}}
    :if ([:len [/system script job find where script=$n]] > 0) do={{:error ("Script is running: " . $n)}}
    :if ([:len $entry] = 0) do={{
        /system script add name=$n source=$src policy=read,write,test
    }} else={{
        /system script set $entry source=$src
    }}
    :set entry [/system script find where name=$n]
    :if ([:len $entry] != 1) do={{:error ("Script missing after install: " . $n)}}
    :if ([/system script get $entry source] != $src) do={{:error ("Readback mismatch: " . $n)}}
    :put ("Installed " . $n)
'''


def render(profile, output, apply):
    values = profile_values(profile, apply)
    generic = "networks" in profile
    prefix = "wifi-qcom-ac-networks" if generic else "wifi-qcom-ac"
    worker = f"{prefix}-worker"
    values["WORKER_NAME"] = worker
    sources = {}
    for name in (worker, f"{worker}-deploy", f"{prefix}-reconcile"):
        template_name = "wifi-qcom-ac-worker-deploy" if name.endswith("-deploy") else name
        template = (ROOT / "templates" / f"{template_name}.rsc.in").read_text(encoding="utf-8")
        source = PLACEHOLDER.sub(lambda match: values[match.group(1)], template)
        sources[name] = source
        if generic and name == worker:
            # The controller checks this digest before it calls a worker with the new argument format.
            values["WORKER_SHA512"] = hashlib.sha512(source.encode()).hexdigest()

    output.mkdir(parents=True, exist_ok=False)
    for name, source in sources.items():
        (output / f"{name}.rsc").write_text(source, encoding="utf-8")
    blocks = (":do {\n" + install_block(name, source) + "}\n" for name, source in sources.items())
    (output / "install.rsc").write_text("".join(blocks), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("output", type=Path, help="new directory for generated files")
    parser.add_argument("--apply", action="store_true", help="enable write mode in the rendered reconciliation script")
    args = parser.parse_args()
    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        render(profile, args.output, args.apply)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
