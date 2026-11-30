# Uploading selected sectors to Meta Ads

This extension turns `output/selected.csv` into paused Meta campaigns and ad sets. It follows the
radius "bubble" approach and upload flow of
[CampaignLab/boundary-coverage](https://github.com/CampaignLab/boundary-coverage), written
independently for postcode sectors.

![Bubble targeting on synthetic sector shapes](figures/meta-bubbles-synthetic.png)

*Synthetic shapes, not real postcodes. Orange is the target, green circles are inclusions and hatched circles are exclusions.*

## Why bubbles rather than postcodes

Meta does not take postcode sectors (`W1J 8`) as a targeting key. UK postcode targeting appears
to work at district level (`W1J`) at most; confirm with Meta's Targeting Search API
(`type=adgeolocation`, `location_types=["zip"]`) for your account. Most premium sectors sit inside districts that are mostly not
premium: in the September 2026 run, 1,552 qualifying sectors fall across 1,015 districts, and
only 127 of those districts qualify in full. District targeting would mostly reach the cheaper
streets the analysis is designed to exclude.

Radius targeting is precise enough, but Meta's minimum radius is 1 km, which is larger than many
urban sectors. The pipeline handles this in four steps:

1. **Cluster.** Selected sectors that share a boundary are merged, using the committed adjacency
   graph, so neighbouring premium sectors share circles.
2. **Include.** Circles with radii between 1 and 80 km are chosen greedily. Each pick maximises newly
   covered target area minus a penalty for area outside the target.
3. **Exclude.** Circles placed outside the cluster carve spill back out. An exclusion is kept only if
   it removes at least 3 times more spill than target area, and never pushes coverage below 60%.
4. **Check.** A cluster is used only if its final precision is at least 60% (the share of reached
   area that is target) and its coverage is at least 60%. Clusters are packed into ad sets within
   Meta's 200-location limit. Clusters whose exclusions would cut into each other are never put in the
   same ad set, because Meta applies every exclusion in an ad set to every inclusion in it.

On a synthetic test city, clusters of 0.25 km² or more were almost all targetable, at a median
precision of 78 to 91% depending on size. Clusters under 0.25 km² usually are not, and they are
reported instead of forced through. Precision and coverage are measured by **area**, not people.
Meta's "recent location" signal is approximate too, so treat these as geometric screening numbers.

## Run it

First generate sector polygons, which are not committed because of their size:

```console
python wealth.py geography --output-dir output     # needs ONS downloads; writes output/sectors.geojson
python meta_targets.py --prefix "PS: "             # writes output/meta/
python examples/plot_bubbles.py                    # optional visual QA (requirements-figures.txt)
python meta_upload.py                              # dry run: writes output/meta/adsets/*.json
python meta_upload.py --estimate                   # asks Meta for audience size, creates nothing
python meta_upload.py --execute --daily-budget 500 # creates a PAUSED campaign and ad sets
```

`output/meta/` contains:

| File | Contents |
| --- | --- |
| `bubbles.csv` | One circle per row: `name` (ad set), `type`, `bubble` as `(lat, lng) +Nkm`, `cluster_id`. Same format as boundary-coverage, so either uploader can read it. |
| `clusters.csv` | Per cluster: sectors, area, circle counts, coverage, precision, spill and status (`ok`, `below_precision`, `below_coverage`, `no_bubble_meets_precision`). |
| `adsets.csv` | Exact coverage and precision for each ad set, with all its exclusions applied. |
| `bubbles.geojson` | Clusters and circles, for viewing in QGIS or geojson.io. |
| `targeting_run.json` | Parameters and headline counts. |
| `adsets/*.json`, `estimates.csv`, `uploads.json` | Upload payloads, reach estimates and created IDs. |

Useful options for `meta_targets.py`:

- `--min-precision` and `--min-coverage` (default 0.6 each) set the quality floors.
- `--group-by cluster` gives one ad set per cluster, the cleanest set-up for geo experiments.
  The default `area` groups by postcode area (`SW`, `W`); `all` pools everything.
- `--include-low-count` also targets sectors flagged with fewer than 20 sales.
- `--radius-step 0.5` allows half-kilometre radii.
- `--no-exclusions` turns off exclusion circles, for comparison.

## Meta credentials

Set these in the environment or a `.env` file (git-ignored). See `.env.example`.

```env
META_ACCESS_TOKEN=...      # long-lived user or system-user token with ads_management
META_AD_ACCOUNT_ID=123...  # with or without act_
META_API_VERSION=v24.0     # optional
```

The `FACEBOOK_ACCESS_TOKEN` and `FACEBOOK_ACCOUNT_ID` names from boundary-coverage also work. To get
a token, create an app at developers.facebook.com, open Graph API Explorer, request
`ads_management` and `business_management`, then extend the token in the Access Token Debugger.
For anything long-running, use a Business Manager system user token instead.

## What gets created

- One campaign per run: `OUTCOME_AWARENESS`, PAUSED, with no special ad category, using ad set budgets.
- One ad set per `name`: `REACH` optimisation, lowest-cost bidding, PAUSED, and a daily budget in
  the account currency's minor unit (500 = £5.00). Targeting is `custom_locations` with
  `location_types: ["home", "recent"]`, exclusions in `excluded_geo_locations`, ages 18+, and
  Advantage+ audience expansion switched off.
- No ads or creatives. Add those in Ads Manager, then switch on.

`uploads.json` records every ad set created. If some fail, re-run with `--campaign-id <id>`: only
the missing ad sets are retried. `--ad-set NAME` and `--limit N` let you start small.

## Rules this tool will not get around

- **Housing, employment and financial products** must be declared as Meta Special Ad Categories,
  which require at least a 15-mile radius and forbid postcode targeting. Sector-level bubbles are
  incompatible with them, so `meta_upload.py` refuses those categories. If the product is an estate
  agency, mortgage, insurance or similar, this approach is not available on Meta.
- **Politics** (`--special-ad-category ISSUES_ELECTIONS_POLITICS`) is allowed but needs an authorised
  advertiser and disclaimers in Meta.
- **Data terms.** Check [DATA_LICENSE.md](../DATA_LICENSE.md) and Meta's advertising policies
  before commercial use. A high local price premium is not evidence of demand. Run it as a
  measured test against matched control areas (see [product decisions](product-decisions.md)).
