import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";

import {
  addLoadRun,
  addSource,
  addSourceCheck,
  clearReference,
  providerUrl,
  refuseNewRows,
  runLoads,
  shareUrl,
  waitForLoadsToFinish,
} from "@/test/reference";
import { renderRoute } from "@/test/render";

// Every test talks to the real API, which reads the PostGIS test database and checks files
// on the provider server and the share server (src/test/globalSetup.ts). Each test starts
// with two sources: Wetlands (hydro.wetlands) for every state, and a disabled Places
// (boundaries.places) source for Texas.

const PAGE_URL = "/admin/reference/sources";

const SOURCES_URL = "/api/v1/reference/sources";
const CHECK_URL = "/api/v1/reference/sources/check";
const CHECKS_URL = "/api/v1/reference/sources/checks";

// The places file: a GeoPackage with a polygon layer and a point layer.
const PLACES_LINK = `${providerUrl}/places.zip`;

// Long enough for a check of a file from the paced server, which sends 1 KB a second, or
// from the busy server, which answers one request a second.
const PACED_CHECK_MS = 20_000;

const WETLANDS_SOURCE = {
  layer: "hydro.wetlands",
  download_url: `${providerUrl}/wetlands.zip`,
  format: "ESRI Shapefile",
  license: "Public domain",
};

beforeEach(async () => {
  await waitForLoadsToFinish();
  await clearReference();
  await addSource(WETLANDS_SOURCE);
  await addSource({
    layer: "boundaries.places",
    state: "TX",
    download_url: PLACES_LINK,
    format: "GPKG",
    is_enabled: false,
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

/**
 * Watch the requests the page sends. The requests still go to the real API.
 */
function watchRequests() {
  return vi.spyOn(globalThis, "fetch");
}

type WatchedRequests = ReturnType<typeof watchRequests>;

/**
 * The requests sent to `url` with `method`.
 */
function sent(requests: WatchedRequests, url: string, method: string): RequestInit[] {
  return requests.mock.calls
    .filter(([callUrl, init]) => callUrl === url && (init?.method ?? "GET") === method)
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
 * Pick `option` in the dropdown labelled `label`.
 */
async function pick(label: string, option: string, user = userEvent.setup()) {
  const form = screen.getByRole("dialog");
  await user.click(within(form).getByRole("combobox", { name: label }));
  await user.click(await screen.findByRole("option", { name: option }));
}

/**
 * Pick `option` from the Layer box, which also takes a typed layer name.
 */
async function pickLayer(option: string, user = userEvent.setup()) {
  const form = screen.getByRole("dialog");
  await user.click(within(form).getByRole("combobox", { name: "Layer" }));
  await user.click(await screen.findByRole("option", { name: option }));
}

/**
 * Open Add source and fill in boundaries.places for Texas with a link.
 */
async function startNewSource(user = userEvent.setup(), link = PLACES_LINK) {
  await user.click(await screen.findByRole("button", { name: "Add source" }));
  await pickLayer("boundaries.places", user);
  await pick("State", "Texas (TX)", user);
  await user.type(
    within(screen.getByRole("dialog")).getByRole("textbox", { name: "Link" }),
    // userEvent reads { as the start of a key name, so a literal { is typed as {{.
    link.replaceAll("{", "{{"),
  );
}

/**
 * Check the link in the open form, and wait for the real check to come back.
 */
async function checkLink(user = userEvent.setup(), format = "GPKG") {
  await user.click(screen.getByRole("button", { name: "Check link" }));
  await within(screen.getByRole("dialog")).findByText(format);
}

/**
 * A time this long before now, as the API sends it.
 */
function before(milliseconds: number): string {
  return new Date(Date.now() - milliseconds).toISOString();
}

const DAY_MS = 24 * 60 * 60 * 1000;

describe("/admin/reference/sources", () => {
  it("lists sources in one table per group", async () => {
    renderRoute(PAGE_URL);

    const hydro = await screen.findByRole("table", { name: "hydro" });
    const row = within(hydro).getByRole("row", { name: /wetlands/ });
    expect(within(row).getByText("Federal")).toBeInTheDocument();
    expect(within(row).getByText(WETLANDS_SOURCE.download_url)).toBeInTheDocument();
    expect(within(row).getByText("ESRI Shapefile")).toBeInTheDocument();
    expect(within(row).getByText("Yes")).toBeInTheDocument();

    const boundaries = screen.getByRole("table", { name: "boundaries" });
    const placesRow = within(boundaries).getByRole("row", { name: /places/ });
    expect(within(placesRow).getByText("TX")).toBeInTheDocument();
    expect(within(placesRow).getByText("No")).toBeInTheDocument();
  });

  it("says so when there are no sources", async () => {
    await clearReference();

    renderRoute(PAGE_URL);

    expect(await screen.findByText("No sources yet.")).toBeInTheDocument();
  });

  it("links back to the load page", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);

    await user.click(await screen.findByRole("link", { name: "Load layers" }));

    expect(await screen.findByRole("heading", { name: "Load" })).toBeInTheDocument();
  });

  it("opens the Add source form", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);

    await user.click(await screen.findByRole("button", { name: "Add source" }));

    expect(screen.getByRole("dialog", { name: "Add source" })).toBeInTheDocument();
  });

  it("disables Save until the link is checked", async () => {
    renderRoute(PAGE_URL);

    await startNewSource();

    expect(within(screen.getByRole("dialog")).getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("checks the link for the picked layer and state", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user);

    await checkLink(user);

    const [check] = sent(requests, CHECK_URL, "POST");
    expect(jsonBody(check)).toEqual({
      layer: "boundaries.places",
      state: "TX",
      download_url: PLACES_LINK,
      access_type: "file",
      format: "",
      file_name: null,
    });
  });

  it("takes a new layer typed as schema.table", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await user.click(await screen.findByRole("button", { name: "Add source" }));
    await user.type(screen.getByRole("combobox", { name: "Layer" }), "energy.pipelines");
    await pick("State", "Texas (TX)", user);
    await user.type(screen.getByRole("textbox", { name: "Link" }), PLACES_LINK);

    await checkLink(user);

    const [check] = sent(requests, CHECK_URL, "POST");
    expect(jsonBody(check)).toMatchObject({ layer: "energy.pipelines" });
  });

  it("won't check a layer name that isn't schema.table", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await user.click(await screen.findByRole("button", { name: "Add source" }));
    await user.type(screen.getByRole("combobox", { name: "Layer" }), "Pipelines");
    await pick("State", "Texas (TX)", user);
    await user.type(screen.getByRole("textbox", { name: "Link" }), PLACES_LINK);

    expect(
      screen.getByText("Use lowercase schema.table, such as energy.pipelines"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check link" })).toBeDisabled();
  });

  it("checks a service link as the service type picked", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user);
    await user.click(screen.getByRole("radio", { name: "Service" }));
    await pick("Service type", "WFS", user);

    await user.click(screen.getByRole("button", { name: "Check link" }));

    await waitFor(() => expect(sent(requests, CHECK_URL, "POST")).toHaveLength(1));
    const [check] = sent(requests, CHECK_URL, "POST");
    expect(jsonBody(check)).toMatchObject({ access_type: "service", format: "WFS" });
  });

  it("checks a federal source's link with the state picked to check with", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await user.click(await screen.findByRole("button", { name: "Add source" }));
    await pickLayer("boundaries.places", user);
    await pick("State", "Federal", user);
    await pick("Check with", "North Carolina (NC)", user);
    await user.type(screen.getByRole("textbox", { name: "Link" }), `${providerUrl}/{{state}.zip`);

    await user.click(screen.getByRole("button", { name: "Check link" }));

    await waitFor(() => expect(sent(requests, CHECK_URL, "POST")).toHaveLength(1));
    const [check] = sent(requests, CHECK_URL, "POST");
    expect(jsonBody(check)).toMatchObject({ state: "NC" });
  });

  it("fills in the format, dataset layer, and fields after the check", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user);

    await checkLink(user);

    const form = screen.getByRole("dialog");
    expect(within(form).getByRole("combobox", { name: "Dataset layer" })).toHaveValue("places");
    expect(within(form).getByText("GEOID, NAME")).toBeInTheDocument();
  });

  it("shows the fields of the dataset layer picked", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user);
    await checkLink(user);

    await pick("Dataset layer", "places_points", user);

    expect(within(screen.getByRole("dialog")).getByText("NAME, FID_CODE")).toBeInTheDocument();
  });

  it("shows how much has downloaded while the link is checked, then the result", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    // The paced server sends 1 KB a second, so the download is seen partway through.
    await startNewSource(user, `${providerUrl}/paced/places.zip`);

    await user.click(screen.getByRole("button", { name: "Check link" }));

    const form = screen.getByRole("dialog");
    expect(await within(form).findByText(/^Downloading: .+ of .+$/)).toBeInTheDocument();
    expect(within(form).getByRole("progressbar", { name: "Check link progress" })).toHaveAttribute(
      "aria-valuenow",
    );
    expect(
      await within(form).findByText("GPKG", {}, { timeout: PACED_CHECK_MS }),
    ).toBeInTheDocument();
    await waitFor(() => expect(within(form).queryByRole("progressbar")).not.toBeInTheDocument());
  });

  it("shows why a link couldn't be checked", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user, `${providerUrl}/missing.zip`);

    await user.click(screen.getByRole("button", { name: "Check link" }));

    expect(await screen.findByText(/HTTP 404/)).toBeInTheDocument();
  });

  it("saves a new source", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user);
    await checkLink(user);
    await user.click(screen.getByRole("checkbox", { name: "Clip to the state line" }));

    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(sent(requests, SOURCES_URL, "POST")).toHaveLength(1));
    const [save] = sent(requests, SOURCES_URL, "POST");
    expect(jsonBody(save)).toEqual({
      layer: "boundaries.places",
      state: "TX",
      download_url: PLACES_LINK,
      access_type: "file",
      format: "GPKG",
      source_layer: "places",
      file_name: null,
      keep: null,
      clip_to_state: true,
      license: null,
      attribution: null,
      is_enabled: true,
    });
    await waitFor(async () => {
      const saved = await (await fetch(SOURCES_URL)).json();
      expect(saved).toContainEqual(
        expect.objectContaining({ layer: "boundaries.places", clip_to_state: true }),
      );
    });
  });

  it("closes the form and reloads the list after saving", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user);
    await checkLink(user);

    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(sent(requests, SOURCES_URL, "GET").length).toBeGreaterThan(1);
  });

  it("shows why a source couldn't be saved", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user);
    await checkLink(user);
    const allowNewRows = await refuseNewRows("public.sources");
    try {
      await user.click(screen.getByRole("button", { name: "Save" }));

      expect(
        await screen.findByText("POST /api/v1/reference/sources failed with status 500"),
      ).toBeInTheDocument();
    } finally {
      await allowNewRows();
    }
  });

  it("asks for a new check when the link changes after a check", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user);
    await checkLink(user);

    await user.type(screen.getByRole("textbox", { name: "Link" }), "x");

    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("says when sources haven't been checked for updates yet", async () => {
    renderRoute(PAGE_URL);

    expect(await screen.findByText("Not checked for updates yet")).toBeInTheDocument();
  });

  it("says when every loaded layer is up to date", async () => {
    await addSourceCheck({
      layer: "hydro.wetlands",
      state: "TX",
      checked_at: before(DAY_MS + 60 * 60 * 1000),
      update_available: false,
    });

    renderRoute(PAGE_URL);

    expect(await screen.findByText("Every loaded layer is up to date.")).toBeInTheDocument();
    expect(screen.getByText("Last checked 1 day ago")).toBeInTheDocument();
  });

  it("lists the loaded layers with a newer file or a problem", async () => {
    await addLoadRun({
      layer: "hydro.wetlands",
      state: "TX",
      rows_loaded: 2,
      started_at: "2026-11-01T12:00:00Z",
      finished_at: "2026-11-01T12:00:00Z",
    });
    const checked = "2026-11-19T12:00:00Z";
    await addSourceCheck({
      layer: "hydro.wetlands",
      state: "TX",
      checked_at: checked,
      update_available: true,
    });
    await addSourceCheck({
      layer: "boundaries.places",
      state: "NC",
      checked_at: checked,
      update_available: false,
      error: "HTTP 404 from https://example.gov/nc.zip",
    });

    renderRoute(PAGE_URL);

    const updates = await screen.findByRole("table", { name: "Updates" });
    const wetlands = within(updates).getByRole("row", { name: /wetlands/ });
    expect(within(wetlands).getByText("TX")).toBeInTheDocument();
    expect(within(wetlands).getByText("Newer file available")).toBeInTheDocument();
    expect(within(wetlands).getByText("2026-11-01 07:00")).toBeInTheDocument();
    const places = within(updates).getByRole("row", { name: /places/ });
    expect(
      within(places).getByText("Couldn't check: HTTP 404 from https://example.gov/nc.zip"),
    ).toBeInTheDocument();
  });

  it("shows the check dates in the time zone and style picked in Dates", async () => {
    await addSourceCheck({
      layer: "hydro.wetlands",
      state: "TX",
      checked_at: "2026-11-19T12:00:00Z",
      update_available: false,
    });
    const user = userEvent.setup();
    renderRoute(PAGE_URL);

    await user.click(await screen.findByRole("button", { name: "Dates" }));
    await user.click(await screen.findByRole("combobox", { name: "Time zone" }));
    await user.click(await screen.findByRole("option", { name: "UTC" }));
    await user.click(screen.getByRole("radio", { name: "Full date" }));

    expect(await screen.findByText("Last checked 2026-11-19 12:00Z")).toBeInTheDocument();
  });

  it("checks every loaded source with Check for updates, then shows what it found", async () => {
    await runLoads([{ layer: "hydro.wetlands", state: "NC" }]);
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);

    await user.click(await screen.findByRole("button", { name: "Check for updates" }));

    expect(await screen.findByText("Every loaded layer is up to date.")).toBeInTheDocument();
    expect(sent(requests, CHECKS_URL, "POST")).toHaveLength(1);
    expect(sent(requests, CHECKS_URL, "GET").length).toBeGreaterThan(1);
  });

  it("shows each source while Check for updates runs", async () => {
    // Three states' wetlands come from the busy server, which answers one request a second,
    // so the check takes a few seconds and each state is seen as it's checked.
    const states = ["TX", "LA", "OK"];
    for (const state of states) {
      await addSource({
        ...WETLANDS_SOURCE,
        state,
        download_url: `${providerUrl}/busy/wetlands.zip?for=${state}`,
      });
    }
    await runLoads(states.map((state) => ({ layer: "hydro.wetlands", state })));
    const user = userEvent.setup();
    renderRoute(PAGE_URL);

    await user.click(await screen.findByRole("button", { name: "Check for updates" }));

    expect(
      await screen.findByText(/^Checking wetlands for (LA|OK|TX) \([123] of 3\)$/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("progressbar", { name: "Check for updates progress" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check for updates" })).toBeDisabled();
    await waitFor(() => expect(screen.queryByRole("progressbar")).not.toBeInTheDocument(), {
      timeout: PACED_CHECK_MS,
    });
    expect(screen.getByRole("button", { name: "Check for updates" })).toBeEnabled();
  });

  it("shows why Check for updates couldn't finish", async () => {
    await runLoads([{ layer: "hydro.wetlands", state: "NC" }]);
    const allowNewRows = await refuseNewRows("public.source_checks");
    try {
      const user = userEvent.setup();
      renderRoute(PAGE_URL);

      await user.click(await screen.findByRole("button", { name: "Check for updates" }));

      expect(await screen.findByText(/the database refused this write/)).toBeInTheDocument();
    } finally {
      await allowNewRows();
    }
  });

  it("opens a source's current settings with Edit", async () => {
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    const hydro = await screen.findByRole("table", { name: "hydro" });

    await user.click(within(hydro).getByRole("button", { name: "Edit wetlands, Federal" }));

    const form = await screen.findByRole("dialog", { name: "Edit source" });
    expect(within(form).getByText("wetlands, Federal")).toBeInTheDocument();
    expect(within(form).getByRole("textbox", { name: "Link" })).toHaveValue(
      WETLANDS_SOURCE.download_url,
    );
    expect(within(form).getByRole("textbox", { name: "License" })).toHaveValue("Public domain");
    expect(within(form).getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("saves changes to a source", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    const hydro = await screen.findByRole("table", { name: "hydro" });
    await user.click(within(hydro).getByRole("button", { name: "Edit wetlands, Federal" }));
    const form = await screen.findByRole("dialog", { name: "Edit source" });

    await user.click(within(form).getByRole("checkbox", { name: "Enabled" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(sent(requests, `${SOURCES_URL}/1`, "PATCH")).toHaveLength(1));
    const [save] = sent(requests, `${SOURCES_URL}/1`, "PATCH");
    expect(jsonBody(save)).toEqual({
      download_url: WETLANDS_SOURCE.download_url,
      access_type: "file",
      format: "ESRI Shapefile",
      source_layer: null,
      file_name: null,
      keep: null,
      clip_to_state: false,
      license: "Public domain",
      attribution: null,
      is_enabled: false,
    });
    await waitFor(async () => {
      const saved = await (await fetch(SOURCES_URL)).json();
      expect(saved).toContainEqual(expect.objectContaining({ id: 1, is_enabled: false }));
    });
  });

  it("checks a share link with its file name", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user, shareUrl);
    await user.click(screen.getByRole("radio", { name: "Share" }));
    expect(screen.getByRole("button", { name: "Check link" })).toBeDisabled();

    await user.type(screen.getByRole("textbox", { name: "File name" }), "pipeline{{county}.zip");
    await checkLink(user, "ESRI Shapefile");

    const [check] = sent(requests, CHECK_URL, "POST");
    expect(jsonBody(check)).toMatchObject({
      access_type: "share",
      file_name: "pipeline{county}.zip",
    });
  });

  it("saves a share source with its file name and layer name", async () => {
    const requests = watchRequests();
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await startNewSource(user, shareUrl);
    await user.click(screen.getByRole("radio", { name: "Share" }));
    await user.type(screen.getByRole("textbox", { name: "File name" }), "pipeline{{county}.zip");
    await checkLink(user, "ESRI Shapefile");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    await user.type(screen.getByRole("textbox", { name: "Layer name" }), "pipe{{county}l");
    expect(screen.getByLabelText("Fields")).toHaveTextContent("SYSTEM_NO, COMMODITY");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(sent(requests, SOURCES_URL, "POST")).toHaveLength(1));
    const [save] = sent(requests, SOURCES_URL, "POST");
    expect(jsonBody(save)).toMatchObject({
      access_type: "share",
      format: "ESRI Shapefile",
      file_name: "pipeline{county}.zip",
      source_layer: "pipe{county}l",
    });
  });

  it("opens a share source's file name and layer name with Edit", async () => {
    await addSource({
      layer: "energy.pipelines",
      state: "TX",
      download_url: shareUrl,
      access_type: "share",
      format: "ESRI Shapefile",
      file_name: "pipeline{county}.zip",
      source_layer: "pipe{county}l",
    });
    const user = userEvent.setup();
    renderRoute(PAGE_URL);
    await user.click(await screen.findByRole("button", { name: "Edit pipelines, TX" }));

    const form = await screen.findByRole("dialog", { name: "Edit source" });
    expect(within(form).getByRole("radio", { name: "Share" })).toBeChecked();
    expect(within(form).getByRole("textbox", { name: "File name" })).toHaveValue(
      "pipeline{county}.zip",
    );
    expect(within(form).getByRole("textbox", { name: "Layer name" })).toHaveValue("pipe{county}l");
    expect(within(form).getByRole("button", { name: "Save" })).toBeEnabled();
  });
});
