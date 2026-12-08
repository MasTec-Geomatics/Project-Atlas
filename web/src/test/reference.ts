import postgres from "postgres";
import { afterAll, inject } from "vite-plus/test";

import type { LoadRead, SourceCreate } from "@/api/generated";

/** The provider server holding the test datasets (src/test/globalSetup.ts). */
export const providerUrl = inject("providerUrl");

/** The RRC-style share on the share server (src/test/globalSetup.ts). */
export const shareUrl = inject("shareUrl");

// The reference database the real API uses, for setting up and clearing test data.
const sql = postgres(inject("databaseUrl"), { max: 1, onnotice: () => {} });

afterAll(async () => {
  await sql.end();
});

// How long a test waits for the loads it started to finish.
const LOADS_FINISH_TIMEOUT_MS = 30_000;

/** One layer and state the Load button (or a test) asked the API to load. */
interface LoadPair {
  layer: string;
  state: string;
}

/**
 * A load request the API accepted.
 *
 * The API answers before it starts the loads, and each load writes its `load_runs` row
 * only once it starts, so the request is kept until every load it asked for has ended.
 */
interface AcceptedRequest {
  /** Each layer and state asked for, once each, the way the API runs them. */
  pairs: LoadPair[];
  /** The newest `load_runs` row before the request was sent; its loads come after it. */
  after: number;
}

// Every load request accepted in this test file whose loads may not have ended yet.
const accepted: AcceptedRequest[] = [];

async function newestRunId(): Promise<number> {
  const [{ newest }] = await sql<{ newest: number }[]>`
    SELECT coalesce(max(id), 0)::int AS newest FROM public.load_runs
  `;
  return newest;
}

/**
 * Send a load request and, once the API accepts it, keep it until its loads end.
 *
 * The test setup sends every `POST /api/v1/reference/loads` through here, whether a page or
 * a test sent it (src/test/setup.ts).
 *
 * Args:
 *   body: The request's JSON body, the layer and state pairs.
 *   send: Sends the request to the API.
 */
export async function sendLoadRequest(
  body: BodyInit | null | undefined,
  send: () => Promise<Response>,
): Promise<Response> {
  const after = await newestRunId();
  const response = await send();
  if (response.status === 202 && typeof body === "string") {
    const asked = JSON.parse(body) as LoadPair[];
    const pairs = [...new Map(asked.map((pair) => [`${pair.layer}:${pair.state}`, pair])).values()];
    accepted.push({ pairs, after });
  }
  return response;
}

/** How one requested load ended. */
interface EndedLoad extends LoadPair {
  status: string;
  error: string | null;
}

/**
 * Wait until every load a request asked for has started and ended, and return how each ended.
 */
async function waitForRequest({ pairs, after }: AcceptedRequest): Promise<EndedLoad[]> {
  const givesUp = Date.now() + LOADS_FINISH_TIMEOUT_MS;
  while (Date.now() < givesUp) {
    const ended = await sql<EndedLoad[]>`
      SELECT layer, state, status, error FROM public.load_runs
      WHERE id > ${after} AND status <> 'running'
    `;
    const endedPairs = pairs.flatMap((pair) => {
      const run = ended.find((row) => row.layer === pair.layer && row.state === pair.state);
      return run === undefined ? [] : [run];
    });
    if (endedPairs.length === pairs.length) return endedPairs;
    await new Promise((wait) => setTimeout(wait, 250));
  }
  throw new Error(`Requested loads didn't all end within ${LOADS_FINISH_TIMEOUT_MS / 1000} s`);
}

/**
 * Wait until every load requested in this file has started and ended, and no other load is
 * running, so one test's loads never run into the next test.
 *
 * Only loads started in the last hour count as running: a test may record a load as
 * running long ago, to show it on the page, and that one never ends.
 */
export async function waitForLoadsToFinish(): Promise<void> {
  for (const request of accepted.splice(0)) {
    await waitForRequest(request);
  }
  const givesUp = Date.now() + LOADS_FINISH_TIMEOUT_MS;
  while (Date.now() < givesUp) {
    const [{ running }] = await sql<{ running: number }[]>`
      SELECT count(*)::int AS running FROM public.load_runs
      WHERE status = 'running' AND started_at > now() - interval '1 hour'
    `;
    if (running === 0) return;
    await new Promise((wait) => setTimeout(wait, 250));
  }
  throw new Error(`Loads were still running after ${LOADS_FINISH_TIMEOUT_MS / 1000} s`);
}

/**
 * Remove every source, load, check, and layer table, so each test starts with none.
 */
export async function clearReference(): Promise<void> {
  await sql`TRUNCATE public.sources, public.load_runs, public.source_checks RESTART IDENTITY`;
  await sql`
    DO $$
    DECLARE item record;
    BEGIN
      FOR item IN
        SELECT schemaname, viewname FROM pg_views WHERE schemaname IN ('boundaries', 'hydro')
      LOOP
        EXECUTE format('DROP VIEW %I.%I', item.schemaname, item.viewname);
      END LOOP;
      FOR item IN
        SELECT schemaname, tablename FROM pg_tables WHERE schemaname IN ('boundaries', 'hydro')
      LOOP
        EXECUTE format('DROP TABLE %I.%I', item.schemaname, item.tablename);
      END LOOP;
    END $$
  `;
}

/**
 * Add a source through the real API, the way the Sources page does.
 */
export async function addSource(source: Partial<SourceCreate> & Pick<SourceCreate, "layer">) {
  const response = await fetch("/api/v1/reference/sources", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      download_url: `${providerUrl}/wetlands.zip`,
      access_type: "file",
      format: "ESRI Shapefile",
      ...source,
    }),
  });
  if (response.status !== 201) {
    throw new Error(`Adding a source failed with ${response.status}: ${await response.text()}`);
  }
}

/**
 * The Wetlands and States layers, each with a federal source whose file loads for real.
 */
export async function addWetlandsAndStates(): Promise<void> {
  await addSource({ layer: "hydro.wetlands", download_url: `${providerUrl}/wetlands.zip` });
  await addSource({
    layer: "boundaries.states",
    download_url: `${providerUrl}/tl_2026_us_state.zip`,
    keep: { STUSPS: ["{state}"] },
  });
}

/**
 * Record a load in `public.load_runs`, the way the loader does, for the API to report.
 *
 * Loads that already happened, or one partway through a stage, are set up this way, since
 * a real load is over in a moment.
 */
export async function addLoadRun(run: Partial<LoadRead> & Pick<LoadRead, "layer" | "state">) {
  const row = { status: "succeeded", ...run };
  await sql`INSERT INTO public.load_runs ${sql(row)}`;
}

/**
 * Record a check for updates in `public.source_checks`, the way Check for updates does.
 */
export async function addSourceCheck(check: {
  layer: string;
  state: string;
  checked_at: string;
  update_available: boolean;
  error?: string | null;
}) {
  await sql`INSERT INTO public.source_checks ${sql({ error: null, ...check })}`;
}

/**
 * Load layers through the real API, the way the Load button does, and wait until every load
 * has succeeded.
 *
 * Throws with each failed load's error, since a test that sets up loaded layers can't go on
 * without them.
 */
export async function runLoads(loads: LoadPair[]): Promise<void> {
  const response = await fetch("/api/v1/reference/loads", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(loads),
  });
  if (response.status !== 202) {
    throw new Error(`Starting loads failed with ${response.status}: ${await response.text()}`);
  }
  const request = accepted.pop();
  if (request === undefined) throw new Error("The load request wasn't kept");
  const failed = (await waitForRequest(request)).filter((load) => load.status !== "succeeded");
  if (failed.length > 0) {
    const errors = failed.map((load) => `${load.layer} in ${load.state}: ${load.error}`);
    throw new Error(`Loads failed:\n${errors.join("\n")}`);
  }
}

/**
 * Make the database reject every new row in a table, the way a failed database would.
 *
 * A trigger raises an error inside PostgreSQL, so the API gets a real database error back.
 *
 * Returns the function that puts the table back.
 */
export async function refuseNewRows(table: string): Promise<() => Promise<void>> {
  await sql`
    CREATE FUNCTION public.refuse_new_row() RETURNS trigger LANGUAGE plpgsql AS
    $$ BEGIN RAISE EXCEPTION 'the database refused this write'; END $$
  `;
  await sql.unsafe(
    `CREATE TRIGGER refuse_new_row BEFORE INSERT ON ${table} ` +
      "FOR EACH ROW EXECUTE FUNCTION public.refuse_new_row()",
  );
  return async () => {
    await sql.unsafe(`DROP TRIGGER refuse_new_row ON ${table}`);
    await sql`DROP FUNCTION public.refuse_new_row()`;
  };
}
