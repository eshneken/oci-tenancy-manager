import { test as base, expect } from "@playwright/test";
import { preview } from "vite";

// Serve the built SPA on a worker-owned loopback port. Each spec supplies its own OCI API responses.
export const test = base.extend<{}, { fixtureOrigin: string }>({
  fixtureOrigin: [async ({}, use) => {
    const server = await preview({ preview: { host: "127.0.0.1", port: 0, open: false } });
    try {
      const address = server.httpServer.address();
      if (!address || typeof address === "string") throw new Error("FIXTURE_LISTENER_UNAVAILABLE");
      await use(`http://127.0.0.1:${address.port}`);
    } finally {
      await server.close();
    }
  }, { scope: "worker" }],
  baseURL: async ({ fixtureOrigin }, use) => { await use(fixtureOrigin); },
});

export { expect };
