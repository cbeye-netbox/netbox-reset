#!/usr/bin/env python3
"""Inventory a NetBox instance over its REST API and, on request, delete its data.

Default run: count every object type and write the result to a JSON file.
Nothing is deleted unless --delete is given and the target host is confirmed.

Deleted with --delete: every object under the apps in --apps
(default: dcim, ipam, circuits, virtualization, vpn, wireless, tenancy).
Never deleted: users, groups, permissions, API tokens, tags, custom fields,
webhooks and everything else outside those apps.

Needs Python 3.6 or later. Uses the standard library only.
"""

import argparse
import datetime
import getpass
import json
import os
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0"
DEFAULT_APPS = "dcim,ipam,circuits,virtualization,vpn,wireless,tenancy"

# Apps are emptied in this order. Objects in earlier apps point at objects in
# later ones, so this order keeps the number of refused deletes low. The order
# is a speed-up only: refused deletes are retried in the next pass.
APP_ORDER = ["vpn", "wireless", "circuits", "virtualization", "ipam", "dcim", "tenancy"]

# Endpoints that are emptied first inside their app, for the same reason.
EARLY = [
    "dcim/cables",
    "dcim/virtual-chassis",
    "dcim/devices",
    "dcim/racks",
    "dcim/locations",
    "dcim/sites",
    "ipam/ip-addresses",
    "ipam/prefixes",
    "ipam/vlans",
    "virtualization/virtual-machines",
    "virtualization/clusters",
]


# Kept by --keep-device-types, together with every dcim/*-templates endpoint.
LIBRARY = ["dcim/manufacturers", "dcim/device-types", "dcim/module-types", "dcim/module-type-profiles"]


class ApiError(Exception):
    def __init__(self, status, message):
        prefix = "HTTP %s" % status if status else "Connection error"
        Exception.__init__(self, "%s: %s" % (prefix, message))
        self.status = status
        self.message = message


class Client(object):
    def __init__(self, base_url, token, ssl_context, timeout, use_env_proxy):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # v2 tokens (NetBox 4.5 and later) start with "nbt_" and use Bearer.
        scheme = "Bearer" if token.startswith("nbt_") else "Token"
        self.headers = {
            "Authorization": "%s %s" % (scheme, token),
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "netbox-reset/%s" % VERSION,
        }
        handlers = [urllib.request.HTTPSHandler(context=ssl_context)]
        if not use_env_proxy:
            handlers.append(urllib.request.ProxyHandler({}))
        self.opener = urllib.request.build_opener(*handlers)

    def url(self, path):
        if path.startswith("http://") or path.startswith("https://"):
            # NetBox builds absolute URLs from the request. Keep only the path,
            # so the scheme and host given on the command line always win.
            parts = urllib.parse.urlsplit(path)
            path = parts.path + ("?" + parts.query if parts.query else "")
            return self.base_url_root() + path
        return self.base_url + "/" + path.lstrip("/")

    def base_url_root(self):
        parts = urllib.parse.urlsplit(self.base_url)
        return "%s://%s" % (parts.scheme, parts.netloc)

    def request(self, method, path, body=None):
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.url(path), data=data, method=method, headers=self.headers)
        try:
            resp = self.opener.open(req, timeout=self.timeout)
            raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            raise ApiError(exc.code, describe_error(raw))
        except (urllib.error.URLError, socket.timeout, ssl.SSLError, ConnectionError) as exc:
            reason = getattr(exc, "reason", exc)
            raise ApiError(0, str(reason))
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ApiError(resp.getcode(), "response is not JSON; is %s the NetBox API?" % self.base_url)

    def get(self, path):
        return self.request("GET", path)


def describe_error(raw):
    text = raw.decode("utf-8", "replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text[:300]
    if isinstance(data, dict):
        for key in ("detail", "error", "message"):
            if key in data:
                return str(data[key])[:500]
    return json.dumps(data)[:500]


def discover(client, app):
    """Return {endpoint-name: path} for one app, or {} when the app is absent."""
    try:
        listing = client.get("/api/%s/" % app)
    except ApiError as exc:
        if exc.status == 404:
            return {}
        raise
    if not isinstance(listing, dict):
        return {}
    return dict((name, "/api/%s/%s/" % (app, name)) for name in listing)


def count(client, path, warnings):
    """Return the object count, or None when the endpoint is not a list."""
    try:
        data = client.get(path + "?limit=1&brief=1")
    except ApiError as exc:
        if exc.status in (401, 403):
            warnings.append("%s: %s" % (path, exc))
        return None
    if isinstance(data, dict) and isinstance(data.get("count"), int):
        return data["count"]
    return None


def inventory(client, apps, warnings=None):
    """Return an ordered list of (key, path, count) for the given apps."""
    rows = []
    if warnings is None:
        warnings = []
    for app in apps:
        endpoints = discover(client, app)
        for name in sorted(endpoints):
            total = count(client, endpoints[name], warnings)
            if total is not None:
                rows.append(("%s/%s" % (app, name), endpoints[name], total))
    return rows


def other_apps(client, scope):
    """Apps on this instance that are outside the delete scope."""
    root = client.get("/api/")
    names = sorted(root) if isinstance(root, dict) else []
    return [n for n in names if n not in scope and n not in ("plugins", "status", "authentication-check", "schema")]


def all_ids(client, path):
    ids = []
    url = path + "?limit=1000&brief=1"
    while url:
        page = client.get(url)
        ids.extend(item["id"] for item in page.get("results", []))
        url = page.get("next")
    return ids


def delete_ids(client, path, ids, batch_size, stats):
    """Delete ids in batches. Return (deleted, last_error)."""
    deleted = 0
    last_error = None
    position = 0
    size = batch_size
    while position < len(ids):
        batch = ids[position:position + size]
        try:
            client.request("DELETE", path, [{"id": i} for i in batch])
            deleted += len(batch)
            position += len(batch)
            stats["requests"] += 1
        except ApiError as exc:
            stats["requests"] += 1
            last_error = exc
            if exc.status in (0, 500, 502, 503, 504) and size > 1:
                # Timeout or server error: the batch was too big. Retry smaller.
                size = max(1, size // 2)
                continue
            if exc.status in (401, 403, 405):
                # Not allowed for this token, or the endpoint is read-only.
                return deleted, exc
            # Refused, usually because other objects still point at these.
            # Skip the batch; a later pass retries it.
            position += len(batch)
    return deleted, last_error


def delete_order(rows, keep):
    def rank(row):
        key = row[0]
        app = key.split("/")[0]
        app_rank = APP_ORDER.index(app) if app in APP_ORDER else len(APP_ORDER)
        early_rank = EARLY.index(key) if key in EARLY else len(EARLY)
        return (app_rank, early_rank, key)
    return sorted((r for r in rows if r[0] not in keep), key=rank)


def run_delete(client, apps, keep, batch_size, max_passes):
    """Delete until nothing is left or no pass makes progress. Return leftovers."""
    stats = {"requests": 0}
    errors = {}
    read_only = set()
    single = False
    for number in range(1, max_passes + 1):
        rows = [r for r in inventory(client, apps) if r[2] > 0 and r[0] not in read_only]
        todo = delete_order(rows, keep)
        if not todo:
            break
        size = 1 if single else batch_size
        print("\nPass %d (%s), %d object types left" % (number, "one by one" if single else "batches of %d" % size, len(todo)))
        progress = 0
        for key, path, total in todo:
            ids = all_ids(client, path)
            deleted, error = delete_ids(client, path, ids, size, stats)
            progress += deleted
            if error is not None and error.status == 405:
                read_only.add(key)
                errors.pop(key, None)
            elif error is not None and deleted < len(ids):
                errors[key] = str(error)
            else:
                errors.pop(key, None)
            if not ids:
                print("  %-45s already removed together with their parent objects" % key)
                continue
            note = "" if deleted == len(ids) else "  (%d not deleted yet)" % (len(ids) - deleted)
            print("  %-45s %7d deleted%s" % (key, deleted, note))
        if progress == 0:
            if single:
                break
            # A batch is refused as a whole when one object in it is still in
            # use. Try the remaining objects one at a time before giving up.
            single = True
    return errors, read_only, stats


def print_table(title, rows, keep=()):
    print("\n" + title)
    shown = [r for r in rows if r[2] > 0]
    if not shown:
        print("  (no objects)")
        return 0
    for key, _path, total in shown:
        print("  %-45s %9d%s" % (key, total, "   kept (--keep)" if key in keep else ""))
    total = sum(r[2] for r in shown)
    print("  %-45s %9d" % ("TOTAL", total))
    return total


def write_report(directory, host, label, payload):
    stamp = datetime.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    name = "netbox-inventory-%s-%s-%s.json" % (host, label, stamp)
    path = os.path.join(directory, name)
    with open(path, "w") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return path


def rows_to_dict(rows):
    return dict((key, total) for key, _path, total in rows)


def read_token(args):
    if args.token_file:
        with open(args.token_file) as handle:
            return handle.read().strip()
    token = os.environ.get("NETBOX_TOKEN", "").strip()
    if token:
        return token
    if sys.stdin.isatty():
        return getpass.getpass("NetBox API token: ").strip()
    sys.exit("No token. Set NETBOX_TOKEN, use --token-file, or run in a terminal to be prompted.")


def build_ssl_context(args):
    if args.insecure:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    if args.ca_file:
        return ssl.create_default_context(cafile=args.ca_file)
    return ssl.create_default_context()


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Inventory a NetBox instance and, with --delete, remove its DCIM/IPAM data.",
        epilog="The API token is read from NETBOX_TOKEN, --token-file, or a prompt. "
               "It is never taken from the command line, so it stays out of the shell history.",
    )
    parser.add_argument("--url", default=os.environ.get("NETBOX_URL"),
                        help="NetBox base URL, for example https://netbox.example.com (or set NETBOX_URL)")
    parser.add_argument("--token-file", help="file that holds the API token")
    parser.add_argument("--ca-file", help="PEM file with the CA or self-signed certificate to trust")
    parser.add_argument("--insecure", action="store_true", help="skip TLS certificate verification")
    parser.add_argument("--use-env-proxy", action="store_true",
                        help="honour http_proxy/https_proxy (default: connect directly)")
    parser.add_argument("--apps", default=DEFAULT_APPS,
                        help="comma-separated apps to inventory and delete (default: %(default)s)")
    parser.add_argument("--keep", default="",
                        help="comma-separated endpoints to leave alone, for example dcim/manufacturers,dcim/device-types")
    parser.add_argument("--keep-device-types", action="store_true",
                        help="keep the hardware library: manufacturers, device types, module types and their templates")
    parser.add_argument("--report-dir", default=".", help="directory for the JSON reports (default: current directory)")
    parser.add_argument("--delete", action="store_true", help="delete the data after the inventory")
    parser.add_argument("--confirm-host", help="skip the prompt: must equal the host name in --url")
    parser.add_argument("--batch-size", type=int, default=50, help="objects per delete request (default: %(default)s)")
    parser.add_argument("--timeout", type=int, default=300, help="seconds to wait per request (default: %(default)s)")
    parser.add_argument("--max-passes", type=int, default=25, help=argparse.SUPPRESS)
    parser.add_argument("--version", action="version", version="netbox-reset " + VERSION)
    args = parser.parse_args(argv)
    if not args.url:
        parser.error("--url is required (or set NETBOX_URL)")
    if not args.url.startswith(("http://", "https://")):
        parser.error("--url must start with http:// or https://")
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")
    return args


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    apps = [a.strip() for a in args.apps.split(",") if a.strip()]
    keep = set(k.strip().strip("/") for k in args.keep.split(",") if k.strip())
    host = urllib.parse.urlsplit(args.url).hostname or "netbox"

    if not os.path.isdir(args.report_dir):
        sys.exit("Report directory does not exist: %s" % args.report_dir)

    client = Client(args.url, read_token(args), build_ssl_context(args), args.timeout, args.use_env_proxy)

    try:
        status = client.get("/api/status/")
    except ApiError as exc:
        sys.exit("Request to the NetBox API at %s failed\n  %s" % (args.url, exc))
    netbox_version = status.get("netbox-version", "unknown") if isinstance(status, dict) else "unknown"
    print("Target:  %s" % args.url)
    print("NetBox:  %s" % netbox_version)

    warnings = []
    try:
        in_scope = inventory(client, apps, warnings)
        outside = inventory(client, other_apps(client, apps))
    except ApiError as exc:
        sys.exit("Inventory failed: %s" % exc)
    if warnings:
        print("\nThe token may not read these endpoints, so the inventory is incomplete:")
        for line in warnings:
            print("  " + line)
        if args.delete:
            sys.exit("Refusing to delete with an incomplete inventory. Use a token that can view all in-scope objects.")

    if args.keep_device_types:
        keep.update(key for key, _p, _t in in_scope if key in LIBRARY or
                    (key.startswith("dcim/") and key.endswith("-templates")))
    unknown = sorted(k for k in keep if k not in rows_to_dict(in_scope))
    if unknown:
        sys.exit("--keep names endpoints that do not exist on this instance: %s" % ", ".join(unknown))

    to_delete = sum(total for key, _p, total in in_scope if key not in keep)
    print_table("In scope (%s):" % ", ".join(apps), in_scope, keep)
    print_table("Outside the scope, never deleted by this script:", outside)

    payload = {
        "tool": "netbox-reset " + VERSION,
        "target": args.url,
        "netbox_version": netbox_version,
        "taken_at_utc": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "apps_in_scope": apps,
        "kept_endpoints": sorted(keep),
        "in_scope": rows_to_dict(in_scope),
        "outside_scope": rows_to_dict(outside),
        "warnings": warnings,
    }
    before = write_report(args.report_dir, host, "before" if args.delete else "inventory", payload)
    print("\nInventory written to %s" % before)

    if not args.delete:
        print("Inventory only. Nothing was deleted. Add --delete to remove the in-scope objects.")
        return 0

    if to_delete == 0:
        print("Nothing to delete.")
        return 0

    print("\nAbout to delete %d objects from %s. This cannot be undone." % (to_delete, args.url))
    if args.confirm_host is not None:
        answer = args.confirm_host
    elif sys.stdin.isatty():
        answer = input("Type the host name (%s) to continue: " % host)
    else:
        sys.exit("Not a terminal. Use --confirm-host %s to run without a prompt." % host)
    if answer.strip() != host:
        sys.exit("Host name does not match. Nothing was deleted.")

    try:
        errors, read_only, stats = run_delete(client, apps, keep, args.batch_size, args.max_passes)
        after_rows = inventory(client, apps)
    except ApiError as exc:
        sys.exit("Stopped during deletion: %s\nRun the script again to see what is left." % exc)

    left = [r for r in after_rows if r[2] > 0 and r[0] not in keep]
    payload_after = dict(payload)
    payload_after.update({
        "taken_at_utc": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "in_scope": rows_to_dict(after_rows),
        "delete_requests": stats["requests"],
        "errors": errors,
    })
    payload_after.pop("outside_scope", None)
    after = write_report(args.report_dir, host, "after", payload_after)

    print_table("In scope after deletion:", after_rows, keep)
    print("\nResult written to %s" % after)
    if not left:
        print("Done. All in-scope objects are deleted.")
        return 0

    print("\nNot everything could be deleted:")
    for key, _path, total in left:
        reason = errors.get(key)
        if reason is None and key in read_only:
            reason = "the API does not allow deleting this type directly"
        print("  %-45s %7d left   %s" % (key, total, reason or ""))
    if keep:
        print("Objects that kept endpoints still use cannot be deleted. Check --keep.")
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. Run the script again to see what is left.")
