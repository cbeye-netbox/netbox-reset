# NetBox reset script

`netbox_reset.py` counts every object in a NetBox instance over the REST API and writes the result to a JSON file. With `--delete` it then removes the DCIM and IPAM data, so the instance can be reused for a new start.

## What it deletes and what it keeps

Deleted with `--delete`: every object under these apps.

| App | Examples |
|---|---|
| `dcim` | sites, regions, locations, racks, devices, interfaces, cables, device types, manufacturers, device roles, platforms |
| `ipam` | prefixes, IP addresses, ranges, VLANs, VLAN groups, VRFs, route targets, aggregates, RIRs, ASNs |
| `circuits` | providers, circuits, circuit types |
| `virtualization` | clusters, virtual machines, VM interfaces |
| `vpn`, `wireless` | tunnels, L2VPNs, wireless LANs and links |
| `tenancy` | tenants, tenant groups, contacts |

Never deleted: users, groups, permissions, API tokens, tags, custom fields, webhooks, saved filters, and anything else outside those apps.

Not handled:

- The change log. Each deleted object adds one change log entry.
- Branches other than main.
- Diode's own database and custom object instances.

## Requirements

- Python 3.6 or later. No extra packages. On RHEL 8 without `python3`, run it with `/usr/libexec/platform-python`.
- Network access to the NetBox URL.
- An API token with write access, from a user who may view and delete all objects in the apps above. A superuser token is the simplest choice.

## Before you delete

The delete cannot be undone. Take a database dump first, as described in [Backup and Restore in Depth](https://netboxlabs.com/docs/enterprise/nbe-backups/).

## Usage

Give the token through the environment, so it stays out of the shell history:

```bash
read -rs NETBOX_TOKEN && export NETBOX_TOKEN
```

Step 1, inventory only. Nothing is deleted:

```bash
python3 netbox_reset.py --url https://netbox.example.com
```

Step 2, delete. The script shows the inventory again and asks you to type the host name:

```bash
python3 netbox_reset.py --url https://netbox.example.com --delete
```

To keep the hardware library (manufacturers, device types, module types and their templates):

```bash
python3 netbox_reset.py --url https://netbox.example.com --delete --keep-device-types
```

Each run writes a JSON report to the current directory: `...-inventory-...` for step 1, and `...-before-...` plus `...-after-...` for step 2.

## TLS and proxies

- If NetBox uses a certificate your system does not trust, pass it with `--ca-file /path/to/cert.crt`. The host name in `--url` must be in the certificate's subjectAltName.
- `--insecure` skips certificate verification. Use it only on a network you trust.
- The script connects directly and ignores `http_proxy` and `https_proxy`. Add `--use-env-proxy` if NetBox is only reachable through the proxy.

## Options

| Option | Meaning |
|---|---|
| `--url` | NetBox base URL. Can also be set as `NETBOX_URL`. |
| `--token-file` | Read the token from a file. Without it the script uses `NETBOX_TOKEN` or prompts. |
| `--apps` | Apps to inventory and delete. Default: `dcim,ipam,circuits,virtualization,vpn,wireless,tenancy`. |
| `--keep` | Endpoints to leave alone, for example `dcim/platforms,ipam/rirs`. |
| `--keep-device-types` | Keep the hardware library. |
| `--delete` | Delete after the inventory. |
| `--confirm-host` | Give the host name here to run without the prompt. |
| `--report-dir` | Where the JSON reports go. |
| `--batch-size` | Objects per delete request. Default 50. Lower it if requests time out. |
| `--timeout` | Seconds to wait per request. Default 300. |

## How the delete works

NetBox refuses to delete an object that others still point at, for example a site that still has racks. The script therefore works in passes. In each pass it tries every object type, skips what NetBox refuses, and tries again in the next pass. It stops when nothing is left or when a pass deletes nothing.

Exit codes: `0` when everything in scope is gone (or for an inventory run), `2` when objects are left, `1` for any other failure. If objects are left, the script lists them with the reason NetBox gave. Running it again is safe.

## How it was tested

Tested on 2026-12-17 against NetBox 4.5.10 in Docker, loaded with the public NetBox demo dataset (6,042 in-scope objects):

- Inventory, with a v1 and a v2 API token.
- Delete with `--keep-device-types`, then a full delete. Both ended with zero objects left in scope. Users, tokens and tags were unchanged.
- The full delete was run under Python 3.6.
- `--ca-file`, `--insecure`, a wrong host name, a wrong token and a wrong confirmation.

Not tested: a NetBox Enterprise instance, enabled plugins, large datasets, and a token with limited permissions.
