import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { chmodSync, mkdtempSync, rmSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { format } from "node:url";

import { PostgreSqlContainer, type StartedPostgreSqlContainer } from "@testcontainers/postgresql";
import { GenericContainer, type StartedTestContainer, Wait } from "testcontainers";
import type { TestProject } from "vite-plus/test/node";

declare module "vitest" {
  export interface ProvidedContext {
    /** The real API the tests talk to, such as `http://127.0.0.1:41234`. */
    apiUrl: string;
    /** The reference database the API uses, for setting up and clearing test data. */
    databaseUrl: string;
    /** The provider server holding the test datasets, such as `http://localhost:32768`. */
    providerUrl: string;
    /** The RRC-style share on the share server, such as `http://localhost:32769/rrc/link/share`. */
    shareUrl: string;
  }
}

const REPO_ROOT = resolve(import.meta.dirname, "../../..");
const API_DIR = join(REPO_ROOT, "api");

// The same images the API tests use (api/tests/conftest.py).
const POSTGIS_IMAGE = "docker.io/postgis/postgis:18-3.6";
const NGINX_IMAGE = "docker.io/library/nginx:alpine";
const PYTHON_IMAGE = "docker.io/library/python:3.14-alpine";

// How long the API is given to start answering.
const API_START_TIMEOUT_MS = 60_000;

// How much of the API's latest output is kept, to show with a failed start.
const API_OUTPUT_KEPT = 20_000;

/**
 * Ask the operating system for a free port for the API.
 */
async function freePort(): Promise<number> {
  return new Promise((resolvePort, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => {
        if (address === null || typeof address === "string") {
          reject(new Error("No port was given"));
        } else {
          resolvePort(address.port);
        }
      });
    });
  });
}

/**
 * Run a command in the API folder with the test environment, and fail if it fails.
 */
function runInApi(args: string[], env: NodeJS.ProcessEnv): void {
  const result = spawnSync("uv", args, { cwd: API_DIR, env, encoding: "utf8" });
  if (result.status !== 0) {
    throw new Error(`uv ${args.join(" ")} failed:\n${result.stdout}\n${result.stderr}`);
  }
}

/**
 * Keep the latest output the API writes, both streams together, to show if it fails.
 *
 * Returns a function that gives the output kept so far.
 */
function keepOutput(api: ChildProcess): () => string {
  let output = "";
  const keep = (chunk: Buffer) => {
    output = (output + chunk.toString()).slice(-API_OUTPUT_KEPT);
  };
  api.stdout?.on("data", keep);
  api.stderr?.on("data", keep);
  return () => output;
}

/**
 * Wait until the API answers its health check.
 *
 * A failed start's error ends with the API's latest output, such as a Python traceback.
 */
async function waitForApi(apiUrl: string, api: ChildProcess, output: () => string): Promise<void> {
  const givesUp = Date.now() + API_START_TIMEOUT_MS;
  while (Date.now() < givesUp) {
    if (api.exitCode !== null) {
      throw new Error(
        `The API stopped while starting, with exit code ${api.exitCode}. Its output:\n${output()}`,
      );
    }
    try {
      const response = await fetch(`${apiUrl}/api/health`);
      if (response.ok) return;
    } catch {
      // Not listening yet.
    }
    await new Promise((wait) => setTimeout(wait, 250));
  }
  throw new Error(
    `The API didn't answer within ${API_START_TIMEOUT_MS / 1000} seconds. Its output:\n${output()}`,
  );
}

/**
 * Start everything the web tests talk to, for real, before any test runs.
 *
 * - A PostGIS container holding the reference database, migrated to head.
 * - An nginx container serving the test datasets, the way a provider's server does.
 * - A Python container running the share server (api/tests/share_server.py), which
 *   answers like the RRC's GoAnywhere share.
 * - The real API, run from `api/` with uv, pointed at that database.
 *
 * Returns the function that stops them after the last test.
 */
export default async function setup(project: TestProject): Promise<() => Promise<void>> {
  const provided = mkdtempSync(join(tmpdir(), "atlas-provider-"));
  // nginx runs as its own user in the container, so the folder must be readable by all.
  chmodSync(provided, 0o755);
  const shares = mkdtempSync(join(tmpdir(), "atlas-shares-"));
  chmodSync(shares, 0o755);
  const workDir = mkdtempSync(join(tmpdir(), "atlas-api-"));
  let postgres: StartedPostgreSqlContainer | undefined;
  let nginx: StartedTestContainer | undefined;
  let shareServer: StartedTestContainer | undefined;
  let api: ChildProcess | undefined;

  const teardown = async (): Promise<void> => {
    api?.kill();
    await nginx?.stop();
    await shareServer?.stop();
    await postgres?.stop();
    rmSync(provided, { recursive: true, force: true });
    rmSync(shares, { recursive: true, force: true });
    rmSync(workDir, { recursive: true, force: true });
  };

  try {
    postgres = await new PostgreSqlContainer(POSTGIS_IMAGE)
      .withDatabase("reference")
      // The API's settings need a database password of at least 18 characters.
      .withPassword("test-password-not-a-secret")
      // The image runs every .sql file here when the database is first created.
      .withCopyFilesToContainer([
        {
          source: join(REPO_ROOT, "deploy/local/reference-setup.sql"),
          target: "/docker-entrypoint-initdb.d/20-reference-setup.sql",
        },
      ])
      .start();
    nginx = await new GenericContainer(NGINX_IMAGE)
      .withBindMounts([{ source: provided, target: "/usr/share/nginx/html", mode: "ro" }])
      .withCopyFilesToContainer([
        { source: join(API_DIR, "tests/nginx.conf"), target: "/etc/nginx/conf.d/default.conf" },
      ])
      .withExposedPorts(80)
      // The port opens on this machine before nginx answers in the container, so wait for
      // a real answer.
      .withWaitStrategy(Wait.forHttp("/no-content/", 80).forStatusCode(204))
      .start();
    shareServer = await new GenericContainer(PYTHON_IMAGE)
      .withBindMounts([{ source: shares, target: "/share", mode: "ro" }])
      .withCopyFilesToContainer([
        { source: join(API_DIR, "tests/share_server.py"), target: "/share_server.py" },
      ])
      .withCommand(["python", "/share_server.py"])
      .withExposedPorts(8000)
      // A request sent before the server listens in the container is reset, so wait for the
      // server's own "listening" line.
      .withWaitStrategy(Wait.forLogMessage("Serving shares from"))
      .start();

    const apiPort = await freePort();
    const database = {
      HOST: postgres.getHost(),
      PORT: String(postgres.getPort()),
      USER: postgres.getUsername(),
      PASSWORD: postgres.getPassword(),
      NAME: "reference",
      SSLMODE: "disable",
      SSLROOTCERT: "",
    };
    // Every setting the API reads, so nothing comes from the developer's .env.
    const env: NodeJS.ProcessEnv = {
      ...process.env,
      ...Object.fromEntries(
        Object.entries(database).flatMap(([name, value]) => [
          [`DATABASE_${name}`, value],
          [`REFERENCE_DATABASE_${name}`, value],
        ]),
      ),
      APP_ENV: "development",
      LOG_LEVEL: "",
      LOG_DIR: join(workDir, "logs"),
      REFERENCE_WORK_DIR: join(workDir, "reference"),
      API_HOST: "127.0.0.1",
      API_PORT: String(apiPort),
      // Up to 4 loads at once, 3 on one server, as the API's own defaults.
      REFERENCE_MAX_LOADS: "4",
      REFERENCE_LOADS_PER_HOST: "3",
      REFERENCE_HOST_LOAD_LIMITS: "{}",
      // A load stops after 10 seconds, so a test that holds load slots frees them quickly.
      REFERENCE_LOAD_TIMEOUT: "10",
    };

    runInApi(["run", "alembic", "-n", "reference", "upgrade", "head"], env);
    // The datasets the tests load and check, built the way the API tests build theirs.
    runInApi(["run", "python", "-m", "tests.web_datasets", provided, shares], env);

    api = spawn("uv", ["run", "python", "main.py"], { cwd: API_DIR, env });
    const apiOutput = keepOutput(api);
    // Both servers answer plain HTTP, the API on this machine and nginx in its container.
    const apiUrl = format({ protocol: "http", hostname: "127.0.0.1", port: apiPort });
    await waitForApi(apiUrl, api, apiOutput);

    const { HOST, PORT, USER, PASSWORD } = database;
    project.provide("apiUrl", apiUrl);
    project.provide("databaseUrl", `postgres://${USER}:${PASSWORD}@${HOST}:${PORT}/reference`);
    const shareAddress = format({
      protocol: "http",
      hostname: shareServer.getHost(),
      port: shareServer.getMappedPort(8000),
    });
    project.provide("shareUrl", `${shareAddress}/rrc/link/share`);
    project.provide(
      "providerUrl",
      format({ protocol: "http", hostname: nginx.getHost(), port: nginx.getMappedPort(80) }),
    );
  } catch (error) {
    await teardown();
    throw error;
  }

  return teardown;
}
