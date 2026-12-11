# 0018. Reference Data Loading

**Status:** Accepted **Date:** 2026-11-12 **Updated:** 2026-12-10

## Context

Public sources update on different schedules and can change their links, formats, and field names without notice.
Reference users must never see a half-loaded layer.

The Risk Management and Estimating team needs the data before Atlas reaches MVP. The team may not be able to log into
the database server or the server running Atlas, so nothing can depend on running a command there.

## Decision

### Loads Run Through the API

Loads are never run from a command line. They are started through the versioned API (ADR 0020):

```text
POST /api/v1/reference/loads
```

- The request is a list of layer and state pairs, for example
  `[{"layer": "boundaries.counties", "state": "TX"}, {"layer": "boundaries.counties", "state": "LA"}]`. On the admin
  page, each pair is one checked box in a table of states by layers, and one **Load** button sends them all.
- The endpoint answers `202 Accepted` right away and runs the loads as a FastAPI background task.
- A pair with an unknown layer or no enabled source answers `422`, listing every problem, and nothing is started.

### Sources

Everything a provider controls is data in `public.sources`, never code:

| Column          | Holds                                                             |
|-----------------|-------------------------------------------------------------------|
| `download_url`  | The link, with `{state}` and `{fips}` filled in for each state    |
| `access_type`   | `file` (downloaded) or `service` (read directly by GDAL)          |
| `format`        | GDAL format name, for example `ESRI Shapefile` or `GPKG`          |
| `source_layer`  | Layer name inside the file, with `{state}` filled in              |
| `field_mapping` | Final column to provider field                                    |
| `keep`          | Provider field to the values to keep, with `{state}` and `{fips}` |
| `clip_to_state` | Cut the data at the state line using `boundaries.states`          |

- A source with no `state` is a **federal source** and covers every state. A source with a `state` is a **state source**
  and covers only that state.
- A load uses the state source if there is one, otherwise the federal source. A pair sent with `"federal_only": true`
  uses only the federal source (see [All States](#all-states-federal-only)).
- Atlas starts with federal sources for `boundaries.states`, `boundaries.counties`, `boundaries.places`, and
  `hydro.wetlands`, added by the migration.

### All States (Federal Only)

**All states (Federal only)** on the admin page loads a layer for every state from its enabled federal sources. State
sources are never used, so every state's rows come from the same provider.

- `GET /api/v1/reference/layers` returns `has_federal_source` for each layer, read from `public.sources`. The page shows
  only the layers where it's true.
- The page sends one pair per state with `"federal_only": true`, and the API picks the sources. A layer with no enabled
  federal source answers `422`, and nothing is started.
- The same pair sent both with and without `federal_only` answers `422`.
- Every pair in a request is planned from one snapshot of `public.sources`, so a source edited meanwhile can't give some
  states the old link and others the new one.
- An API from before `federal_only` ignores it and uses state sources. Don't send federal-only loads while one is still
  serving requests (see [Upgrading From or Rolling Back to an Older API](#upgrading-from-or-rolling-back-to-an-older-api)).
- The page's all-states row shows only federal-only loads. Other loads in progress are listed under it.
  `GET /api/v1/reference/loads` returns the newest load of each kind for a layer and state, so loading a state from its
  own source doesn't hide how its federal-only load ended.
- Picking states one by one still uses the state source first.

**It replaces data loaded from state sources.** A load replaces all of a state's rows in the layer, whichever source they
came from. After an all-states load of a layer that has a Texas source:

- Texas's rows are the federal ones. Anything only the Texas source had, such as extra features or fields, is gone from
  the layer and from its `_tx` view. Columns only the Texas source filled stay in the table, empty for the new rows, so
  a QGIS style, filter, or query that reads them finds nothing.
- The previous rows aren't kept. To go back, pick Texas on its own and load the layer again. That gets the provider's
  current file, which may differ from the one loaded before.
- A state whose federal load fails or is canceled keeps its previous rows, so a layer can hold federal rows for some
  states and state-source rows for others until those states are loaded again.
- `public.load_runs` records the load as `federal_only`, and the change check then compares Texas with the federal
  source. It goes back to the Texas source once Texas is loaded on its own.

### The Loader

There is one loader, in `src/reference/load.py`. It reads the source and runs the same steps for every layer. A new
layer needs its table (migration) and its source (admin page), not new loader code.

### Load Steps

Each download link follows the same steps. Pairs that share a link, such as several states from one national file, go
through these steps together, so the file is downloaded and staged once:

1. **Download** the file with `httpx` into a temporary folder under `REFERENCE_WORK_DIR`. The folder is deleted when the
   load ends. A `service` source is read directly instead.
2. **Stage** it into the `staging` schema as-is with `ogr2ogr`, reprojecting to `EPSG:4326`.
3. **Swap** each state into the final table in its own transaction, using the field mapping and `keep`, and cutting at
   the state line when `clip_to_state` is set. Only that state's rows are replaced (ADR 0021).
4. **Record** each state's run in `public.load_runs`: layer, state, status, source version, row count, error, start and
   finish times. The success record and the data swap commit together. Progress updates can resume after a database
   disconnect while a download or copy continues. If the database remains unavailable when a run ends, Atlas logs
   the failure and reconciles unfinished runs when the API next starts with a working database connection.

If the download or staging fails, every state that uses that link is recorded as `failed`.

### Loads at the Same Time

Several loads run at once. The API process shares these limits across its load requests:

- **Overall limit:** at most `REFERENCE_MAX_LOADS` loads run at once (default 4), across every request. Each running
  load holds a database connection while it copies, and the cluster's connections are shared with the API and QGIS.
- **Provider limit:** at most `REFERENCE_LOADS_PER_HOST` loads run at once against one provider's server (default 3).
  `REFERENCE_HOST_LOAD_LIMITS` sets a server's own limit, at least 1; the RRC (`mft.rrc.texas.gov`) gets 1, because it refuses
  connections when it gets more. A load needs room under both limits, so a server at its limit doesn't hold
  up loads for other servers. Only running loads have a thread, so there are never more load threads than
  `REFERENCE_MAX_LOADS`, however many loads are queued.
- **Heavy-load limit:** at most `REFERENCE_MAX_HEAVY_LOADS` loads with a heavy source run at once (default 1).
  Set `REFERENCE_SOURCE_MAINTAINER_TOKEN` in the API environment and give the token to source maintainers.
  Maintainers enter it when changing **Heavy** in the admin page or send it in the
  `X-Reference-Maintainer-Token` header when writing the classification through the API.
  Mark memory-intensive sources **Heavy** in the admin page. A load counts toward this limit if any of its sources
  are heavy. Other loads can start while a heavy load waits, subject to the overall and provider limits.
  The classification is set when the load is requested. See [Recovering queued loads after a Heavy change](#recovering-queued-loads-after-a-heavy-change).
- **One download per link:** loads that share a link, such as five states' counties from one national file, wait while
  the first one downloads it, then all read the same kept file at once. The download is deleted after the last load
  using it finishes, unless one of them failed.
- **State outlines first:** `boundaries.states` loads finish before any other load in the request starts, because loads
  cut at the state line read the outlines.
- **A deadline for every load:** a load still running after `REFERENCE_LOAD_TIMEOUT` seconds (default 6 hours) is
  stopped and recorded as `failed`, so a provider that stalls or sends a byte now and then can't hold a load slot
  forever. GDAL also cancels a web request that can't connect within a minute or averages under 1 byte a second for 5
  minutes.
- **One swap per layer at a time:** two states of the same layer can stage at once, but their swaps take turns, so they
  don't both create the table or add the same column.

### Recovering Queued Loads After a Heavy Change

1. If replacing a `boundaries.states` run, pause new load requests for that state. Wait for every in-flight
   `POST /api/v1/reference/loads` that includes the state to finish before listing active runs.
   Record the affected run IDs, layers, states, and `federal_only` values from `GET /api/v1/reference/loads`.
   Save the Heavy change before submitting replacement requests.
2. Before canceling a `boundaries.states` run, record and cancel every other queued or running load for the
   state, across all requests and both `federal_only` modes. Use **Cancel** on **Load layers** or send
   `POST /api/v1/reference/loads/{run_id}/cancel` for the recorded ID. A queued run keeps its planned clipping
   settings, which the load list does not show.
   Use `GET /api/v1/reference/loads` to verify each recorded run by ID. Proceed only when each is terminal
   (`canceled`, `failed`, or `succeeded`). A run missing from this endpoint may have been superseded. Verify
   its terminal status by ID in `public.load_runs` before proceeding. If a run has reached swapping, let it
   finish. Record every pair from this step for retry after verifying the replacement outline, even if its run
   finished while you were canceling loads. The original request can release its dependents as soon as its
   outline run ends, even while the replacement is still queued.
3. Cancel the outline run and any other affected runs still active. Verify their terminal status by run ID before
   resubmitting. Submit replacement outlines in their own request, keeping each run's original `federal_only`
   value. Use `GET /api/v1/reference/loads` to identify each new outline run ID and confirm it reports
   `status: succeeded` and `rows_loaded > 0`. Then verify the needed outline in the reference database.
   For Texas, run:

   ```sql
   SELECT count(*) AS outline_rows,
          count(*) FILTER (
              WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom)
                AND ST_Dimension(geom) = 2 AND ST_IsValid(geom)
          ) AS usable_rows
   FROM boundaries.states
   WHERE state = 'TX';
   ```

   Confirm that both counts are equal and greater than zero for each needed state. Keep dependent retries on hold
   if either check fails. An empty or unusable replacement rolls back, preserving the published outline.
   Correct the outline source or filter and retry the outline first.

4. Resubmit the remaining affected pairs in their original mode. For only the canceled states of a federal-only
   batch, send those exact pairs with `federal_only: true` to `POST /api/v1/reference/loads`. For example, if Texas
   and Louisiana were canceled for wetlands, send:

   ```json
   [
     {"layer": "hydro.wetlands", "state": "TX", "federal_only": true},
     {"layer": "hydro.wetlands", "state": "LA", "federal_only": true}
   ]
   ```

   Individual state selections on **Load layers** use the normal state-first mode. Choose **All states (Federal only)**
   only when deliberately rerunning the entire layer, including states that already succeeded.

### Checking a Link

`POST /api/v1/reference/sources/check` opens a link with `ogrinfo` before it's saved. It returns the format, the layers
inside, and each column's matched provider field: the field the current source uses if it's still there, otherwise a
field with the same name as the column. A column with no match is returned empty, and the admin page shows a dropdown of
the file's fields for it.

### Change Checks

A separate change check asks each source for its current version or last-updated date without downloading the data. It
runs weekly and records the result in `public.source_checks`. A check never starts a load.

Each load and each result records a fingerprint of the source settings it used. A federal-only load is checked against
the federal sources only. When results are read, they're compared with the newest load and the current sources, so:

- After a source is edited, or a state switches between its own source and the federal one, the old result asks for a new
  check instead of reporting an update. An earlier result for the same settings and file version applies again.
- A load from before fingerprints were recorded is shown as unverified until it's loaded again.
- A load with no enabled file source left to check has no result. If a state source is disabled and a federal file source
  takes over, the old result asks for a new check.
- A check that failed before the latest load asks for a new one.
- When two checks overlap, the one that asked the source later counts. A check of other source settings never hides one
  of the current settings.

An update for a federal-only load says so. To apply it to that state alone, send the pair with `"federal_only": true`;
picking the state on the page uses its own source, and **All states (Federal only)** loads every state.

The admin page shows how many loads have a result that still applies, and how many need a check or have no file to check.

### Upgrading From or Rolling Back to an Older API

An API from before `federal_only` differs in two ways that matter here:

- It checks every state against its own source first, so its update results are wrong for states loaded federal-only.
- Before #123, it commits a swap and the load's outcome separately. If it stops or loses the database in between, the
  load is recorded as `failed` although its rows were replaced. `public.load_runs` then describes rows that are no
  longer there.

To roll back:

- **Roll back the API only.** Leave the reference migrations in place; the older API works with them, and
  `public.load_runs` keeps which loads were federal-only.
- **Don't start any loads** while the older API is serving, federal-only or not.
- **Pause change checks** while the older API is serving: stop the weekly check, and don't use **Check for updates** or
  act on its results. For federal-only loads, the newer API doesn't use a check the older one made against a state
  source.

Before trusting update results, the first time the newer API is deployed and each time after a rollback:

1. Wait for loads to end and stop every older API process. A load left `running` by a lost database connection ends only
   when an API starts; the query in step 2 includes it.
2. List each layer and state where an older API may have replaced the rows without recording it. Run this before the
   newer API starts any loads:

   ```sql
   SELECT DISTINCT run.layer, run.state
   FROM public.load_runs AS run
   WHERE run.status IN ('queued', 'running', 'failed')
     OR EXISTS (
       SELECT 1 FROM public.load_runs AS other
       WHERE other.layer = run.layer AND other.state = run.state AND other.id <> run.id
         AND run.status = 'succeeded' AND other.status = 'succeeded'
         AND other.started_at <= run.finished_at AND run.started_at <= other.finished_at
     )
   ORDER BY run.layer, run.state;
   ```

   It lists pairs with a load that didn't succeed, and pairs with two successful loads that overlapped, which happens
   only when two API processes ran at once. Most are unchanged or correct, but the records can't tell which. A later
   successful load doesn't clear a pair by itself, because the older load may have swapped last. Leave a pair out only if
   you know every API process was stopped after those loads and before a later successful one.
   After a rollback, pairs loaded again since the first upgrade can be left out too, unless the older API loaded them.
3. Apply the reference migrations with `just db-migrate-reference`. Neither the API nor its container applies them, and
   without them the newer API starts but can't list or start loads. After an API-only rollback there are none to apply.
4. Start the newer API and deploy the matching web app. Reload any admin page that was already open: an older page sends
   **All states** without `federal_only`, which uses state sources.
5. Note the newest run, with `SELECT max(id) FROM public.load_runs;`. Then load every pair on the list again, and only
   those. To use the state source first, pick the state on the admin page. To use only federal sources, send the pair to
   `POST /api/v1/reference/loads`. Don't use **All states (Federal only)** for this: it also replaces the layer's other
   states, including ones meant to keep state data.

   ```json
   [{ "layer": "hydro.wetlands", "state": "TX", "federal_only": true }]
   ```

6. Once the loads end, list the ones started since, with the id from step 5 as `:newest_id`. Every pair on the list must
   be there, `succeeded`, with the `federal_only` value you meant. If one is missing, its request never arrived; send it
   again:

   ```sql
   SELECT DISTINCT ON (layer, state) layer, state, status, federal_only
   FROM public.load_runs
   WHERE id > :newest_id
   ORDER BY layer, state, id DESC;
   ```

   Until a pair loads successfully, don't trust its update result.
7. Run a check, and start the weekly check again.

### Downgrading the Schema

Avoid this; the older API doesn't need it. Downgrading below `7d1e5c0a9b42` drops which loads were federal-only, and
upgrading again marks every load as not federal-only, so the list has to be saved and put back.

To downgrade:

1. Tell maintainers not to start loads, and wait for the queued and running ones to end. Stop the weekly check.
2. Stop every API process, so no load can start after the list is saved. Then make sure none was left unfinished. This
   must return 0; otherwise start the API again and go back to step 1:

   ```sql
   SELECT count(*) FROM public.load_runs WHERE status IN ('queued', 'running');
   ```

3. With the API still stopped, save the list, then downgrade:

   ```sql
   CREATE TABLE public.federal_only_runs AS SELECT id FROM public.load_runs WHERE federal_only;
   ```

   Downgrade from the newer version's `api/` folder, because the older version doesn't have this migration. Name the
   revision exactly; `base` would drop every schema:

   ```sh
   uv run alembic -n reference downgrade 53cae0c14fb7
   ```

4. Start the older API. Keep loads and change checks paused, as in any rollback.

To upgrade again:

1. Follow steps 1 to 3 above: stop the older API, list the pairs to load again, and apply the migrations.
2. With the API still stopped, put the list back:

   ```sql
   UPDATE public.load_runs SET federal_only = true WHERE id IN (SELECT id FROM public.federal_only_runs);
   ```

3. Make sure every saved load is marked. This must return 0:

   ```sql
   SELECT count(*) FROM public.federal_only_runs AS saved
   LEFT JOIN public.load_runs AS run USING (id) WHERE run.federal_only IS NOT TRUE;
   ```

4. Drop `public.federal_only_runs`. Then continue above from step 4.

If the list wasn't saved, load the affected layers again. Until then their update results can't be trusted.

### Maintainer Admin Page

**Load:**

- An **Add a state** box finds a state by full name or code (for example "North Carolina" or "NC"). Each state added
  becomes a row; only the states needed are listed.
- One column per layer, with a checkbox in each box.
- The page shows how many loads are selected, and one **Load** button sends them all.
- While a box's load is `running`, it shows a moving progress bar. When it ends, it shows `succeeded` with the row
  count, or `failed` with the error. The page asks for load status every few seconds while a load is running.

**Edit source:** paste a new link and click **Check link**. Atlas fills in the format, layer, and fields. Only an
unmatched field needs a pick from a dropdown. **Save** sends `PATCH /api/v1/reference/sources/{id}`.

**Add source:** pick the layer and the state, paste the link, and check it the same way. **Save** sends
`POST /api/v1/reference/sources`.

### Endpoints

| Endpoint                               | Used for                                             |
|----------------------------------------|------------------------------------------------------|
| `GET /api/v1/reference/states`         | Each state's code and full name, for **Add a state** |
| `GET /api/v1/reference/layers`         | Every layer, one column each                         |
| `GET /api/v1/reference/loads`          | The last load of each layer and state                |
| `POST /api/v1/reference/loads`         | The **Load** button                                  |
| `GET /api/v1/reference/sources`        | Every source                                         |
| `POST /api/v1/reference/sources`       | **Add source**                                       |
| `PATCH /api/v1/reference/sources/{id}` | **Edit source**                                      |
| `POST /api/v1/reference/sources/check` | **Check link**                                       |

## Consequences

- A new link, format, layer name, or renamed field is an edit on the admin page, not a code change.
- Column names stay stable when a source renames fields, so QGIS styles and saved queries keep working.
- A renamed field the source still maps makes the load fail loudly instead of silently changing a table.
- Users see the previous data until the swap commits.
- Loading one state never touches another state's rows.
- Nothing requires logging into the database server or the Atlas server.
- The machine running the API needs GDAL installed for `ogr2ogr` and `ogrinfo`, and enough free disk in
  `REFERENCE_WORK_DIR` for the largest download (about 10 GB for Texas wetlands).
- Checking a file link downloads the whole file, so it takes as long as the download.
