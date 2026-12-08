import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";

import {
  addSource,
  addWetlandsAndStates,
  clearReference,
  waitForLoadsToFinish,
} from "@/test/reference";
import { renderRoute } from "@/test/render";

// Every test talks to the real API, which reads the PostGIS test database and loads files
// from the provider server (src/test/globalSetup.ts). Each test starts with two layers,
// Wetlands (hydro.wetlands) and States (boundaries.states), each with a federal source.

const PAGE_URL = "/admin/reference";

const LOADS_URL = "/api/v1/reference/loads";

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
});
