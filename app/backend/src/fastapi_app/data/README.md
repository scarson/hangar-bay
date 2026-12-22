# Solar-system map

Courier jump counts are computed from two generated files in this directory:

| File | Holds |
|---|---|
| `solar_systems.tsv` | the map |
| `solar_systems.provenance.json` | where the map came from, its size, and its hash |

**If they are missing, the full crawl has not been run yet.** The application works without them:
every jump count is unknown, and ingestion logs one line saying so. Do not edit either file by hand.

## Generating them

From `app/backend/`, with `ESI_USER_AGENT` set in the environment to a name and a contact CCP can
reach you on:

```bash
pdm run generate-solar-system-map --all
pdm run pytest src/fastapi_app/tests/services/test_solar_system_map_acceptance.py
```

The crawl makes about 22,500 requests to EVE's public ESI API. The script refuses to run without
`ESI_USER_AGENT`, and does not read it from `src/.env`. It saves its progress, so rerun the same
command after any interruption. If ESI asks it to slow down, it stops and says when to resume.

Commit both files together, and only if the acceptance tests pass. Regenerate them when CCP changes
stargates or security status; an unchanged map produces an identical `solar_systems.tsv`.

To try the script on a few systems, writing outside this directory:

```bash
pdm run generate-solar-system-map --constellation 20000020 --output /tmp/solar_systems.tsv
```

The application refuses a map made this way, because it is incomplete.

**CCP has removed the ESI routes this uses** from compatibility dates `2026-11-19` and later. The
script pins `2026-07-21`, where they still answer. If that stops working, write a replacement for
`tools/route_graph/esi_source.py` that reads CCP's Static Data Export (`mapSolarSystems` and
`mapStargates` at <https://sde.evetech.net>). Nothing below depends on the source.

## Format, version 1

`solar_systems.tsv` is UTF-8 with a header line, then one tab-separated row per solar system, in
ascending id order:

| Column | Meaning |
|---|---|
| `system_id` | EVE solar system id |
| `security_status` | true security, unrounded: high-sec is 0.45 and above |
| `neighbour_ids` | ids of the systems its stargates lead to, ascending, space-separated; empty when it has none |

Every link appears on both systems' rows, and every neighbour has a row of its own. Systems without
stargates are included, because a courier can start and end in one.

`solar_systems.provenance.json`:

| Key | Meaning |
|---|---|
| `format_version` | `1` |
| `source`, `source_version` | the origin of the data and its version: for ESI, the compatibility date |
| `scope`, `complete` | what was requested; only `"all"` is complete |
| `generated_at` | when, in UTC |
| `system_count`, `connected_system_count`, `link_count` | rows, rows with neighbours, and two-way links |
| `content_sha256` | SHA-256 of `solar_systems.tsv` with `\n` line endings |

The loader (`fastapi_app/services/route_graph.py`) refuses the map if any of these rules is broken, or
if the counts or the hash disagree with the file. A checkout that converts line endings still loads.

The map records every stargate, Zarzakh's included. The search does not use Zarzakh (`30100000`) as a
through-route, because haulers cannot cross it; that rule lives in the loader's module, not in the data.

---

EVE Online data © CCP hf. All rights reserved. "EVE", "EVE Online", "CCP", and all related logos and
images are trademarks or registered trademarks of CCP hf.
