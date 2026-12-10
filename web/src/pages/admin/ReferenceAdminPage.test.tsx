import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";

import type { LoadRequest, StateRead } from "@/api/generated";
import {
  addSource,
  addWetlandsAndStates,
  clearReference,
  waitForLoadsToFinish,
} from "@/test/reference";
import { renderRoute } from "@/test/render";

// Every test talks to the real API (src/test/globalSetup.ts). Each starts with two layers
// that have a federal source, hydro.wetlands and boundaries.states, and two that can't be
// loaded for all states: hydro.streams has only a Texas source, and hydro.lakes has a Texas
// source and a disabled federal one. hydro.wetlands has a Texas source too.

const PAGE_URL = "/admin/reference";
const LOADS_URL = "/api/v1/reference/loads";
const ALL_STATES = "All states (Federal only)";

/**
 * Pick an option in the States box by its full label.
 */
async function pickState(label: string) {
  const user = userEvent.setup();
  await user.type(await screen.findByRole("combobox", { name: "States" }), label);
  await user.click(await screen.findByRole("option", { name: label }));
}

/**
 * Check a box, press Load, and return the layer and state pairs the API accepted.
 */
async function load(box: string): Promise<LoadRequest[]> {
  const requests = vi.spyOn(globalThis, "fetch");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("checkbox", { name: box }));
  await user.click(screen.getByRole("button", { name: "Load" }));

  const isLoadRequest = ([url, init]: Parameters<typeof fetch>) =>
    url === LOADS_URL && init?.method === "POST";
  await waitFor(() => expect(requests.mock.calls.filter(isLoadRequest)).toHaveLength(1));
  const index = requests.mock.calls.findIndex(isLoadRequest);
  const response = await requests.mock.results[index].value;
  expect(response.status).toBe(202);
  const body = requests.mock.calls[index][1]?.body;
  if (typeof body !== "string") throw new Error("Expected a JSON string body");
  return JSON.parse(body) as LoadRequest[];
}

beforeEach(async () => {
  await waitForLoadsToFinish();
  await clearReference();
  await addWetlandsAndStates();
  await addSource({ layer: "hydro.wetlands", state: "TX" });
  await addSource({ layer: "hydro.streams", state: "TX" });
  await addSource({ layer: "hydro.lakes", state: "TX" });
  await addSource({ layer: "hydro.lakes", is_enabled: false });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("/admin/reference all states", () => {
  it("shows only the layers with an enabled federal source", async () => {
    renderRoute(PAGE_URL);

    await pickState(ALL_STATES);

    expect(await screen.findByRole("columnheader", { name: "wetlands" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "states" })).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "streams" })).not.toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "lakes" })).not.toBeInTheDocument();
  });

  it("selects only the layers shown with Select all", async () => {
    renderRoute(PAGE_URL);
    await pickState(ALL_STATES);
    await screen.findByRole("columnheader", { name: "wetlands" });

    await userEvent.setup().click(screen.getByRole("button", { name: "Select all" }));

    expect(screen.getByText("2 loads selected")).toBeInTheDocument();
  });

  it("says so when no layer has an enabled federal source", async () => {
    await clearReference();
    await addSource({ layer: "hydro.streams", state: "TX" });
    renderRoute(PAGE_URL);

    await pickState(ALL_STATES);

    expect(await screen.findByText("No layer has an enabled federal source.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("asks for federal sources only, for every state", async () => {
    const response = await fetch("/api/v1/reference/states");
    const states = (await response.json()) as StateRead[];
    renderRoute(PAGE_URL);
    await pickState(ALL_STATES);

    const sent = await load(`Load wetlands for ${ALL_STATES}`);

    expect(sent).toEqual(
      states.map(({ code }) => ({ layer: "hydro.wetlands", state: code, federal_only: true })),
    );
  });

  it("shows every layer, and allows state sources, for a state picked on its own", async () => {
    renderRoute(PAGE_URL);
    await pickState("Texas (TX)");

    expect(await screen.findByRole("columnheader", { name: "streams" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "lakes" })).toBeInTheDocument();
    const sent = await load("Load wetlands for TX");

    expect(sent).toEqual([{ layer: "hydro.wetlands", state: "TX", federal_only: false }]);
  });
});
