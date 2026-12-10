# WiFi VLANs on MikroTik `wifi-qcom-ac` access points

On MikroTik `wifi-qcom-ac` hardware, CAPsMAN provisions the WLANs, but each CAP
needs a local bridge port with the right VLAN ID. A client can associate with
the SSID and still land on the wrong network if that port has the wrong PVID.
These scripts match CAPsMAN configurations to local interfaces by BSSID and
reconcile their bridge settings. [MikroTik WiFi documentation](https://help.mikrotik.com/docs/spaces/ROS/pages/224559120/WiFi)

## Define the WLANs

Copy the example on a workstation with Python 3.10 or later.

```sh
cp profile.example.json profile.local.json
```

Set the CAP bridge, tagged uplink, management DHCP server and SSH user in
`profile.local.json`. List the CAPs to manage in `cap_identities`. Under `networks`,
map each WLAN to a VLAN and list the **CAPsMAN configuration names** that
provision it. For example, two radio-specific office configurations can share a
VLAN while scanners use a separate one.

```json
"networks": [
  {"vlan": 120, "configurations": ["office-2g", "office-5g"]},
  {"vlan": 135, "configurations": ["warehouse-scanners"]}
]
```

One entry with one configuration is enough. Add entries for more WLANs or reuse
a VLAN ID across entries. List each configuration name once. If several radios
use that configuration, all matching BSSIDs get the same VLAN. Each selected CAP
must have every listed configuration bound at least once. For CAPs with different
sets of WLANs, run one profile at a time. Importing the next profile replaces
the controller's network scripts.

## Prepare the CAPs

Use RouterOS v7 and the matching `wifi-qcom-ac` package on each CAP. Enable
VLAN filtering on the CAP bridge and tag each managed VLAN on the uplink and
upstream trunk. The controller uses each CAP's identity and base MAC to find
its bound lease on the configured management DHCP server.

Configure key-based SSH for the controller account that runs the scripts.
Import its private key on CAPsMAN, confirm the CAP's SSH host key and authorize
the matching public key for `ssh_user` on the CAP. The scripts use the RouterOS
`read,write,test` policies. [MikroTik SSH documentation](https://manual.mikrotik.com/docs/management-tools/ssh/)

## Install and run

The renderer defaults to dry-run mode. To apply the profile, add `--apply`.
Use a new output directory for each render.

```sh
python3 render.py profile.local.json build/site
```

Upload the generated `install.rsc` to CAPsMAN and run these commands on the
controller. Import installs the controller scripts, deployment copies the worker
to the selected CAPs, and reconciliation runs it in the chosen mode.

```routeros
/import file-name=install.rsc
/system script run wifi-qcom-ac-networks-worker-deploy
/system script run wifi-qcom-ac-networks-reconcile
```

In apply mode, the worker creates or updates the bridge ports for the mapped
BSSIDs. It sets the PVID, enables ingress filtering and admits untagged and
priority-tagged frames. It can replace a datapath-created dynamic port with a
static port. WiFi interface names, bridge filters and portal policy remain under
site control.
