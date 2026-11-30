"""Create paused Meta campaigns and ad sets from bubble targeting CSVs.

Mirrors CampaignLab/boundary-coverage's meta_upload.py: one campaign per run and
one ad set per ``name`` in the bubbles CSV, with inclusion circles in
``geo_locations.custom_locations`` and exclusion circles in
``excluded_geo_locations``. Everything is created PAUSED.

Safety defaults:
- dry run unless --execute: writes the exact ad set payloads for review;
- --estimate asks Meta for audience size without creating anything;
- refuses housing, employment and financial special ad categories, which
  forbid postcode and small-radius targeting.

Credentials come from the environment or a local .env file:
META_ACCESS_TOKEN (or FACEBOOK_ACCESS_TOKEN) and META_AD_ACCOUNT_ID (or
FACEBOOK_ACCOUNT_ID). Optional: META_API_VERSION.
"""

import argparse
import csv
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import requests

DEFAULT_API_VERSION = "v24.0"
LOCATION_LIMIT = 200
MIN_RADIUS_KM, MAX_RADIUS_KM = 1.0, 80.0
RESTRICTED_CATEGORIES = {"HOUSING", "EMPLOYMENT", "CREDIT", "FINANCIAL_PRODUCTS_SERVICES"}
ALLOWED_CATEGORIES = {"NONE", "ISSUES_ELECTIONS_POLITICS"}
BUBBLE = re.compile(r"\(\s*([-0-9.]+),\s*([-0-9.]+)\)\s*\+(\d+(?:\.\d+)?)km")


class MetaApiError(RuntimeError):
    pass


# ---------------------------------------------------------------- inputs

def load_env(path=Path(".env")):
    """Minimal .env reader: KEY=VALUE lines; existing environment wins."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def parse_bubbles(path):
    """Return {ad_set_name: (inclusions, exclusions)} with (lat, lng, radius_km) tuples."""
    groups = {}
    with open(path, newline="", encoding="utf-8") as handle:
        for line, row in enumerate(csv.DictReader(handle), start=2):
            match = BUBBLE.fullmatch(row["bubble"].strip())
            if not match:
                raise ValueError(f"Line {line}: invalid bubble {row['bubble']!r}")
            lat, lng, radius = (float(v) for v in match.groups())
            if not (-90 <= lat <= 90 and -180 <= lng <= 180):
                raise ValueError(f"Line {line}: coordinates out of range")
            if not MIN_RADIUS_KM <= radius <= MAX_RADIUS_KM:
                raise ValueError(f"Line {line}: radius {radius} km outside Meta's 1-80 km range")
            kind = (row.get("type") or "inclusion").strip().lower()
            if kind not in {"inclusion", "exclusion"}:
                raise ValueError(f"Line {line}: type must be inclusion or exclusion")
            inclusions, exclusions = groups.setdefault(row["name"], ([], []))
            (exclusions if kind == "exclusion" else inclusions).append((lat, lng, radius))
    if not groups:
        raise ValueError(f"No bubbles found in {path}")
    for name, (inclusions, exclusions) in groups.items():
        if not inclusions:
            raise ValueError(f"Ad set {name!r} has exclusions but no inclusions")
        if len(inclusions) > LOCATION_LIMIT or len(exclusions) > LOCATION_LIMIT:
            raise ValueError(f"Ad set {name!r} exceeds Meta's {LOCATION_LIMIT}-location limit")
    return groups


def location(lat, lng, radius_km):
    return {"latitude": round(lat, 6), "longitude": round(lng, 6),
            "radius": radius_km, "distance_unit": "kilometer"}


def build_targeting(inclusions, exclusions, age_min=18, age_max=None):
    spec = {
        "geo_locations": {
            "custom_locations": [location(*b) for b in inclusions],
            "location_types": ["home", "recent"],
        },
        "age_min": age_min,
        # Keep Meta from widening the audience beyond what we specify.
        "targeting_automation": {"advantage_audience": 0},
    }
    if age_max:
        spec["age_max"] = age_max
    if exclusions:
        # Meta does not accept location_types "recent" for exclusions.
        spec["excluded_geo_locations"] = {"custom_locations": [location(*b) for b in exclusions]}
    return spec


def campaign_payload(name, objective, special_category):
    payload = {
        "name": name, "objective": objective, "status": "PAUSED",
        "special_ad_categories": [] if special_category == "NONE" else [special_category],
        # Ad-set budgets, not campaign budget; required to be explicit on recent API versions.
        "is_adset_budget_sharing_enabled": False,
    }
    if special_category != "NONE":
        payload["special_ad_category_country"] = ["GB"]
    return payload


def ad_set_payload(name, campaign_id, targeting, daily_budget, optimization_goal="REACH"):
    return {
        "name": name, "campaign_id": campaign_id, "status": "PAUSED",
        "daily_budget": daily_budget, "billing_event": "IMPRESSIONS",
        "optimization_goal": optimization_goal, "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
        "targeting": targeting,
    }


# ---------------------------------------------------------------- API

class GraphClient:
    def __init__(self, access_token, account_id, version=DEFAULT_API_VERSION, session=None):
        if not access_token or not account_id:
            raise ValueError("Set META_ACCESS_TOKEN and META_AD_ACCOUNT_ID (or the FACEBOOK_* names)")
        self.token = access_token
        self.account = account_id if str(account_id).startswith("act_") else f"act_{account_id}"
        self.base = f"https://graph.facebook.com/{version}"
        self.session = session or requests.Session()

    def _encode(self, params):
        return {k: v if isinstance(v, str) else json.dumps(v) for k, v in params.items()}

    def _call(self, method, path, params):
        params = {**self._encode(params), "access_token": self.token}
        try:
            if method == "GET":
                response = self.session.get(f"{self.base}/{path}", params=params, timeout=60)
            else:
                response = self.session.post(f"{self.base}/{path}", data=params, timeout=60)
        except requests.RequestException as error:  # never echo URLs carrying the token
            raise MetaApiError(f"{method} {path} failed: {type(error).__name__}") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code >= 400 or "error" in body:
            error = body.get("error", {})
            detail = error.get("error_user_msg") or error.get("message") or response.text[:300]
            raise MetaApiError(f"{method} {path} -> HTTP {response.status_code}: {detail} "
                               f"(code {error.get('code')}, subcode {error.get('error_subcode')})")
        return body

    def create_campaign(self, payload):
        return self._call("POST", f"{self.account}/campaigns", payload)["id"]

    def create_ad_set(self, payload):
        return self._call("POST", f"{self.account}/adsets", payload)["id"]

    def estimate(self, targeting, optimization_goal="REACH"):
        body = self._call("GET", f"{self.account}/delivery_estimate",
                          {"targeting_spec": targeting, "optimization_goal": optimization_goal})
        data = (body.get("data") or [{}])[0]
        return data.get("estimate_mau_lower_bound"), data.get("estimate_mau_upper_bound")


# ---------------------------------------------------------------- command

def slug(name):
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower() or "ad-set"


def run(args, client_factory=None):
    if args.special_ad_category in RESTRICTED_CATEGORIES:
        raise ValueError(
            f"{args.special_ad_category} ads must target at least a 15-mile radius and cannot use "
            "postcodes, so sector-level bubbles would be rejected. Do not use this tool for them.")
    groups = parse_bubbles(args.file)
    if args.ad_set:
        missing = set(args.ad_set) - set(groups)
        if missing:
            raise ValueError(f"Unknown ad set names: {sorted(missing)}")
        groups = {k: v for k, v in groups.items() if k in set(args.ad_set)}
    if args.limit:
        groups = dict(list(groups.items())[:args.limit])

    out = Path(args.out_dir)
    (out / "adsets").mkdir(parents=True, exist_ok=True)
    campaign_name = (args.campaign_name if args.campaign_name.startswith(args.prefix)
                     else f"{args.prefix}{args.campaign_name}")
    campaign = campaign_payload(campaign_name, args.objective, args.special_ad_category)
    specs = {}
    for name, (inclusions, exclusions) in groups.items():
        targeting = build_targeting(inclusions, exclusions, args.age_min, args.age_max)
        full_name = name if name.startswith(args.prefix) else f"{args.prefix}{name}"
        specs[name] = ad_set_payload(full_name, "<campaign_id>", targeting,
                                     args.daily_budget, args.optimization_goal)
        (out / "adsets" / f"{slug(name)}.json").write_text(json.dumps(specs[name], indent=2),
                                                         encoding="utf-8")
    print(f"Prepared {len(specs)} ad set payloads in {out / 'adsets'}", flush=True)

    client = None
    if args.estimate or args.execute:
        load_env()
        factory = client_factory or GraphClient
        client = factory(os.getenv("META_ACCESS_TOKEN") or os.getenv("FACEBOOK_ACCESS_TOKEN"),
                         os.getenv("META_AD_ACCOUNT_ID") or os.getenv("FACEBOOK_ACCOUNT_ID"),
                         os.getenv("META_API_VERSION", DEFAULT_API_VERSION))

    if args.estimate:
        rows = []
        for name, payload in specs.items():
            try:
                low, high = client.estimate(payload["targeting"], args.optimization_goal)
                rows.append({"ad_set": name, "estimate_low": low, "estimate_high": high, "error": ""})
                print(f"  {name}: {low:,}-{high:,} people" if low is not None else f"  {name}: no estimate")
            except MetaApiError as error:
                rows.append({"ad_set": name, "estimate_low": "", "estimate_high": "", "error": str(error)})
                print(f"  {name}: {error}")
        with open(out / "estimates.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=["ad_set", "estimate_low", "estimate_high", "error"])
            writer.writeheader()
            writer.writerows(rows)

    if not args.execute:
        print("Dry run: nothing created. Re-run with --execute to create PAUSED campaign and ad sets.")
        return {"campaign": campaign, "ad_sets": specs}

    manifest_path = out / "uploads.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else []
    campaign_id = args.campaign_id
    if not campaign_id:
        campaign_id = client.create_campaign(campaign)
        print(f"Created PAUSED campaign {campaign_name!r}: {campaign_id}")
    done = {m["ad_set"] for m in manifest if m.get("campaign_id") == campaign_id and m.get("ad_set_id")}
    failures = 0
    for name, payload in specs.items():
        if name in done:
            print(f"  skip {name}: already uploaded to this campaign")
            continue
        payload = {**payload, "campaign_id": campaign_id}
        record = {"ad_set": name, "campaign_id": campaign_id,
                  "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        try:
            record["ad_set_id"] = client.create_ad_set(payload)
            geo = payload["targeting"]
            print(f"  created {payload['name']}: {record['ad_set_id']} "
                  f"({len(geo['geo_locations']['custom_locations'])} in, "
                  f"{len(geo.get('excluded_geo_locations', {}).get('custom_locations', []))} out)")
        except MetaApiError as error:
            failures += 1
            record["error"] = str(error)
            print(f"  FAILED {name}: {error}")
        manifest.append(record)
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Done: {len(specs) - failures - len(done & set(specs))} created, {failures} failed. "
          f"Review in Ads Manager; everything is PAUSED.")
    if failures:
        raise MetaApiError(f"{failures} ad sets failed; see {manifest_path}. Re-run with "
                           f"--campaign-id {campaign_id} to retry only those.")
    return {"campaign_id": campaign_id, "manifest": manifest}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--file", type=Path, default=Path("output/meta/bubbles.csv"))
    parser.add_argument("--out-dir", type=Path, default=Path("output/meta"))
    parser.add_argument("--prefix", default="", help="prefix for campaign and ad set names")
    parser.add_argument("--campaign-name", default="Postcode Signals geo test")
    parser.add_argument("--campaign-id", help="add ad sets to an existing campaign (also resumes)")
    parser.add_argument("--objective", default="OUTCOME_AWARENESS")
    parser.add_argument("--optimization-goal", default="REACH")
    parser.add_argument("--special-ad-category", default="NONE",
                        choices=sorted(ALLOWED_CATEGORIES | RESTRICTED_CATEGORIES))
    parser.add_argument("--daily-budget", type=int, default=500,
                        help="per ad set, in the account currency's minor unit (500 = £5.00)")
    parser.add_argument("--age-min", type=int, default=18)
    parser.add_argument("--age-max", type=int)
    parser.add_argument("--ad-set", action="append", help="only this ad set name (repeatable)")
    parser.add_argument("--limit", type=int, help="only the first N ad sets")
    parser.add_argument("--estimate", action="store_true", help="fetch Meta audience estimates")
    parser.add_argument("--execute", action="store_true", help="actually create PAUSED objects")
    args = parser.parse_args(argv)
    if args.daily_budget < 1:
        parser.error("--daily-budget must be positive")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        run(args)
    except (ValueError, OSError, MetaApiError) as error:
        raise SystemExit(f"Error: {error}") from None


if __name__ == "__main__":
    main()
