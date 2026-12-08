import { tanstackRouter } from "@tanstack/router-plugin/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, lazyPlugins } from "vite-plus";

// https://vite.dev/config/
export default defineConfig({
  fmt: {
    ignorePatterns: ["src/routeTree.gen.ts", "src/api/generated.ts"],
  },
  lint: {
    ignorePatterns: ["src/routeTree.gen.ts", "src/api/generated.ts"],
    plugins: ["react", "typescript", "oxc"],
    rules: {
      "react/rules-of-hooks": "error",
      "react/only-export-components": [
        "warn",
        {
          allowConstantExport: true,
        },
      ],
      "vite-plus/prefer-vite-plus-imports": "error",
    },
    options: {
      typeAware: true,
      typeCheck: true,
    },
    jsPlugins: [
      {
        name: "vite-plus",
        specifier: "vite-plus/oxlint-plugin",
      },
    ],
  },
  plugins: lazyPlugins(() => [
    tanstackRouter({ target: "react", autoCodeSplitting: true }),
    react(),
  ]),
  resolve: {
    tsconfigPaths: true,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    // Starts the real API, its PostGIS database, and the provider server before the tests.
    globalSetup: ["./src/test/globalSetup.ts"],
    // Every test file shares that one API and database, so the files run one at a time.
    fileParallelism: false,
    // Tests wait on real loads and on the page asking for load status every 3 seconds, and
    // each test first waits for the loads of the one before it to end.
    testTimeout: 30_000,
    hookTimeout: 30_000,
    // Every test runs in Eastern time, so "Local" times are the same on every machine.
    env: { TZ: "America/New_York" },
  },
  server: {
    proxy: {
      "/api": "http://localhost:8000",
    },
  },
});
