import { screen } from "@testing-library/react";
import { describe, expect, it } from "vite-plus/test";

import { renderRoute } from "@/test/render";

describe("HomePage", () => {
  it("shows the Atlas heading", async () => {
    renderRoute("/");

    expect(await screen.findByRole("heading", { name: "Project Atlas" })).toBeInTheDocument();
  });

  it("shows dev as the version when the build has no version", async () => {
    renderRoute("/");

    expect(await screen.findByText("dev")).toBeInTheDocument();
  });

  it("links to the Reference Loaders page", async () => {
    renderRoute("/");

    const link = await screen.findByRole("link", { name: "Reference Loaders" });
    expect(link).toHaveAttribute("href", "/admin/reference");
  });
});
