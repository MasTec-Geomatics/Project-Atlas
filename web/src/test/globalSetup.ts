import { chmodSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { format } from "node:url";

import { PostgreSqlContainer, type StartedPostgreSqlContainer } from "@testcontainers/postgresql";
import {
  GenericContainer,
  Network,
  type StartedNetwork,
  type StartedTestContainer,
  Wait,
} from "testcontainers";
import type { TestProject } from "vite-plus/test/node";

declare module "vitest" {
  export interface ProvidedContext {
    /** The real API the tests talk to, such as `http://localhost:32772`. */
    apiUrl: string;
    /** The reference database the API uses, for setting up and clearing test data. */
    databaseUrl: string;
    /** The provider server as the API reaches it, for the links in sources. */
    providerUrl: string;
    /** The provider server as the tests reach it, such as `http://localhost:32770`. */
    providerTestUrl: string;
    /** The RRC-style share as the API reaches it, for the links in sources. */
    shareUrl: string;
  }
}

const REPO_ROOT = resolve(import.meta.dirname, "../../..");
const API_DIR = join(REPO_ROOT, "api");

// The same images the API tests use (api/tests/conftest.py).
const POSTGIS_IMAGE = "docker.io/postgis/postgis:18-3.6";
const NGINX_IMAGE = "docker.io/library/nginx:alpine";
const PYTHON_IMAGE = "docker.io/library/python:3.14-alpine";

// The API image is built from api/Containerfile, the same file the release builds.
const API_IMAGE = "localhost/atlas-api-test";

// The database password; the API's settings need at least 18 characters.
const DATABASE_PASSWORD = "test-password-not-a-secret";

// How much of the API container's latest output is kept, to show if it fails to start.
const API_OUTPUT_KEPT = 20_000;

/**
 * A folder on this machine that the containers share, open to every user.
 *
 * The API container writes the test datasets here as its own user, and nginx and the share
 * server read them as theirs.
 */
function sharedFolder(prefix: string): string {
  const folder = mkdtempSync(join(tmpdir(), prefix));
  chmodSync(folder, 0o777);
  return folder;
}

/**
 * A plain HTTP address, such as `http://provider` on the container network.
 */
function httpUrl(hostname: string, port?: number): string {
  return format({ protocol: "http", hostname, port });
}

/**
 * Start everything the web tests talk to, for real, in containers, before any test runs.
 *
 * - PostGIS, holding the reference database.
 * - nginx, serving the test datasets the way a provider's server does.
 * - The share server (api/tests/share_server.py), answering like the RRC's GoAnywhere share.
 * - The API, built from api/Containerfile. It migrates the database to head, then serves.
 *
 * They share one container network, so the API reaches the others by name. The test
 * datasets are built inside the API container, with its own GDAL (api/tests/web_datasets.py).
 *
 * Returns the function that stops them after the last test.
 */
export default async function setup(project: TestProject): Promise<() => Promise<void>> {
  const provided = sharedFolder("atlas-provider-");
  const shares = sharedFolder("atlas-shares-");
  let network: StartedNetwork | undefined;
  let postgres: StartedPostgreSqlContainer | undefined;
  let nginx: StartedTestContainer | undefined;
  let shareServer: StartedTestContainer | undefined;
  let api: StartedTestContainer | undefined;

  const teardown = async (): Promise<void> => {
    // The API container wrote the test datasets as its own user, so this machine's user
    // can't delete them. The container deletes them, then this machine removes the folders.
    await api?.exec(["find", "/provider", "/shares", "-mindepth", "1", "-delete"]);
    await api?.stop();
    await shareServer?.stop();
    await nginx?.stop();
    await postgres?.stop();
    await network?.stop();
    rmSync(provided, { recursive: true, force: true });
    rmSync(shares, { recursive: true, force: true });
  };

  let apiOutput = "";
  try {
    network = await new Network().start();
    postgres = await new PostgreSqlContainer(POSTGIS_IMAGE)
      .withNetwork(network)
      .withNetworkAliases("postgis")
      .withDatabase("reference")
      .withPassword(DATABASE_PASSWORD)
      // The image runs every .sql file here when the database is first created.
      .withCopyFilesToContainer([
        {
          source: join(REPO_ROOT, "deploy/local/reference-setup.sql"),
          target: "/docker-entrypoint-initdb.d/20-reference-setup.sql",
        },
      ])
      .start();
    nginx = await new GenericContainer(NGINX_IMAGE)
      .withNetwork(network)
      .withNetworkAliases("provider")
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
      .withNetwork(network)
      .withNetworkAliases("shares")
      .withBindMounts([{ source: shares, target: "/share", mode: "ro" }])
      .withCopyFilesToContainer([
        { source: join(API_DIR, "tests/share_server.py"), target: "/share_server.py" },
      ])
      .withCommand(["python", "/share_server.py"])
      // A request sent before the server listens in the container is reset, so wait for the
      // server's own "listening" line.
      .withWaitStrategy(Wait.forLogMessage("Serving shares from"))
      .start();

    const database = {
      HOST: "postgis",
      PORT: "5432",
      USER: postgres.getUsername(),
      PASSWORD: DATABASE_PASSWORD,
      NAME: "reference",
      SSLMODE: "disable",
      SSLROOTCERT: "",
    };
    const apiImage = await GenericContainer.fromDockerfile(REPO_ROOT, "api/Containerfile")
      .withBuildkit()
      .build(API_IMAGE, { deleteOnExit: false });
    api = await apiImage
      .withNetwork(network)
      .withEnvironment({
        // Every setting the API reads.
        ...Object.fromEntries(
          Object.entries(database).flatMap(([name, value]) => [
            [`DATABASE_${name}`, value],
            [`REFERENCE_DATABASE_${name}`, value],
          ]),
        ),
        APP_ENV: "development",
        LOG_LEVEL: "",
        LOG_DIR: "/tmp/atlas-logs",
        REFERENCE_WORK_DIR: "/tmp/atlas-reference",
        API_HOST: "0.0.0.0",
        API_PORT: "8000",
        // Up to 4 loads at once, 3 on one server, as the API's own defaults.
        REFERENCE_MAX_LOADS: "4",
        REFERENCE_SOURCE_MAINTAINER_TOKEN: "test-reference-maintainer",
        REFERENCE_LOADS_PER_HOST: "3",
        REFERENCE_HOST_LOAD_LIMITS: "{}",
        // A load stops after 10 seconds, so a slow load never holds up the next test long.
        REFERENCE_LOAD_TIMEOUT: "10",
      })
      .withBindMounts([
        { source: provided, target: "/provider", mode: "rw" },
        { source: shares, target: "/shares", mode: "rw" },
      ])
      .withCommand([
        "sh",
        "-c",
        "/app/.venv/bin/alembic -n reference upgrade head && exec /app/.venv/bin/python main.py",
      ])
      .withLogConsumer((stream) => {
        stream.on("data", (chunk: Buffer | string) => {
          apiOutput = (apiOutput + chunk.toString()).slice(-API_OUTPUT_KEPT);
        });
      })
      .withExposedPorts(8000)
      .withWaitStrategy(Wait.forHttp("/api/health", 8000).forStatusCode(200))
      .start();

    // The datasets the tests load and check, built the way the API tests build theirs.
    const built = await api.exec([
      "/app/.venv/bin/python",
      "-m",
      "tests.web_datasets",
      "/provider",
      "/shares",
    ]);
    if (built.exitCode !== 0) {
      throw new Error(`Building the test datasets failed:\n${built.output}`);
    }

    project.provide("apiUrl", httpUrl(api.getHost(), api.getMappedPort(8000)));
    project.provide(
      "databaseUrl",
      `postgres://${database.USER}:${DATABASE_PASSWORD}@${postgres.getHost()}:${postgres.getPort()}/reference`,
    );
    project.provide("providerUrl", httpUrl("provider"));
    project.provide("providerTestUrl", httpUrl(nginx.getHost(), nginx.getMappedPort(80)));
    project.provide("shareUrl", `${httpUrl("shares", 8000)}/rrc/link/share`);
  } catch (error) {
    await teardown();
    const output = apiOutput === "" ? "" : `\nThe API container's output:\n${apiOutput}`;
    throw new Error(`Starting the test containers failed: ${String(error)}${output}`, {
      cause: error,
    });
  }

  return teardown;
}
