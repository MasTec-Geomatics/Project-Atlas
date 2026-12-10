import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vite-plus/test";

import { addWetlandsAndStates, clearReference, waitForLoadsToFinish } from "@/test/reference";
import { renderRoute } from "@/test/render";

// The test talks to the real API (src/test/globalSetup.ts).

async function loadWetlands() {
  await fetch("/api/v1/reference/loads", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify([{ layer: "hydro.wetlands", state: "TX" }]),
  });
  await waitForLoadsToFinish();
}

beforeEach(async () => {
  await waitForLoadsToFinish();
  await clearReference();
  await addWetlandsAndStates();
});

describe("/admin/reference/sources updates", () => {
  it("says there are no updates only while the newest load has been checked", async () => {
    await loadWetlands();
    const unchecked = renderRoute("/admin/reference/sources");
    expect(await screen.findByText("Not checked for updates yet")).toBeInTheDocument();
    expect(screen.getByText(/Loads not checked: 1\./)).toBeInTheDocument();
    unchecked.unmount();

    const check = await fetch("/api/v1/reference/sources/checks", { method: "POST" });
    await check.text();
    const page = renderRoute("/admin/reference/sources");
    expect(await screen.findByText("No updates found. Loads checked: 1.")).toBeInTheDocument();
    expect(screen.queryByText(/Loads not checked/)).not.toBeInTheDocument();
    page.unmount();

    await loadWetlands();
    renderRoute("/admin/reference/sources");

    expect(await screen.findByText(/Loads not checked: 1\./)).toBeInTheDocument();
    expect(screen.queryByText(/No updates found/)).not.toBeInTheDocument();
  });
});
