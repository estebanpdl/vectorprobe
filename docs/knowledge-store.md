# Shared model knowledge

Vectorprobe keeps public OpenRouter endpoint information under
`~/.vectorprobe/knowledge/catalog/`. This directory and its files are private
to the current user. The catalog is separate from provider credentials.
Validation, cost estimation and fixture campaigns can use the catalog offline.
They do not create a catalog when none exists.

## Refresh the catalog

```sh
vectorprobe refresh-models study.toml
vectorprobe refresh-models
```

Use the first command to fetch only the OpenRouter models named in the study.
It replaces their endpoint listings while keeping the other models and their
original retrieval dates. It leaves the study directory unchanged.

The second command rebuilds the catalog from the public model index. It
selects literal model IDs that accept and return text, excluding routing and
search aliases. Models with no public endpoints are omitted. This can make
many requests. Both commands request the model index, the zero data retention
listing and one endpoint listing per selected model. They send no prompts or
credentials. Add `--json` to get the file path, UTC timestamp and counts of
refreshed models and endpoints.

A successful refresh saves a new `openrouter-<UTC>.json` snapshot. The
`current` file points to it by filename, timestamp and SHA-256 digest.
Vectorprobe writes the snapshot before replacing the pointer. An interrupted
download leaves the previous selection intact. Older files remain available.
A missing or damaged file referenced by `current` stops planning with a
diagnostic. A full refresh can rebuild a damaged catalog. Fix unsafe
permissions before trying again.

## Check which facts a campaign used

For a new plan, a matching shared listing takes precedence. When it has no
entry for the model, the planner can read an existing `<study>.openrouter.json`
beside the TOML. Otherwise it uses the bundled listing for models covered
there. If the model is absent, an unpinned request can still run unless
strict ZDR is required. See [how routing works](how-vectorprobe-decides.md).

The campaign journal records `request.gateway_catalog` for newly planned
OpenRouter cells. In `study.snapshot.json`, look under `cells[].request`.

| Field | Meaning |
| --- | --- |
| `gateway_catalog.origin` | `shared`, `sidecar` or `bundled` |
| `gateway_catalog.sha256` | SHA-256 of the exact snapshot file bytes |
| `gateway_catalog.retrieved_at` | UTC timestamp of the snapshot |
| `gateway_endpoint.retrieved_at` | Date of the chosen model's listing, which can be older after a targeted refresh |

The digest identifies the listing used for planning. Check the receipt for
the route that actually served the request. A refresh keeps the saved
requests intact. Use `resume` to continue with the admitted routes and fallback
pools, even if the catalog is unavailable. Older campaigns can lack these
fingerprints and still use their original sidecars. Give a changed route or
pool a new [run key](study-reference.md).
