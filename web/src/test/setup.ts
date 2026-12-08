import "@testing-library/jest-dom/vitest";

import { cleanup, configure } from "@testing-library/react";
import { afterEach, inject, vi } from "vite-plus/test";

import { sendLoadRequest } from "@/test/reference";

// The app calls the API at paths such as /api/v1/reference/states, which the web server
// forwards to the API (web/server.ts). The tests have no web server, so those requests go
// straight to the real API that the global setup started (src/test/globalSetup.ts). Load
// requests are kept until their loads end, so a test's loads never run into the next test.
const apiUrl = inject("apiUrl");
const browserFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
  if (typeof input !== "string" || !input.startsWith("/api/")) {
    return browserFetch(input, init);
  }
  const send = () => browserFetch(new URL(input, apiUrl), init);
  return input === "/api/v1/reference/loads" && init?.method === "POST"
    ? sendLoadRequest(init.body, send)
    : send();
};

// How long findBy and waitFor wait. The default, 1 second, is too short for the first
// test in a file on a slower machine, which also loads the page and its libraries.
configure({ asyncUtilTimeout: 5000 });

// jsdom lacks these browser APIs, and Mantine components call them.
// This follows Mantine's "Testing with Vitest" guide.
const getComputedStyle = window.getComputedStyle.bind(window); // the bind method differs from
// Mantine's guide but fixes an Oxlint warning
window.getComputedStyle = (element) => getComputedStyle(element);
window.HTMLElement.prototype.scrollIntoView = () => {};
// The router scrolls to the top on each page change; jsdom has no scrolling.
window.scrollTo = () => {};

Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })),
});

class ResizedObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

window.ResizeObserver = ResizedObserver;

afterEach(() => {
  cleanup();
  // Saved settings, such as the Dates menu's, must not carry over between tests.
  localStorage.clear();
});
