import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vite-plus/test";

import { addWetlandsAndStates, clearReference, waitForLoadsToFinish } from "@/test/reference";
import { renderRoute } from "@/test/render";

// The test talks to the real API (src/test/globalSetup.ts).

async function loadWetlands(federalOnly = false) {
  await fetch("/api/v1/reference/loads", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify([{ layer: "hydro.wetlands", state: "TX", federal_only: federalOnly }]),
  });
  await waitForLoadsToFinish();
}

async function editWetlandsSource() {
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

    await editWetlandsSource();
    renderRoute("/admin/reference/sources");

    expect(await screen.findByText(/Loads not checked: 1\./)).toBeInTheDocument();
    expect(screen.queryByText(/found no updates/)).not.toBeInTheDocument();
  });

  it("says an update is for a load from federal sources only", async () => {
    await loadWetlands(true);
    await editWetlandsSource();
    const check = await fetch("/api/v1/reference/sources/checks", { method: "POST" });
    await check.text();

    renderRoute("/admin/reference/sources");

    expect(await screen.findByText(/Newer file available/)).toBeInTheDocument();
    expect(screen.getByText(/Loaded from federal sources only\./)).toBeInTheDocument();
  });

  it("updates the counts after a source is edited on the page", async () => {
    await loadWetlands();
    const check = await fetch("/api/v1/reference/sources/checks", { method: "POST" });
    await check.text();
    const user = userEvent.setup();
    renderRoute("/admin/reference/sources");
    expect(await screen.findByText(/Loads checked: 1\./)).toBeInTheDocument();

    await user.click(await screen.findByRole("button", { name: /Edit.*wetlands/i }));
    await user.click(await screen.findByLabelText("Enabled"));
    await user.click(await screen.findByRole("button", { name: "Save" }));

    expect(await screen.findByText(/Loads not checked: 1\./)).toBeInTheDocument();
    expect(screen.queryByText(/Loads checked/)).not.toBeInTheDocument();
  });
});

describe("/admin/reference/sources heavy scheduling", () => {
  it("preserves a concurrent Heavy change until the switch is edited", async () => {
    const sourceUrl = "/api/v1/reference/sources";
    async function wetlandsSource() {
      const sources = (await (await fetch(sourceUrl)).json()) as {
        id: number;
        layer: string;
        is_heavy: boolean;
      }[];
      return sources.find((source) => source.layer === "hydro.wetlands")!;
    }

    const user = userEvent.setup();
    const page = renderRoute("/admin/reference/sources");
    const edit = { name: /Edit.*wetlands/i };
    const save = { name: "Save" };
    await user.click(await screen.findByRole("button", edit));
    expect(await screen.findByRole("switch", { name: /^Heavy\b/ })).not.toBeChecked();

    const source = await wetlandsSource();
    const concurrent = await fetch(`${sourceUrl}/${source.id}`, {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        "X-Reference-Maintainer-Token": "test-reference-maintainer",
      },
      body: JSON.stringify({ is_heavy: true }),
    });
    expect(concurrent.ok).toBe(true);

    await user.type(screen.getByLabelText("Attribution"), "Updated credit");
    await user.click(screen.getByRole("button", save));
    await waitFor(() => expect(screen.queryByRole("button", save)).not.toBeInTheDocument());
    expect((await wetlandsSource()).is_heavy).toBe(true);
    page.unmount();
    renderRoute("/admin/reference/sources");

    await user.click(await screen.findByRole("button", edit));
    const heavy = await screen.findByRole("switch", { name: /^Heavy\b/ });
    expect(heavy).toBeChecked();
    await user.click(heavy);
    await user.type(
      await screen.findByLabelText(/^Source maintainer token/),
      "test-reference-maintainer",
    );
    await user.click(screen.getByRole("button", save));
    await waitFor(() => expect(screen.queryByRole("button", save)).not.toBeInTheDocument());
    expect((await wetlandsSource()).is_heavy).toBe(false);
  });
});
