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

/**
 * Wait until the API has no load running, so a test's loads never run into the next test.
 *
 * Only loads started in the last hour count: a test may record a load as running long
 * ago, to show it on the page, and that one never finishes.
 */
export async function waitForLoadsToFinish(): Promise<void> {
  const givesUp = Date.now() + LOADS_FINISH_TIMEOUT_MS;
  while (Date.now() < givesUp) {
    const [{ running }] = await sql<{ running: number }[]>`
      SELECT count(*)::int AS running FROM public.load_runs
      WHERE status = 'running' AND started_at > now() - interval '1 hour'
    `;
    if (running === 0) return;
    await new Promise((wait) => setTimeout(wait, 250));
  }
  throw new Error("Loads were still running after 30 seconds");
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
 * Start loads through the real API and wait for each of them to end.
 */
export async function runLoads(loads: { layer: string; state: string }[]): Promise<void> {
  // Each load gets a new load_runs row once it starts, after the API has answered.
  const [{ last }] = await sql<{ last: number }[]>`
    SELECT coalesce(max(id), 0)::int AS last FROM public.load_runs
  `;
  const response = await fetch("/api/v1/reference/loads", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(loads),
  });
  if (response.status !== 202) {
    throw new Error(`Starting loads failed with ${response.status}: ${await response.text()}`);
  }
  const givesUp = Date.now() + LOADS_FINISH_TIMEOUT_MS;
  while (Date.now() < givesUp) {
    const [{ ended }] = await sql<{ ended: number }[]>`
      SELECT count(*)::int AS ended FROM public.load_runs
      WHERE id > ${last} AND status <> 'running'
    `;
    if (ended >= loads.length) return;
    await new Promise((wait) => setTimeout(wait, 250));
  }
  throw new Error("The loads didn't end within 30 seconds");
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
