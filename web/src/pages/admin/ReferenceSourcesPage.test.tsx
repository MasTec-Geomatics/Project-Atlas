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
  it("says how many loads were checked, and which need a check after a source edit", async () => {
    await loadWetlands();
    const unchecked = renderRoute("/admin/reference/sources");
    expect(await screen.findByText("Not checked for updates yet")).toBeInTheDocument();
    expect(screen.getByText(/Loads not checked: 1\./)).toBeInTheDocument();
    unchecked.unmount();

    const check = await fetch("/api/v1/reference/sources/checks", { method: "POST" });
    await check.text();
    const page = renderRoute("/admin/reference/sources");
    expect(
      await screen.findByText("The latest source checks found no updates. Loads checked: 1."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Loads not checked/)).not.toBeInTheDocument();
    page.unmount();

    const sources = (await (await fetch("/api/v1/reference/sources")).json()) as {
      id: number;
      layer: string;
    }[];
    const wetlands = sources.find((source) => source.layer === "hydro.wetlands");
    await fetch(`/api/v1/reference/sources/${wetlands?.id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_layer: "other" }),
    });
    renderRoute("/admin/reference/sources");

    expect(await screen.findByText(/Loads not checked: 1\./)).toBeInTheDocument();
    expect(screen.queryByText(/found no updates/)).not.toBeInTheDocument();
  });
});
