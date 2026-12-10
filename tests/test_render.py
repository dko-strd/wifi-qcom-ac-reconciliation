import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
NETWORK_SCRIPTS = (
    "wifi-qcom-ac-networks-worker",
    "wifi-qcom-ac-networks-worker-deploy",
    "wifi-qcom-ac-networks-reconcile",
)
LEGACY_SCRIPTS = (
    "wifi-qcom-ac-worker",
    "wifi-qcom-ac-worker-deploy",
    "wifi-qcom-ac-reconcile",
)
BASE_PROFILE = {
    "bridge": "bridge-lab",
    "uplink": "ether2",
    "dhcp_server": "dhcp-lab",
    "ssh_user": "lab-access",
    "cap_identities": ["CAP-LAB-01"],
}


class RenderTest(unittest.TestCase):
    def run_renderer(self, profile, *flags, succeeds=True):
        with tempfile.TemporaryDirectory() as work_dir:
            profile_path = Path(work_dir) / "profile.json"
            profile_path.write_text(json.dumps(profile), encoding="utf-8")
            output_path = Path(work_dir) / "output"
            result = subprocess.run(
                [sys.executable, str(ROOT / "render.py"), str(profile_path), str(output_path), *flags],
                capture_output=True,
                text=True,
                check=False,
            )
            if not succeeds:
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertTrue(result.stderr)
                self.assertFalse(output_path.exists(), "Invalid profiles must leave no installer")
                return {}
            self.assertEqual(result.returncode, 0, result.stderr)
            return {path.name: path.read_bytes() for path in output_path.iterdir()}

    def verify_installer(self, files, script_names):
        self.assertEqual(set(files), {"install.rsc", *(f"{name}.rsc" for name in script_names)})
        entries = re.findall(
            rb':local n "([^"]+)"\s+:local src \[:convert from=base64 to=raw "([^"]+)"\]',
            files["install.rsc"],
        )
        self.assertCountEqual([name.decode() for name, _ in entries], script_names)
        for name, payload in entries:
            source = files[f"{name.decode()}.rsc"]
            self.assertEqual(base64.b64decode(payload, validate=True), source)
            self.assertNotIn(b"@@", source)

    def verify_network_mapping(self, source, expected):
        # Compare the decoded configuration data without coupling to RouterOS variable names.
        payloads = re.findall(rb'from=base64 to=raw "([A-Za-z0-9+/=]+)"', source)
        objects = []
        for value in payloads:
            data = base64.b64decode(value, validate=True)
            if data.startswith(b"{"):
                objects.append(json.loads(data))
        self.assertIn(expected, objects)

    def test_example_profile_renders_network_scripts(self):
        profile = json.loads((ROOT / "profile.example.json").read_text(encoding="utf-8"))
        self.verify_installer(self.run_renderer(profile), NETWORK_SCRIPTS)

    def test_one_network_with_one_configuration_and_worker_digest(self):
        config = 'Warehouse "scanners" $5'
        profile = {**BASE_PROFILE, "networks": [{"vlan": 217, "configurations": [config]}]}
        files = self.run_renderer(profile)
        self.verify_installer(files, NETWORK_SCRIPTS)
        worker = files[f"{NETWORK_SCRIPTS[0]}.rsc"]
        reconcile = files[f"{NETWORK_SCRIPTS[2]}.rsc"]
        self.verify_network_mapping(reconcile, {config: 217})
        self.assertIn(hashlib.sha512(worker).hexdigest().encode(), reconcile)
        self.assertNotIn(b"/interface bridge filter", worker)

    def test_more_than_four_networks_with_shared_vlans_and_multiple_configurations(self):
        networks = [
            {"vlan": 120, "configurations": ["Office-2G", "Office-5G"]},
            {"vlan": 120, "configurations": ["Lab"]},
            {"vlan": 450, "configurations": ["Scanner"]},
            {"vlan": 310, "configurations": ["Training"]},
            {"vlan": 4094, "configurations": ["Conference"]},
        ]
        files = self.run_renderer({**BASE_PROFILE, "networks": networks})
        self.verify_network_mapping(
            files[f"{NETWORK_SCRIPTS[2]}.rsc"],
            {"Office-2G": 120, "Office-5G": 120, "Lab": 120, "Scanner": 450,
             "Training": 310, "Conference": 4094},
        )

    def test_dry_run_default_and_apply_opt_in(self):
        profile = {**BASE_PROFILE, "networks": [{"vlan": 217, "configurations": ["Warehouse"]}]}
        dry_run = self.run_renderer(profile)
        apply = self.run_renderer(profile, "--apply")
        for name in NETWORK_SCRIPTS[:2]:
            self.assertEqual(dry_run[f"{name}.rsc"], apply[f"{name}.rsc"])
        reconcile = f"{NETWORK_SCRIPTS[2]}.rsc"
        self.assertRegex(dry_run[reconcile], rb":local applyMode false\b")
        self.assertRegex(apply[reconcile], rb":local applyMode true\b")

    def test_rejects_empty_invalid_or_ambiguous_networks(self):
        invalid = {
            "empty network list": [],
            "network list is an object": {"vlan": 120, "configurations": ["Office"]},
            "network entry is an integer": [120],
            "empty configuration list": [{"vlan": 120, "configurations": []}],
            "configuration list is a string": [{"vlan": 120, "configurations": "Office"}],
            "configuration entry is an integer": [{"vlan": 120, "configurations": [42]}],
            "VLAN is a boolean": [{"vlan": True, "configurations": ["Office"]}],
            "VLAN is out of range": [{"vlan": 4095, "configurations": ["Office"]}],
            "configuration assigned to two VLANs": [
                {"vlan": 120, "configurations": ["Office"]},
                {"vlan": 121, "configurations": ["Office"]},
            ],
        }
        for case, networks in invalid.items():
            with self.subTest(case=case):
                self.run_renderer({**BASE_PROFILE, "networks": networks}, succeeds=False)

    def test_legacy_profile_installs_original_scripts_and_hotspot_policy(self):
        profile = {
            **BASE_PROFILE,
            "single_band_caps": [],
            "cfg_2ghz": "internal-2g",
            "cfg_5ghz": "internal-5g",
            "cfg_guest": "visitor",
            "cfg_hotspot": "hotspot",
            "cfg_owe": "hotspot-owe",
            "main_vlan": 120,
            "guest_vlan": 124,
            "hotspot_vlan": 128,
            "gateway_mac": "02:00:00:00:01:28",
            "gateway_ip": "192.0.2.1",
        }
        files = self.run_renderer(profile)
        self.verify_installer(files, LEGACY_SCRIPTS)
        worker = files[f"{LEGACY_SCRIPTS[0]}.rsc"]
        self.assertIn(b'/interface bridge filter', worker)
        self.assertIn(b'"hs128 VLAN IPv4 broadcast"', worker)
        self.assertIn(b'192.0.2.1/32', worker)


if __name__ == "__main__":
    unittest.main()
