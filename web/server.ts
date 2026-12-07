import { stat } from "node:fs/promises";
import { join, normalize, sep } from "node:path";

/** Folder with the built app (`vp build` output). */
const DIST_DIR = join(import.meta.dirname, "dist");

/** where the API listens. Containers in the same pod share localhost. */
const API_URL = process.env.API_URL ?? "http://localhost:8000";

/** Port this server listens on. */
const PORT = Number(process.env.PORT ?? "3000");

/** True when `path` is an existing file (not a folder). */
async function isFile(path: string): Promise<boolean> {
  try {
    return (await stat(path)).isFile();
  } catch {
    return false;
  }
}

/** True for `/api` and anything under it. */
function isApiPath(pathname: string): boolean {
  return pathname === "/api" || pathname.startsWith("/api/");
}

/** Send the request on to the API and return its response unchanged. */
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
  async fetch(request) {
    const url = new URL(request.url);

    if (isApiPath(url.pathname)) {
      return forwardToApi(request, url);
    }

    // A built file, such as /assets/index-abc123.js
    const filePath = normalize(join(DIST_DIR, url.pathname));
    if (filePath.startsWith(DIST_DIR + sep) && (await isFile(filePath))) {
      return new Response(Bun.file(filePath));
    }

    // Anything else is a page route, such as /admin/reference,
    // which the React router handles in the browser
    return new Response(Bun.file(join(DIST_DIR, "index.html")));
  },
});
