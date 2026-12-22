# Solar-system map

Courier jump counts are computed from two generated files in this directory:

| File | Holds |
|---|---|
| `solar_systems.tsv` | the map |
| `solar_systems.provenance.json` | where the map came from, its size, and its hash |

**If they are missing,** the application still works: every jump count is unknown, and ingestion logs
one line saying so. Do not edit either file by hand.

## Generating them

From `app/backend/`:

```bash
pdm run generate-solar-system-map
pdm run pytest src/fastapi_app/tests/services/test_solar_system_map_acceptance.py
```

The script reads the current release of CCP's Static Data Export (SDE) at <https://sde.evetech.net>:
the release index, then the `mapSolarSystems` and `mapStargates` tables, about 1.6 MB in all. It needs
no configuration, and identifies itself as `solar-system-map-generator`, which names nobody. It writes
nothing if a request fails, a field is missing, the tables come from different releases, or any stargate
does not pair up with another.

Commit both files together, and only if the acceptance tests pass. Regenerate them when CCP changes
stargates or security status; an unchanged map produces an identical `solar_systems.tsv`. Only the
current and the previous release can be downloaded, so an old map cannot be rebuilt from its source.

To look at a map before replacing the one in use, add `--output /tmp/solar_systems.tsv`.

Reading from somewhere else means replacing `tools/route_graph/sde_source.py` and nothing after it.

## Format, version 1

`solar_systems.tsv` is UTF-8 with a header line, then one tab-separated row per solar system, in
ascending id order:

| Column | Meaning |
|---|---|
| `system_id` | EVE solar system id |
| `security_status` | true security, to the six decimals CCP publishes: high-sec is 0.45 and above |
| `neighbour_ids` | ids of the systems its stargates lead to, ascending, space-separated; empty when it has none |

Every link appears on both systems' rows, and every neighbour has a row of its own. Systems without
stargates are included, because a courier can start and end in one.

`solar_systems.provenance.json`:

| Key | Meaning |
|---|---|
| `format_version` | `1` |
| `source`, `source_version` | the origin of the data and its version: for the SDE, the release and its build number. Several releases can share a build number |
| `scope`, `complete` | what the map covers; only `"all"` is complete, and the loader refuses anything else |
| `generated_at` | when, in UTC |
| `system_count`, `connected_system_count`, `link_count` | rows, rows with neighbours, and two-way links |
| `content_sha256` | SHA-256 of `solar_systems.tsv` with `\n` line endings |

The loader (`fastapi_app/services/route_graph.py`) refuses the map if any of these rules is broken, or
if the counts or the hash disagree with the file. A checkout that converts line endings still loads.

The map records every stargate, Zarzakh's included. The search does not use Zarzakh (`30100000`) as a
through-route, because haulers cannot cross it; that rule lives in the loader's module, not in the data.

---

**Licence.** The two generated files are EVE Online game data from CCP. The repository's MIT licence
does not cover them: CCP's [developer licence agreement](https://developers.eveonline.com/license-agreement)
does, and it allows non-commercial use only.

EVE Online data © CCP hf. All rights reserved. "EVE", "EVE Online", "CCP", and all related logos and
images are trademarks or registered trademarks of CCP hf.
