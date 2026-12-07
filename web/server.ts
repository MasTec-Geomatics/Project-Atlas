import { stat } from "node:fs/promises";
import { join, normalize, sep } from "node:path";

const DIST_DIR = join(import.meta.dirname, "dist");
const API_URL = process.env.API_URL ?? "http://localhost:8000";
const PORT = Number(process.env.PORT ?? "3000");

/**
 * Check whether a path points to a regular file.
 * @param path - Absolute path to check.
 * @returns True if the path exists and is a file.
 */
async function isFile(path: string): Promise<boolean> {
  try {
    return (await stat(path)).isFile();
  } catch {
    return false;
  }
}

/**
 * Check whether a request path belongs to the API.
 * @param pathname - The URL path of the request.
 * @returns True for `/api` and anything under `/api/`.
 */
function isApiPath(pathname: string): boolean {
  return pathname === "/api" || pathname.startsWith("/api/");
}

/**
 * Forward a request to the API and return its response unchanged.
 * @param request - The incoming request.
 * @param url - The parsed URL of the incoming request.
 * @returns The API's response, or a 502 if the API can't be reached.
 */
async function forwardToApi(request: Request, url: URL): Promise<Response> {
  try {
    return await fetch(new URL(url.pathname + url.search, API_URL), {
      method: request.method,
      headers: request.headers,
      body: request.body,
      redirect: "manual",
    });
  } catch {
    return new Response("The API is not reachable.", { status: 502 });
  }
}

Bun.serve({
  port: PORT,
  async fetch(request, server) {
    const url = new URL(request.url);

    if (isApiPath(url.pathname)) {
      // API responses can stream for longer than Bun's 10-second idle timeout, so turn it off for this request.
      server.timeout(request, 0);
      return forwardToApi(request, url);
    }

    const filePath = normalize(join(DIST_DIR, url.pathname));
    if (filePath.startsWith(DIST_DIR + sep) && (await isFile(filePath))) {
      return new Response(Bun.file(filePath));
    }

    return new Response(Bun.file(join(DIST_DIR, "index.html")));
  },
});
