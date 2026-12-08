import { format } from "node:url";

import { describe, expect, it } from "vite-plus/test";

import { ApiError, customFetch } from "@/api/fetcher";
import { providerTestUrl } from "@/test/reference";

async function catchError(promise: Promise<unknown>): Promise<unknown> {
  try {
    await promise;
  } catch (error) {
    return error;
  }
  throw new Error("Expected the request to throw");
}

describe("customFetch", () => {
  it("returns the data, status, and headers for a 2xx JSON response", async () => {
    const result = await customFetch<{ data: unknown; status: number; headers: Headers }>(
      "/api/v1/reference/states",
      { method: "GET" },
    );

    expect(result.data).toContainEqual({ code: "TX", name: "Texas" });
    expect(result.status).toBe(200);
    expect(result.headers.get("content-type")).toBe("application/json");
  });

  it("returns null data for a 204 response", async () => {
    const result = await customFetch<{ data: unknown; status: number }>(
      `${providerTestUrl}/no-content/`,
      { method: "GET" },
    );

    expect(result.status).toBe(204);
    expect(result.data).toBeNull();
  });

  it("throws ApiError with the status and FastAPI's error body for a JSON error", async () => {
    const error = await catchError(
      customFetch("/api/v1/reference/sources/1", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ access_type: "ftp" }),
      }),
    );

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      method: "PATCH",
      url: "/api/v1/reference/sources/1",
      status: 422,
      message: "PATCH /api/v1/reference/sources/1 failed with status 422",
    });
    expect((error as ApiError).body).toMatchObject({
      detail: [expect.objectContaining({ loc: ["body", "access_type"] })],
    });
  });

  it("throws ApiError with the status and the text body for an error that is not JSON", async () => {
    const url = `${providerTestUrl}/unavailable/states.zip`;

    const error = await catchError(customFetch(url, { method: "GET" }));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 503 });
    expect((error as ApiError).body).toEqual(expect.stringContaining("503"));
  });

  it("throws ApiError with status 0 and the original error as its cause when no response arrives", async () => {
    // Nothing listens on port 9 (discard), so the connection is refused.
    const url = format({ protocol: "http", hostname: "127.0.0.1", port: 9, pathname: "/states" });

    const error = await catchError(customFetch(url, { method: "GET" }));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 0,
      body: null,
      message: `GET ${url} failed before a response arrived`,
    });
    expect((error as ApiError).cause).toBeInstanceOf(TypeError);
  });

  it("rethrows the abort error unchanged when the request is cancelled", async () => {
    const controller = new AbortController();
    controller.abort();

    const error = await catchError(
      customFetch("/api/v1/reference/states", { method: "GET", signal: controller.signal }),
    );

    expect(error).not.toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ name: "AbortError" });
  });
});
