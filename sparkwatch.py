#!/usr/bin/env python3
"""
sparkwatch - Spark Name expiry watcher for Firo.

Spark Names are rented, not owned: every name has a `validUntil` block
height, and when the chain passes it the name lapses and anyone can
register it. Short names cost up to 1,000 FIRO per year, yet no wallet
warns the owner before expiry. sparkwatch does:

    sparkwatch check @sparky          # one name, human readable
    sparkwatch watch names.json       # a watchlist of your names
    sparkwatch scan --days 30         # every name on the network expiring soon
    sparkwatch ics names.json         # calendar file with reminder alarms

It talks only to your own firod over JSON-RPC (the same cookie auth as
firo-cli). It never handles keys and never sends transactions: it only
reads `getsparknamedata`, `getsparknames` and `getblockcount`.

Exit codes (for cron / scripts):
    0  every watched name is comfortably valid
    1  at least one name is inside the warning window
    2  at least one name is critical or already expired / not found

Constants are taken from the Firo consensus code, not guessed:
  * block target: 24 blocks/hour (src/sparkname.cpp, nBlockPerYear =
    365*24*24 = 210240 blocks per year) -> 150 seconds per block.
  * renewal fee per year by name length (src/chainparams.cpp,
    standardSparkNamesFee): 1 char 1000 FIRO, 2 chars 100 FIRO,
    3-5 chars 10 FIRO, 6-20 chars 1 FIRO.

MIT licensed. Author: boyavenue-s.
"""

import argparse
import base64
import json
import os
import sys
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone

BLOCK_SECONDS = 150                     # 24 blocks per hour
BLOCKS_PER_YEAR = 365 * 24 * 24         # 210240, consensus constant
SECONDS_PER_DAY = 86400

# Renewal fee in FIRO per year, indexed by name length (0 unused).
FEE_PER_YEAR = [None, 1000, 100, 10, 10, 10] + [1] * 15

STATUS_OK = "OK"
STATUS_WARN = "WARN"
STATUS_CRITICAL = "CRITICAL"
STATUS_EXPIRED = "EXPIRED"
STATUS_NOT_FOUND = "NOT FOUND"


def fee_per_year(name):
    """Renewal fee in FIRO/year for a Spark Name, from consensus rules."""
    n = len(name)
    if n < 1 or n > 20:
        return None
    return FEE_PER_YEAR[n]


def classify(blocks_left, warn_days=30, critical_days=7):
    """Map blocks remaining to a status string."""
    if blocks_left < 0:
        return STATUS_EXPIRED
    days_left = blocks_left * BLOCK_SECONDS / SECONDS_PER_DAY
    if days_left <= critical_days:
        return STATUS_CRITICAL
    if days_left <= warn_days:
        return STATUS_WARN
    return STATUS_OK


def expiry_estimate(now, blocks_left):
    """Estimated wall-clock expiry. Block times vary; this is an estimate."""
    return now + timedelta(seconds=blocks_left * BLOCK_SECONDS)


class RpcError(Exception):
    pass


class Node:
    """Minimal JSON-RPC client for firod (urllib, cookie or user/pass auth)."""

    def __init__(self, url, user=None, password=None, cookie_file=None, timeout=15):
        self.url = url
        self.timeout = timeout
        self._auth = None
        if cookie_file:
            user, password = self._read_cookie(cookie_file)
        if user is not None:
            raw = ("%s:%s" % (user, password or "")).encode()
            self._auth = "Basic " + base64.b64encode(raw).decode()
        self._id = 0

    @staticmethod
    def _read_cookie(path):
        try:
            with open(path, "r") as f:
                content = f.read().strip()
        except OSError as e:
            raise RpcError("cannot read RPC cookie file %s: %s" % (path, e))
        if ":" not in content:
            raise RpcError("RPC cookie file %s has unexpected format" % path)
        user, password = content.split(":", 1)
        return user, password

    def call(self, method, params=None):
        self._id += 1
        payload = json.dumps({
            "jsonrpc": "1.0",
            "id": "sparkwatch-%d" % self._id,
            "method": method,
            "params": params or [],
        }).encode()
        req = urllib.request.Request(self.url, data=payload,
                                     headers={"Content-Type": "application/json"})
        if self._auth:
            req.add_header("Authorization", self._auth)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode()).get("error", {}).get("message", "")
            except Exception:
                pass
            raise RpcError("node returned HTTP %s for %s%s" %
                           (e.code, method, (": " + detail) if detail else ""))
        except (urllib.error.URLError, OSError) as e:
            raise RpcError("cannot reach node at %s: %s" % (self.url, e))
        if body.get("error"):
            raise RpcError("node error for %s: %s" % (method, body["error"].get("message")))
        return body.get("result")


class OfflineSource:
    """Read name data from a saved JSON file instead of a node.

    Accepts either the raw result of `getsparknames` (a list of
    {name, address, validUntil, additionalInfo}) plus a tip height, in
    the form {"tip": 1234567, "names": [...]}, or a bare list with the
    tip given separately.
    """

    def __init__(self, path, tip=None):
        with open(path, "r") as f:
            data = json.load(f)
        if isinstance(data, dict):
            self.tip = data.get("tip", tip)
            entries = data.get("names", [])
        else:
            self.tip = tip
            entries = data
        if self.tip is None:
            raise RpcError("offline file has no tip height; pass --tip")
        self._by_name = {}
        for e in entries:
            self._by_name[e["name"].lower()] = e
        self._all = entries

    def get_tip(self):
        return self.tip

    def get_name(self, name):
        e = self._by_name.get(name.lower())
        if e is None:
            return None
        return {"address": e.get("address", ""),
                "validUntil": e.get("validUntil", 0),
                "additionalInfo": e.get("additionalInfo", "")}

    def get_all(self):
        return self._all


class ExplorerSource:
    """Read the registry from a public block explorer's API
    (default: explorer.firo.org, `GET /api/sparknames`).

    Convenient and needs no node, but note the trade-off: looking up a
    single name tells the explorer which name you care about. The bulk
    `scan` endpoint reveals nothing (it downloads the whole registry).
    For quietly watching your own names, prefer your own node.
    """

    def __init__(self, base="https://explorer.firo.org", timeout=20):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self._all = None
        self._tip = None

    def _get(self, path):
        req = urllib.request.Request(self.base + path,
                                     headers={"User-Agent": "sparkwatch"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode())
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise RpcError("explorer request %s failed: %s" % (path, e))

    def get_tip(self):
        if self._tip is None:
            self._tip = int(self._get("/api/status?q=getBlockCount")["info"]["blocks"])
        return self._tip

    def get_all(self):
        if self._all is None:
            self._all = self._get("/api/sparknames")
        return self._all

    def get_name(self, name):
        for e in self.get_all():
            if e["name"].lower() == name.lower():
                return {"address": e.get("address", ""),
                        "validUntil": e.get("validUntil", 0),
                        "additionalInfo": e.get("additionalInfo", "")}
        return None


class NodeSource:
    def __init__(self, node):
        self.node = node

    def get_tip(self):
        return self.node.call("getblockcount")

    def get_name(self, name):
        r = self.node.call("getsparknamedata", [name])
        if not r or not r.get("address"):
            return None
        return r

    def get_all(self):
        return self.node.call("getsparknames", [False]) or []


def build_record(name, data, tip, now, warn_days, critical_days):
    """Turn raw name data into a display/computation record."""
    if data is None:
        return {"name": name, "found": False, "status": STATUS_NOT_FOUND,
                "address": "", "valid_until": None, "blocks_left": None,
                "days_left": None, "expiry_est": None,
                "fee_per_year": fee_per_year(name)}
    valid_until = int(data["validUntil"])
    blocks_left = valid_until - tip
    status = classify(blocks_left, warn_days, critical_days)
    return {
        "name": name,
        "found": True,
        "status": status,
        "address": data.get("address", ""),
        "valid_until": valid_until,
        "blocks_left": blocks_left,
        "days_left": blocks_left * BLOCK_SECONDS / SECONDS_PER_DAY,
        "expiry_est": expiry_estimate(now, blocks_left).isoformat(),
        "fee_per_year": fee_per_year(name),
    }


def worst_exit_code(records):
    code = 0
    for r in records:
        if r["status"] in (STATUS_CRITICAL, STATUS_EXPIRED, STATUS_NOT_FOUND):
            code = max(code, 2)
        elif r["status"] == STATUS_WARN:
            code = max(code, 1)
    return code


def fmt_record(r):
    if not r["found"]:
        return "@%-20s NOT FOUND (not registered, or already lapsed and removed)" % r["name"]
    fee = ("%s FIRO/yr" % r["fee_per_year"]) if r["fee_per_year"] is not None else "?"
    return ("@%-20s %-8s valid until block %d  (%d blocks, ~%.1f days, est. %s)  renew %s"
            % (r["name"], r["status"], r["valid_until"], r["blocks_left"],
               r["days_left"], r["expiry_est"][:10], fee))


def make_ics(records, now):
    """iCalendar with one event per name on its estimated expiry date,
    plus display alarms 30, 14 and 7 days before."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//sparkwatch//EN"]
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    for r in records:
        if not r["found"]:
            continue
        exp = datetime.fromisoformat(r["expiry_est"])
        day = exp.strftime("%Y%m%d")
        lines += [
            "BEGIN:VEVENT",
            "UID:sparkwatch-%s-%d@sparkwatch" % (r["name"], r["valid_until"]),
            "DTSTAMP:%s" % stamp,
            "DTSTART;VALUE=DATE:%s" % day,
            "SUMMARY:Spark Name @%s expires (block %d)" % (r["name"], r["valid_until"]),
            "DESCRIPTION:Renew @%s before block %d. Renewal fee %s FIRO per year. "
            "Estimate based on 150s blocks; check the real height before acting."
            % (r["name"], r["valid_until"], r["fee_per_year"]),
        ]
        for days in (30, 14, 7):
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY",
                      "TRIGGER:-P%dD" % days,
                      "DESCRIPTION:@%s expires in about %d days" % (r["name"], days),
                      "END:VALARM"]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def load_watchlist(path):
    with open(path, "r") as f:
        data = json.load(f)
    if isinstance(data, dict):
        return [str(n).lstrip("@") for n in data.get("names", [])]
    return [str(n).lstrip("@") for n in data]


def make_source(args):
    if args.from_json:
        return OfflineSource(args.from_json, tip=args.tip)
    if args.explorer:
        return ExplorerSource(args.explorer_url)
    cookie = args.cookie_file
    if not cookie and not args.rpc_user:
        default = os.path.expanduser(os.path.join(args.datadir, ".cookie"))
        if os.path.exists(default):
            cookie = default
    node = Node(args.rpc_url, user=args.rpc_user, password=args.rpc_password,
                cookie_file=cookie)
    return NodeSource(node)


def collect(source, names, warn_days, critical_days):
    tip = source.get_tip()
    now = datetime.now(timezone.utc)
    return [build_record(n, source.get_name(n), tip, now, warn_days, critical_days)
            for n in names], tip


def main(argv=None):
    p = argparse.ArgumentParser(prog="sparkwatch",
                                description="Spark Name expiry watcher for Firo")
    p.add_argument("--rpc-url", default="http://127.0.0.1:8888")
    p.add_argument("--rpc-user", default=None)
    p.add_argument("--rpc-password", default=None)
    p.add_argument("--cookie-file", default=None)
    p.add_argument("--datadir", default="~/.firo",
                   help="used to find .cookie when no auth is given")
    p.add_argument("--from-json", default=None,
                   help="offline mode: read getsparknames output from a JSON file")
    p.add_argument("--explorer", action="store_true",
                   help="read the registry from a public explorer API instead of a node")
    p.add_argument("--explorer-url", default="https://explorer.firo.org",
                   help="explorer base URL used with --explorer")
    p.add_argument("--tip", type=int, default=None,
                   help="chain tip height for offline mode (or inside the JSON file)")
    p.add_argument("--warn-days", type=int, default=30)
    p.add_argument("--critical-days", type=int, default=7)
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="check one or more names")
    c.add_argument("names", nargs="+")

    w = sub.add_parser("watch", help="check every name in a watchlist JSON file")
    w.add_argument("file")

    s = sub.add_parser("scan", help="list all network names expiring within --days")
    s.add_argument("--days", type=int, default=30)

    i = sub.add_parser("ics", help="write an .ics calendar for a watchlist")
    i.add_argument("file")
    i.add_argument("-o", "--output", default="sparkwatch.ics")

    args = p.parse_args(argv)
    try:
        source = make_source(args)
        if args.cmd == "check":
            names = [n.lstrip("@") for n in args.names]
            records, tip = collect(source, names, args.warn_days, args.critical_days)
        elif args.cmd in ("watch", "ics"):
            names = load_watchlist(args.file)
            records, tip = collect(source, names, args.warn_days, args.critical_days)
            if args.cmd == "ics":
                now = datetime.now(timezone.utc)
                with open(args.output, "w", newline="") as f:
                    f.write(make_ics(records, now))
                print("wrote %s (%d names, tip %d)" % (args.output, len(records), tip))
                return worst_exit_code(records)
        elif args.cmd == "scan":
            tip = source.get_tip()
            now = datetime.now(timezone.utc)
            limit_blocks = args.days * SECONDS_PER_DAY // BLOCK_SECONDS
            records = []
            for e in source.get_all():
                r = build_record(e["name"], e, tip, now,
                                 args.warn_days, args.critical_days)
                if r["blocks_left"] is not None and r["blocks_left"] <= limit_blocks:
                    records.append(r)
            records.sort(key=lambda r: r["blocks_left"])
    except (RpcError, OSError, ValueError) as e:
        print("sparkwatch: %s" % e, file=sys.stderr)
        return 3

    if args.json:
        print(json.dumps({"tip": tip, "names": records}, indent=2))
    else:
        print("chain tip: %d" % tip)
        for r in records:
            print(fmt_record(r))
        if args.cmd == "scan":
            print("%d name(s) expiring within %d days" % (len(records), args.days))
    return worst_exit_code(records)


if __name__ == "__main__":
    sys.exit(main())
