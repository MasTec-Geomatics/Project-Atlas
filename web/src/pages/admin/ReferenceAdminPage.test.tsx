import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";

import {
  addLoadRun,
  addSource,
  addWetlandsAndStates,
  clearReference,
  providerUrl,
  waitForLoadsToFinish,
} from "@/test/reference";
import { renderRoute } from "@/test/render";

// Every test talks to the real API, which reads the PostGIS test database and loads files
// from the provider server (src/test/globalSetup.ts). Each test starts with two layers,
// Wetlands (hydro.wetlands) and States (boundaries.states), each with a federal source.

const PAGE_URL = "/admin/reference";

const LOADS_URL = "/api/v1/reference/loads";

// Long enough for real loads to run to the end.
const LOADS_RUN_MS = 20_000;

// A load that finished long ago, so it isn't shown as a result when the page opens.
const FINISHED = { started_at: "2026-11-17T01:00:00Z", finished_at: "2026-11-17T01:40:00Z" };

// A load the database says is running, partway through.
const RUNNING = { status: "running", started_at: "2026-11-17T01:00:00Z" };

/**
 * Watch the requests the page sends. The requests still go to the real API.
 */
function watchRequests() {
  return vi.spyOn(globalThis, "fetch");
}

type WatchedRequests = ReturnType<typeof watchRequests>;

function loadRequests(requests: WatchedRequests, method: string): RequestInit[] {
  return requests.mock.calls
    .filter(([url, init]) => url === LOADS_URL && (init?.method ?? "GET") === method)
    .map(([, init]) => init ?? {});
}

/**
 * Read the JSON body a request sent.
 */
function jsonBody(init: RequestInit): unknown {
  if (typeof init.body !== "string") throw new Error("Expected a JSON string body");
  return JSON.parse(init.body);
}

/**
 * Type a state's code or name in the States box and pick it.
 *
 * The option must hold `name` as a whole word, so `SC` picks South Carolina, not Wisconsin.
 */
async function addState(name: string, user = userEvent.setup()) {
  await user.type(await screen.findByRole("combobox", { name: "States" }), name);
  await user.click(await screen.findByRole("option", { name: new RegExp(`\\b${name}\\b`, "i") }));
}

/**
 * Add NC, check its Wetlands box, and click Load.
 */
async function loadWetlandsForNC(user = userEvent.setup()) {
  await addState("NC", user);
  await user.click(screen.getByRole("checkbox", { name: "Load wetlands for NC" }));
  await user.click(screen.getByRole("button", { name: "Load" }));
}

/**
 * Fill every load slot the provider server has with a load from the slow server, which
 * runs until its 10-second deadline.
 *
 * The API runs up to 3 loads at once on one server (src/test/globalSetup.ts), so a load
 * from the provider server asked for after these waits until they stop.
 */
async function fillEveryLoadSlot(): Promise<void> {
  const busy = ["AL", "AR", "AZ"];
  for (const state of busy) {
    await addSource({
      layer: "hydro.wetlands",
      state,
      download_url: `${providerUrl}/slow/wetlands.zip`,
    });
  }
  const response = await fetch(LOADS_URL, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(busy.map((state) => ({ layer: "hydro.wetlands", state }))),
  });
  expect(response.status).toBe(202);
}

beforeEach(async () => {
  await waitForLoadsToFinish();
  await clearReference();
  await addWetlandsAndStates();
});

afterEach(() => {
  vi.restoreAllMocks();
});

/**
 * The row headings named `name`, one in each group's table.
 */
function rowHeaders(name: string) {
  return screen.queryAllByRole("rowheader", { name });
}

describe("/admin/reference load table", () => {
  it("shows only the States box until a state is picked", async () => {
    const requests = watchRequests();

    renderRoute(PAGE_URL);

    expect(await screen.findByRole("combobox", { name: "States" })).toBeInTheDocument();
    await waitFor(() => expect(loadRequests(requests, "GET")).toHaveLength(1));
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("links to the sources page", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);

    await user.click(await screen.findByRole("link", { name: "Sources" }));

    expect(await screen.findByRole("button", { name: "Add source" })).toBeInTheDocument();
    expect(await screen.findByText("Not checked for updates yet")).toBeInTheDocument();
  });

  it("shows one table per group, named by its schema", async () => {
    renderRoute(PAGE_URL);

    await addState("NC");

    expect(await screen.findByRole("table", { name: "boundaries" })).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "hydro" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "hydro" })).toBeInTheDocument();
  });

  it("shows one column per layer, named by its table", async () => {
    renderRoute(PAGE_URL);

    await addState("NC");

    expect(await screen.findByRole("columnheader", { name: "states" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "wetlands" })).toBeInTheDocument();
  });

  it("adds a row for a state found by its code", async () => {
    renderRoute(PAGE_URL);

    await addState("NC");

    await waitFor(() => expect(rowHeaders("NC")).toHaveLength(2));
  });

  it("adds a row for a state found by its full name", async () => {
    renderRoute(PAGE_URL);

    await addState("South Carolina");

    await waitFor(() => expect(rowHeaders("SC")).toHaveLength(2));
  });

  it("adds a row for each state with a running load", async () => {
    await addLoadRun({ ...RUNNING, layer: "hydro.wetlands", state: "TX" });

    renderRoute(PAGE_URL);

    await waitFor(() => expect(rowHeaders("TX")).toHaveLength(2));
    expect(rowHeaders("NC")).toHaveLength(0);
  });

  it("leaves out loads that finished before the page opened", async () => {
    await addLoadRun({ ...FINISHED, layer: "hydro.wetlands", state: "TX", rows_loaded: 2 });
    await addLoadRun({
      ...FINISHED,
      layer: "boundaries.states",
      state: "TX",
      status: "failed",
      error: "Download failed with status 404",
    });
    const requests = watchRequests();

    renderRoute(PAGE_URL);

    await waitFor(() => expect(loadRequests(requests, "GET")).toHaveLength(1));
    expect(rowHeaders("TX")).toHaveLength(0);
    expect(screen.queryByText("succeeded")).not.toBeInTheDocument();
    expect(screen.queryByText("failed")).not.toBeInTheDocument();
  });

  it("shows one All states row, not a row per state, when All states is picked", async () => {
    renderRoute(PAGE_URL);

    await addState("All states");

    await waitFor(() => expect(rowHeaders("All states")).toHaveLength(2));
    expect(rowHeaders("NC")).toHaveLength(0);
  });

  it("replaces All states with a state picked after it", async () => {
    renderRoute(PAGE_URL);
    await addState("All states");

    await addState("NC");

    await waitFor(() => expect(rowHeaders("NC")).toHaveLength(2));
    expect(rowHeaders("All states")).toHaveLength(0);
  });

  it("replaces picked states with All states", async () => {
    renderRoute(PAGE_URL);
    await addState("NC");

    await addState("All states");

    await waitFor(() => expect(rowHeaders("All states")).toHaveLength(2));
    expect(rowHeaders("NC")).toHaveLength(0);
  });

  it("removes every state with the Clear states button", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await addState("SC");

    await user.click(screen.getByRole("button", { name: "Clear states" }));

    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("removes the last state picked with Backspace", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await addState("SC");

    await user.type(screen.getByRole("combobox", { name: "States" }), "{Backspace}");

    expect(rowHeaders("SC")).toHaveLength(0);
    expect(rowHeaders("NC")).toHaveLength(2);
  });

  it("drops a removed state's checked boxes", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await user.click(screen.getByRole("checkbox", { name: "Load wetlands for NC" }));

    await user.click(screen.getByRole("button", { name: "Clear states" }));
    await addState("NC", user);

    expect(screen.getByRole("checkbox", { name: "Load wetlands for NC" })).not.toBeChecked();
    expect(screen.getByText("0 loads selected")).toBeInTheDocument();
  });

  it("loads a layer for every state from the All states column", async () => {
    const states = await (await fetch("/api/v1/reference/states")).json();
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("All states");

    await user.click(screen.getByRole("checkbox", { name: "Load wetlands for All states" }));
    await user.click(screen.getByRole("button", { name: "Load" }));

    await waitFor(() => expect(loadRequests(requests, "POST")).toHaveLength(1));
    const [sent] = loadRequests(requests, "POST");
    expect(jsonBody(sent)).toEqual(
      states.map(({ code }: { code: string }) => ({ layer: "hydro.wetlands", state: code })),
    );
  });

  it("shows how many states are done in the All states column", async () => {
    // Texas reads from the slow server, so it's still running once the rest are done.
    await addSource({
      layer: "hydro.wetlands",
      state: "TX",
      download_url: `${providerUrl}/slow/wetlands.zip`,
    });
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("All states");

    await user.click(screen.getByRole("checkbox", { name: "Load wetlands for All states" }));
    await user.click(screen.getByRole("button", { name: "Load" }));

    const cell = await screen.findByRole("cell", { name: /wetlands for All states/ });
    expect(
      await within(cell).findByText("50 of 51 states done", {}, { timeout: LOADS_RUN_MS }),
    ).toBeInTheDocument();
    expect(within(cell).getByRole("progressbar")).toBeInTheDocument();
  });

  it("lists the states that failed in the All states column", async () => {
    // Texas's own source links to a file the provider server doesn't have.
    await addSource({
      layer: "hydro.wetlands",
      state: "TX",
      download_url: `${providerUrl}/missing.zip`,
    });
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("All states");

    await user.click(screen.getByRole("checkbox", { name: "Load wetlands for All states" }));
    await user.click(screen.getByRole("button", { name: "Load" }));

    const cell = await screen.findByRole("cell", { name: /wetlands for All states/ });
    expect(
      await within(cell).findByText("50 succeeded, 1 failed", {}, { timeout: LOADS_RUN_MS }),
    ).toBeInTheDocument();
    expect(within(cell).getByText(/^TX: .*404/)).toBeInTheDocument();
  });

  it("checks a layer for every state from its column heading", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await addState("SC");

    await user.click(screen.getByRole("checkbox", { name: "wetlands" }));

    expect(screen.getByRole("checkbox", { name: "Load wetlands for NC" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Load wetlands for SC" })).toBeChecked();
    expect(screen.getByText("2 loads selected")).toBeInTheDocument();
  });

  it("unchecks a layer for every state from its column heading", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await addState("SC");
    await user.click(screen.getByRole("checkbox", { name: "wetlands" }));

    await user.click(screen.getByRole("checkbox", { name: "wetlands" }));

    expect(screen.getByText("0 loads selected")).toBeInTheDocument();
  });

  it("checks every layer in a table for a state from its row heading", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await addState("SC");

    const hydro = screen.getByRole("table", { name: "hydro" });
    await user.click(within(hydro).getByRole("checkbox", { name: "NC" }));

    expect(screen.getByRole("checkbox", { name: "Load wetlands for NC" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Load wetlands for SC" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Load states for NC" })).not.toBeChecked();
  });

  it("checks every box with Select all", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await addState("SC");

    await user.click(screen.getByRole("button", { name: "Select all" }));

    expect(screen.getByText("4 loads selected")).toBeInTheDocument();
  });

  it("unchecks every box with Clear", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await user.click(screen.getByRole("button", { name: "Select all" }));

    await user.click(screen.getByRole("button", { name: "Clear" }));

    expect(screen.getByText("0 loads selected")).toBeInTheDocument();
  });

  it("disables the Load button until a box is checked", async () => {
    renderRoute(PAGE_URL);

    await addState("NC");

    expect(screen.getByRole("button", { name: "Load" })).toBeDisabled();
  });

  it("shows how many loads are selected", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");

    await user.click(screen.getByRole("checkbox", { name: "Load wetlands for NC" }));
    await user.click(screen.getByRole("checkbox", { name: "Load states for NC" }));

    expect(screen.getByText("2 loads selected")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Load" })).toBeEnabled();
  });

  it("sends every checked box as one load request", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");
    await addState("SC");

    await user.click(screen.getByRole("checkbox", { name: "Load wetlands for NC" }));
    await user.click(screen.getByRole("checkbox", { name: "Load wetlands for SC" }));
    await user.click(screen.getByRole("button", { name: "Load" }));

    await waitFor(() => expect(loadRequests(requests, "POST")).toHaveLength(1));
    const [sent] = loadRequests(requests, "POST");
    expect(jsonBody(sent)).toEqual([
      { layer: "hydro.wetlands", state: "NC" },
      { layer: "hydro.wetlands", state: "SC" },
    ]);
  });

  it("clears the checked boxes after the loads start", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");

    const checkbox = screen.getByRole("checkbox", { name: "Load wetlands for NC" });
    await user.click(checkbox);
    await user.click(screen.getByRole("button", { name: "Load" }));

    await waitFor(() => expect(checkbox).not.toBeChecked());
  });

  it("shows every problem when the loads can't start", async () => {
    await clearReference();
    await addSource({ layer: "hydro.wetlands", state: "TX" });
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("NC");

    await user.click(screen.getByRole("checkbox", { name: "Load wetlands for NC" }));
    await user.click(screen.getByRole("button", { name: "Load" }));

    expect(
      await screen.findByText("No enabled source for hydro.wetlands in NC"),
    ).toBeInTheDocument();
  });

  it("shows a moving progress bar for a running load", async () => {
    await addLoadRun({ ...RUNNING, layer: "hydro.wetlands", state: "TX" });

    renderRoute(PAGE_URL);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(within(cell).getByRole("progressbar")).toBeInTheDocument();
  });

  it("shows how much of a running load has downloaded", async () => {
    await addLoadRun({
      ...RUNNING,
      layer: "hydro.wetlands",
      state: "TX",
      stage: "downloading",
      progress_done: 356515840,
      progress_total: 1288490188,
    });

    renderRoute(PAGE_URL);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(within(cell).getByText("Downloading: 340.0 MB of 1.2 GB")).toBeInTheDocument();
    expect(within(cell).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "28");
  });

  it("shows a running load's download when its size isn't known", async () => {
    await addLoadRun({
      ...RUNNING,
      layer: "hydro.wetlands",
      state: "TX",
      stage: "downloading",
      progress_done: 5242880,
    });

    renderRoute(PAGE_URL);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(within(cell).getByText("Downloading: 5.0 MB")).toBeInTheDocument();
  });

  it("shows when a running load is copying data", async () => {
    await addLoadRun({ ...RUNNING, layer: "hydro.wetlands", state: "TX", stage: "copying" });

    renderRoute(PAGE_URL);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(within(cell).getByText("Copying data")).toBeInTheDocument();
  });

  it("shows how much of a running load has unzipped", async () => {
    await addLoadRun({
      ...RUNNING,
      layer: "hydro.wetlands",
      state: "TX",
      stage: "unzipping",
      progress_done: 356515840,
      progress_total: 1288490188,
    });

    renderRoute(PAGE_URL);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(within(cell).getByText("Unzipping: 340.0 MB of 1.2 GB")).toBeInTheDocument();
    expect(within(cell).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "28");
  });

  it("shows how much of a running load has been copied", async () => {
    await addLoadRun({
      ...RUNNING,
      layer: "hydro.wetlands",
      state: "TX",
      stage: "copying",
      progress_done: 40,
      progress_total: 100,
    });

    renderRoute(PAGE_URL);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(within(cell).getByText("Copying data: 40%")).toBeInTheDocument();
    expect(within(cell).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "40");
  });

  it("shows when a running load is swapping data", async () => {
    await addLoadRun({ ...RUNNING, layer: "hydro.wetlands", state: "TX", stage: "swapping" });

    renderRoute(PAGE_URL);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(within(cell).getByText("Swapping data")).toBeInTheDocument();
  });

  it("shows waiting for a requested load that hasn't started", async () => {
    await fillEveryLoadSlot();
    renderRoute(PAGE_URL);

    await loadWetlandsForNC();

    const cell = await screen.findByRole("cell", { name: /wetlands for NC/ });
    expect(await within(cell).findByText("waiting")).toBeInTheDocument();
  });

  it("shows the row count after a requested load succeeds", async () => {
    renderRoute(PAGE_URL);

    await loadWetlandsForNC();

    const cell = await screen.findByRole("cell", { name: /wetlands for NC/ });
    expect(
      await within(cell).findByText("succeeded", {}, { timeout: LOADS_RUN_MS }),
    ).toBeInTheDocument();
    expect(within(cell).getByText("2 rows")).toBeInTheDocument();
  });

  it("shows the error after a requested load fails", async () => {
    await addSource({
      layer: "hydro.wetlands",
      state: "NC",
      download_url: `${providerUrl}/missing.zip`,
    });
    renderRoute(PAGE_URL);

    await loadWetlandsForNC();

    const cell = await screen.findByRole("cell", { name: /wetlands for NC/ });
    expect(
      await within(cell).findByText("failed", {}, { timeout: LOADS_RUN_MS }),
    ).toBeInTheDocument();
    expect(within(cell).getByText(/404/)).toBeInTheDocument();
  });

  it("clears the page 5 seconds after the last load finishes", async () => {
    renderRoute(PAGE_URL);
    await loadWetlandsForNC();
    await screen.findByText("succeeded", {}, { timeout: LOADS_RUN_MS });

    await waitFor(() => expect(screen.queryByText("succeeded")).not.toBeInTheDocument(), {
      timeout: 7000,
    });
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("keeps asking for load status while a requested load is waiting", async () => {
    await fillEveryLoadSlot();
    const requests = watchRequests();
    renderRoute(PAGE_URL);
    await loadWetlandsForNC();
    await screen.findByText("waiting");
    const before = loadRequests(requests, "GET").length;

    await waitFor(() => expect(loadRequests(requests, "GET").length).toBeGreaterThan(before), {
      timeout: 4000,
    });
  });

  it("asks for load status every 3 seconds while a load is running", async () => {
    await addLoadRun({ ...RUNNING, layer: "hydro.wetlands", state: "TX" });
    const requests = watchRequests();
    renderRoute(PAGE_URL);
    await screen.findByRole("progressbar");
    const before = loadRequests(requests, "GET").length;

    await waitFor(() => expect(loadRequests(requests, "GET").length).toBeGreaterThan(before), {
      timeout: 4000,
    });
  });

  it("stops asking for load status when no load is running", async () => {
    await addLoadRun({ ...FINISHED, layer: "hydro.wetlands", state: "TX", rows_loaded: 2 });
    const requests = watchRequests();
    renderRoute(PAGE_URL);
    await waitFor(() => expect(loadRequests(requests, "GET")).toHaveLength(1));

    await new Promise((wait) => setTimeout(wait, 3500));

    expect(loadRequests(requests, "GET")).toHaveLength(1);
  });
});

/**
 * A time this long before now, as the API sends it.
 */
function before(milliseconds: number): string {
  return new Date(Date.now() - milliseconds).toISOString();
}

const DAY_MS = 24 * 60 * 60 * 1000;

/**
 * Open the Dates menu and pick a time zone and a style.
 */
async function pickDates(timeZone: string, style: string, user = userEvent.setup()) {
  await user.click(await screen.findByRole("button", { name: "Dates" }));
  await user.click(await screen.findByRole("combobox", { name: "Time zone" }));
  await user.click(await screen.findByRole("option", { name: timeZone }));
  await user.click(screen.getByRole("radio", { name: style }));
}

describe("/admin/reference last updated", () => {
  it("shows how long ago each box was last updated", async () => {
    const finished = before(3 * DAY_MS + 10 * 60 * 60 * 1000);
    await addLoadRun({
      layer: "hydro.wetlands",
      state: "TX",
      rows_loaded: 2,
      started_at: finished,
      finished_at: finished,
    });
    renderRoute(PAGE_URL);

    await addState("TX");

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(await within(cell).findByText("Updated 3 days ago")).toBeInTheDocument();
  });

  it("shows when a box's last load failed", async () => {
    const finished = before(3 * DAY_MS + 10 * 60 * 60 * 1000);
    await addLoadRun({
      layer: "boundaries.states",
      state: "TX",
      status: "failed",
      error: "Download failed with status 404",
      started_at: finished,
      finished_at: finished,
    });
    renderRoute(PAGE_URL);

    await addState("TX");

    const cell = await screen.findByRole("cell", { name: /states for TX/ });
    expect(await within(cell).findByText("Failed 3 days ago")).toBeInTheDocument();
  });

  it("shows when a box has never been loaded", async () => {
    await addLoadRun({ ...FINISHED, layer: "hydro.wetlands", state: "TX", rows_loaded: 2 });
    renderRoute(PAGE_URL);

    await addState("NC");

    const cell = await screen.findByRole("cell", { name: /wetlands for NC/ });
    expect(await within(cell).findByText("Never loaded")).toBeInTheDocument();
  });

  it("shows the date and local time once a load is 7 days old", async () => {
    await addLoadRun({
      layer: "hydro.wetlands",
      state: "TX",
      rows_loaded: 2,
      started_at: "2026-10-20T11:00:00Z",
      finished_at: "2026-10-20T12:00:00Z",
    });
    renderRoute(PAGE_URL);

    await addState("TX");

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(await within(cell).findByText("Updated 2026-10-20 08:00")).toBeInTheDocument();
  });

  it("shows UTC times with a Z when UTC is picked", async () => {
    await addLoadRun({ ...FINISHED, layer: "hydro.wetlands", state: "TX", rows_loaded: 2 });
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("TX", user);

    await pickDates("UTC", "Full date", user);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(await within(cell).findByText("Updated 2026-11-17 01:40Z")).toBeInTheDocument();
  });

  it("shows times in any time zone picked", async () => {
    await addLoadRun({ ...FINISHED, layer: "hydro.wetlands", state: "TX", rows_loaded: 2 });
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await addState("TX", user);

    await pickDates("America/Chicago", "Full date", user);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(await within(cell).findByText("Updated 2026-11-16 19:40")).toBeInTheDocument();
  });

  it("keeps the picked date settings after the page is opened again", async () => {
    await addLoadRun({ ...FINISHED, layer: "hydro.wetlands", state: "TX", rows_loaded: 2 });
    const user = userEvent.setup();
    const first = renderRoute(PAGE_URL);
    await pickDates("UTC", "Full date", user);
    first.unmount();

    renderRoute(PAGE_URL);
    await addState("TX", user);

    const cell = await screen.findByRole("cell", { name: /wetlands for TX/ });
    expect(await within(cell).findByText("Updated 2026-11-17 01:40Z")).toBeInTheDocument();
  });
});
