# Removing the duplicate xrd-cache indices left by ISM shrink

Written 2026-12-11. The cleanup and the ISM policy change below were both done that day; see **Outcome** at the end.

## What is wrong

Until 2026-12-11, the `xrd-cache` ISM policy's `warm` state shrank each rolled-over index into `<index>_shrunken` (3 primaries become 1). It moved no aliases, and nothing deletes the source. So after each shrink:

| | Original `xrd-cache-NNNNNN` | Copy `xrd-cache-NNNNNN_shrunken` |
|---|---|---|
| Data | all of it | identical (same doc count, same `@timestamp` range) |
| Shards | 3 primaries × 2 copies | 1 primary × 2 copies |
| Aliases | `xrd-cache`, `xrd-cache-write` (not as write index) | none |
| ISM | `xrd-cache`, `warm`, waiting for `cold` at 90d | `xrd-cache` (matched by `ism_template`), stuck in `hot`: failed rollover, "Missing alias or not the write index" |

The originals have been removed by hand before. The audit log shows `admin` deleting them on 2025-10-28 (25 indices), 2025-11-05 (1), 2026-03-31 (14) and 2026-09-02 (36, through `000076`). `000001`–`000076` are now only `_shrunken`, in the `xrd-cache` alias and not in `xrd-cache-write`. That is the target state.

As of 2026-12-11, **40 pairs** have built up since then (`000077`–`000116`, Aug 15 – Dec 3 2026). The originals hold **1.85 TB** and **240 shard copies**, spread over all nine nodes (157–236 GB each). A new pair appears every few days.

`xrd-stash` has no pairs: its shrink step was removed in `ab1b5bd`.

## Before you start

- **Backups.** Snapshots to `red_s3` are failing; the newest real xrd snapshot is from 2026-11-06. A deleted original cannot be restored from a backup. The safety net is the `_shrunken` copy, so the script deletes an original only when the copy is proven identical. On 2026-12-11 Derek accepted deleting before the backups work again.
- **Readers.** Nothing was found reading xrd-cache on 2026-12-11 (no Grafana datasource, no transform, no Dashboards visualization, shard search counters flat). A mistake with the alias would not break a dashboard.
- **Cluster.** Check that it is green or settling, and that these indices are not relocating:
  ```bash
  curl -s -u "$OPENSEARCH_USER:$OPENSEARCH_PASSWORD" "https://gracc.opensciencegrid.org/q/_cluster/health?pretty"
  ```

## The script

`dedupe_shrunken.py` in this directory is a stricter version of `main.py`, the earlier xrd-stash "switch-a-roo". It reads credentials from `OPENSEARCH_USER` / `OPENSEARCH_PASSWORD`.

A pair is only touched when all of the following hold:

- the copy's `index.resize.source.uuid` equals the original's uuid, so it really was shrunk from that index
- the original is not the write index of any alias (the live `000117` never qualifies)
- the copy is green
- doc count, min/max `@timestamp`, `sum(size)` and `sum(bytes_hit_cache)` match

It runs in three separate modes:

| Mode | What it does | Reversible? |
|---|---|---|
| no flag | Report only | read-only |
| `--swap` | Write-block the original (29 of the 40 lack the block), refresh, re-check, then in one atomic `_aliases` call add `xrd-cache` to the copy and remove all aliases from the original | yes |
| `--delete --confirm DELETE` | Delete originals that are in no alias, after re-checking the pair | **no** |

Each pair takes about 25 s to check, so the 40 pairs take about 15 minutes per run. `--only 000077,000078` limits a run to specific pairs.

## Steps

```bash
cd gracc-oneoffs/xrd-stash-alias
export OPENSEARCH_USER=admin OPENSEARCH_PASSWORD=...   # admin password
```

1. **Report.** Every pair should end in `would: ...` and none in `SKIP`.
   ```bash
   venv/bin/python dedupe_shrunken.py --family xrd-cache
   ```
2. **Swap one pair, then look.**
   ```bash
   venv/bin/python dedupe_shrunken.py --family xrd-cache --swap --only 000077
   curl -s -u "$OPENSEARCH_USER:$OPENSEARCH_PASSWORD" "https://gracc.opensciencegrid.org/q/_cat/aliases/xrd-cache*?v" | grep 000077
   ```
   Expect `xrd-cache  xrd-cache-000077_shrunken` and no line for the original.
3. **Swap the rest.**
   ```bash
   venv/bin/python dedupe_shrunken.py --family xrd-cache --swap
   ```
   Then check that ingest still writes to `xrd-cache-000117` through `xrd-cache-write`. That alias should now hold only `000117`, plus any index rolled over since that hasn't been shrunk yet.
4. **Wait a day.** Until the delete, step 3 can be undone (below).
5. **Delete one, then the rest.**
   ```bash
   venv/bin/python dedupe_shrunken.py --family xrd-cache --delete --confirm DELETE --only 000077
   venv/bin/python dedupe_shrunken.py --family xrd-cache --delete --confirm DELETE
   ```
6. **Check.** No original `xrd-cache-0000NN` should remain below `000117`, and disk use should drop by about 1.85 TB:
   ```bash
   curl -s -u "$OPENSEARCH_USER:$OPENSEARCH_PASSWORD" "https://gracc.opensciencegrid.org/q/_cat/indices/xrd-cache-*?h=index&s=index" | grep -v _shrunken
   curl -s -u "$OPENSEARCH_USER:$OPENSEARCH_PASSWORD" "https://gracc.opensciencegrid.org/q/_cat/allocation?v"
   ```

### Undoing step 3 (before any delete)

For each swapped pair, put the aliases back and lift the write block:

```bash
curl -s -u "$OPENSEARCH_USER:$OPENSEARCH_PASSWORD" -XPOST "https://gracc.opensciencegrid.org/q/_aliases" -H 'Content-Type: application/json' -d '{"actions":[
  {"remove":{"index":"xrd-cache-000077_shrunken","alias":"xrd-cache"}},
  {"add":{"index":"xrd-cache-000077","alias":"xrd-cache"}},
  {"add":{"index":"xrd-cache-000077","alias":"xrd-cache-write"}}]}'
```

The write block is harmless to leave: these indices are never written to again.

## ISM now moves the aliases and deletes the original (applied 2026-12-11)

`gracc-terraform/resources/xrd-cache-ilm.json` was changed and applied with a targeted apply (`terraform apply -target=opensearch_ism_policy.xrd-cache` from a saved plan). The policy is now `hot` → `warm` → `delete_original`:

1. `warm` (7 days after rollover): `shrink` with `"aliases": [{"xrd-cache": {}}]`, so the `_shrunken` copy joins the read alias.
2. `warm`, next action: an `alias` action removes `xrd-cache` and `xrd-cache-write` from the original.
3. `delete_original` (8 days after rollover): `delete` removes the original. This replaced the old `cold` state, which only made the original read-only. The one-day gap leaves time to notice a bad copy. If the shrink or alias step fails, ISM never moves on, so nothing is deleted.

The `_shrunken` copies can't reach `delete_original`: they're stuck in `hot` on a failed rollover ("Missing alias or not the write index").

Notes:

- **Why not `switch_aliases`.** The cluster runs OpenSearch / index-management 2.11.1, which rejects `switch_aliases` in a shrink ("Invalid field: [switch_aliases] found in ShrinkAction"). The two actions above are the 2.11 equivalent. Before applying, they were checked by creating and deleting a throwaway policy with no `ism_template`.
- **Brief double alias.** Between the two actions, both indices sit in `xrd-cache` for about one ISM run (minutes). Queries through the alias would double-count in that window. Nothing read xrd-cache as of 2026-12-11.
- **No check like the script's.** ISM deletes once the shrink and alias steps complete. It doesn't compare record counts or field sums the way `dedupe_shrunken.py` does.
- **Which indices use it.** New indices pick up the new version through `ism_template`. `xrd-cache-000117`, the write index on 2026-12-11, was moved with `POST _plugins/_ism/change_policy/xrd-cache-000117` (`include: [{state: hot}]`), once for each of the two changes. The 40 existing originals had already shrunk, so they keep the old version and need the `--swap` step above.
- **Terraform drift.** The file also dropped `force_merge` / `replica_count` from `warm`. ISM never kept them, so the file now matches the live policy. The remaining planned change is `schema_version`, which the live policy doesn't echo back (xrd-stash shows the same).
- **First real test.** `000117` rolls over at 20 GB primary or 30 days, then shrinks 7 days later. After that shrink, check that `xrd-cache-000117_shrunken` is in `xrd-cache` and the original is in no alias. A day later, check that the original is gone:
  ```bash
  curl -s -u "$OPENSEARCH_USER:$OPENSEARCH_PASSWORD" "https://gracc.opensciencegrid.org/q/_cat/aliases/xrd-cache*?v" | grep 000117
  curl -s -u "$OPENSEARCH_USER:$OPENSEARCH_PASSWORD" "https://gracc.opensciencegrid.org/q/_plugins/_ism/explain/xrd-cache-000117?pretty"
  ```

The other option considered was to stop shrinking by creating 1-shard indices.

## Optional: a 1-year lifetime

Adding a delete state to `xrd-cache` would not reach the `_shrunken` copies, because they are stuck in a failed `hot` state. A 1-year lifetime needs its own small policy. For example, `xrd-cache-shrunken` with a single state that moves to `delete` at `min_index_age: 365d`. The existing copies would be moved to it with `POST _plugins/_ism/remove/xrd-cache-*_shrunken`, then `POST _plugins/_ism/add/xrd-cache-*_shrunken`. On 2026-12-11 that would delete 28 indices (1.02 TB). `min_index_age` counts from when the copy was made, which is a few weeks after its newest record.

## Outcome (2026-12-11)

The swap and delete ran on 2026-12-11 between 17:27 and 18:04 CST (23:27–00:04 UTC). The deletes ran alongside the swap: a pass every 30 s deleted any original that was already out of every alias.

- **All 40 originals deleted** (`000077`–`000116`). Their `_shrunken` copies are all green, in `xrd-cache`, and have the original's record count.
- **xrd-cache shrank from 6.85 TB to 5.01 TB on disk**, and the cluster has 240 fewer shard copies (about 27 per node; about 695 per node afterwards). Cluster disk use went from 56.43 TB to 54.83 TB while ingest kept writing.
- **Only the live `xrd-cache-000117` remains unshrunk.** It is the write index of `xrd-cache-write` and now runs the policy version with `delete_original`.

The script stopped safely twice; neither stop changed or deleted anything wrongly:

1. **Floating-point rounding.** `sum(size)` on `000093` differed in the 17th digit between the original (3 shards) and the copy (1 shard), because doubles past 2**53 depend on the order they're added in. The pair was skipped untouched. The script now allows a 1e-12 relative difference on sums; counts and time range still have to match exactly.
2. **Cluster-manager timeout.** One `_aliases` call returned 503 (`failed to process cluster event (index-aliases) within 30s`) and never applied. The script now reports such calls as retry-later instead of exiting. The second swap run used a 10 s pause between pairs.

One delete returned `acknowledged: false` but went through; it is gone.
