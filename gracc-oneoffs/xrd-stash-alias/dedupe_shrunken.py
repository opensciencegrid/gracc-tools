#!/usr/bin/env python3
"""
Remove the original of each <family>-NNNNNN / <family>-NNNNNN_shrunken pair
that the ISM shrink action leaves behind.

The ISM shrink action writes <index>_shrunken and never deletes the source,
and without switch_aliases the read alias stays on the source.  This script
finishes the job in two separately-run phases:

  (no flag)    Report only.  Read-only: finds pairs and checks they hold the
               same data.
  --swap       Reversible.  For each verified pair: put a write block on the
               original, re-check the data, then in one atomic _aliases call
               add the read alias to the _shrunken copy and remove every alias
               from the original.
  --delete     Irreversible.  Delete originals that a previous --swap left in
               no alias, after re-checking the pair.  Needs --confirm DELETE.

A pair is "verified" only when all of these hold:
  * <index>_shrunken has index.resize.source.uuid == the original's uuid
  * the original is not the write index of any alias
  * the _shrunken copy's health is green
  * doc counts, min/max @timestamp and the sums of --checksum-fields match

Credentials come from OPENSEARCH_USER / OPENSEARCH_PASSWORD.

Examples:
  OPENSEARCH_USER=admin OPENSEARCH_PASSWORD=... python dedupe_shrunken.py --family xrd-cache
  ... python dedupe_shrunken.py --family xrd-cache --swap --only 000077,000078
  ... python dedupe_shrunken.py --family xrd-cache --delete --confirm DELETE --only 000077
"""

import argparse
import math
import os
import re
import sys
import time

import requests


class Cluster:
    def __init__(self, url, user, password, timeout):
        self.url = url.rstrip("/")
        self.s = requests.Session()
        self.s.auth = (user, password)
        self.timeout = timeout

    def req(self, method, path, **kw):
        r = self.s.request(method, f"{self.url}/{path.lstrip('/')}", timeout=self.timeout, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:500]}")
        return r.json()

    def get(self, path, **kw):
        return self.req("GET", path, **kw)


def find_pairs(c, family, only):
    names = [row["index"] for row in c.get(f"_cat/indices/{family}-*", params={"format": "json", "h": "index"})]
    orig_re = re.compile(rf"^{re.escape(family)}-(\d{{6}})$")
    present = set(names)
    pairs = []
    for n in sorted(names):
        m = orig_re.match(n)
        if m and f"{n}_shrunken" in present and (not only or m.group(1) in only):
            pairs.append((n, f"{n}_shrunken"))
    return pairs


def aliases_of(c, index):
    """{alias: is_write_index} for one index."""
    data = c.get(f"{index}/_alias")
    out = {}
    for _idx, v in data.items():
        for a, meta in v.get("aliases", {}).items():
            out[a] = bool(meta.get("is_write_index", False))
    return out


def settings_of(c, index):
    return c.get(f"{index}/_settings", params={"flat_settings": "true"})[index]["settings"]


def fingerprint(c, index, fields):
    """Doc count, @timestamp range and per-field sums: equal for identical copies."""
    aggs = {"mn": {"min": {"field": "@timestamp"}}, "mx": {"max": {"field": "@timestamp"}}}
    for f in fields:
        aggs[f"sum_{f}"] = {"sum": {"field": f}}
    r = c.req("POST", f"{index}/_search", json={"size": 0, "track_total_hits": True, "aggs": aggs})
    a = r["aggregations"]
    fp = {"docs": r["hits"]["total"]["value"], "min": a["mn"].get("value_as_string"), "max": a["mx"].get("value_as_string")}
    for f in fields:
        fp[f"sum({f})"] = a[f"sum_{f}"]["value"]
    return fp


def same_data(fo, fs):
    """Counts and time range must match exactly.  Sums come back as doubles, and
    past 2**53 a different shard count (3 vs 1) adds them in a different order,
    so allow a relative difference of 1e-12 there."""
    for k in fo:
        if k.startswith("sum("):
            if fo[k] is None or fs.get(k) is None or not math.isclose(fo[k], fs[k], rel_tol=1e-12):
                return False
        elif fo[k] != fs.get(k):
            return False
    return set(fo) == set(fs)


def check_pair(c, orig, shrunk, fields):
    """Return (ok, problems, info)."""
    problems = []
    so, ss = settings_of(c, orig), settings_of(c, shrunk)
    if ss.get("index.resize.source.uuid") != so.get("index.uuid"):
        problems.append(f"{shrunk} was not shrunk from this {orig} (resize.source.uuid "
                        f"{ss.get('index.resize.source.uuid')} != {so.get('index.uuid')})")
    ao = aliases_of(c, orig)
    if any(ao.values()):
        problems.append(f"{orig} is a write index: {ao}")
    health = c.get(f"_cluster/health/{shrunk}")["status"]
    if health != "green":
        problems.append(f"{shrunk} health is {health}")
    fo, fs = fingerprint(c, orig, fields), fingerprint(c, shrunk, fields)
    if not same_data(fo, fs):
        problems.append(f"data differs: {orig} {fo} vs {shrunk} {fs}")
    info = {"orig_aliases": ao, "shrunk_aliases": aliases_of(c, shrunk),
            "orig_write_block": so.get("index.blocks.write") == "true", "fingerprint": fo}
    return not problems, problems, info


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="https://gracc.opensciencegrid.org/q")
    p.add_argument("--family", required=True, help="index family, e.g. xrd-cache")
    p.add_argument("--read-alias", help="alias the _shrunken copy should carry (default: --family)")
    p.add_argument("--checksum-fields", default="size,bytes_hit_cache",
                   help="numeric fields whose sums must match (default: size,bytes_hit_cache)")
    p.add_argument("--only", help="comma-separated 6-digit numbers to limit the run to")
    p.add_argument("--swap", action="store_true", help="write-block originals and move aliases")
    p.add_argument("--delete", action="store_true", help="delete swapped originals")
    p.add_argument("--confirm", help="must be DELETE with --delete")
    p.add_argument("--pause", type=float, default=2.0, help="seconds between changing pairs")
    p.add_argument("--timeout", type=float, default=300)
    args = p.parse_args()

    if args.swap and args.delete:
        sys.exit("Run --swap and --delete as separate runs.")
    if args.delete and args.confirm != "DELETE":
        sys.exit("--delete needs --confirm DELETE")
    user, pw = os.environ.get("OPENSEARCH_USER"), os.environ.get("OPENSEARCH_PASSWORD")
    if not user or not pw:
        sys.exit("Set OPENSEARCH_USER and OPENSEARCH_PASSWORD.")

    read_alias = args.read_alias or args.family
    fields = [f for f in args.checksum_fields.split(",") if f]
    only = set(args.only.split(",")) if args.only else None
    c = Cluster(args.url, user, pw, args.timeout)
    mode = "DELETE" if args.delete else "SWAP" if args.swap else "REPORT (read-only)"
    pairs = find_pairs(c, args.family, only)
    print(f"{mode}: {len(pairs)} {args.family} pair(s)")

    done = skipped = 0
    waiting = 0
    for orig, shrunk in pairs:
        print(f"\n== {orig} / {shrunk}")
        ao = aliases_of(c, orig)
        if args.delete and ao:
            # cheap check first: an original that still has aliases hasn't been swapped yet
            print(f"   WAIT: {orig} still has aliases {sorted(ao)}; not swapped yet")
            waiting += 1
            continue
        if args.swap and not ao and read_alias in aliases_of(c, shrunk):
            print("   already swapped")
            continue
        ok, problems, info = check_pair(c, orig, shrunk, fields)
        fp = info["fingerprint"]
        print(f"   {fp['docs']:,} docs  {fp['min']} .. {fp['max']}")
        print(f"   original aliases {sorted(info['orig_aliases'])}  shrunken aliases {sorted(info['shrunk_aliases'])}"
              f"  original write block {info['orig_write_block']}")
        if not ok:
            for pr in problems:
                print(f"   SKIP: {pr}")
            skipped += 1
            continue

        if args.delete:
            if info["orig_aliases"]:
                print(f"   SKIP: {orig} still has aliases {sorted(info['orig_aliases'])}; run --swap first")
                skipped += 1
                continue
            if read_alias not in info["shrunk_aliases"]:
                print(f"   SKIP: {shrunk} is not in alias {read_alias}")
                skipped += 1
                continue
            try:
                r = c.req("DELETE", orig)
            except RuntimeError as e:
                # a cluster-event timeout may still be applied later; the next run re-reads state
                print(f"   RETRY LATER: delete of {orig} failed: {e}")
                waiting += 1
                time.sleep(args.pause)
                continue
            print(f"   deleted {orig}: {r}")
            done += 1
            time.sleep(args.pause)
            continue

        if not args.swap:
            steps = []
            if not info["orig_write_block"]:
                steps.append("write-block original")
            if read_alias not in info["shrunk_aliases"]:
                steps.append(f"add {read_alias} to {shrunk}")
            if info["orig_aliases"]:
                steps.append(f"remove {sorted(info['orig_aliases'])} from {orig}")
            steps.append(f"later: delete {orig}")
            print("   would: " + "; ".join(steps))
            done += 1
            continue

        # --swap
        if not info["orig_write_block"]:
            c.req("PUT", f"{orig}/_settings", json={"index.blocks.write": True})
            c.req("POST", f"{orig}/_refresh")  # make anything unrefreshed countable
            ok, problems, info = check_pair(c, orig, shrunk, fields)
            if not ok:
                print(f"   STOP after write block: {problems}")
                skipped += 1
                continue
            print("   write block set, data re-checked")
        actions = []
        if read_alias not in info["shrunk_aliases"]:
            actions.append({"add": {"index": shrunk, "alias": read_alias}})
        for a in sorted(info["orig_aliases"]):
            actions.append({"remove": {"index": orig, "alias": a}})
        if actions:
            try:
                r = c.req("POST", "_aliases", json={"actions": actions})
            except RuntimeError as e:
                # one _aliases call is atomic: either all of it applies (maybe later) or none
                print(f"   RETRY LATER: alias swap for {orig} failed: {e}")
                waiting += 1
                time.sleep(args.pause)
                continue
            print(f"   aliases: {actions} -> {r}")
        else:
            print("   aliases already swapped")
        done += 1
        time.sleep(args.pause)

    verb = {"DELETE": "deleted", "SWAP": "swapped"}.get(mode, "ready")
    print(f"\n{verb}: {done}  skipped: {skipped}" + (f"  waiting for swap: {waiting}" if waiting else ""))
    if skipped:
        sys.exit(1)
    if waiting:
        sys.exit(2)


if __name__ == "__main__":
    main()
