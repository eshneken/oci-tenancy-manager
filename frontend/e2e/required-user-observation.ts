import { expect, type Locator, type Page } from "@playwright/test";
import type { RequiredUsersDirectory } from "../src/contracts";

// Keep the live browser assertion and classify failures using only fixed, public-safe markers.
export async function expectRequiredUsersPresent(page: Page, users: Locator, operationId: string) {
  const tenancyPath = new URL(page.url()).pathname;
  try {
    await expect(users.getByText("Present", { exact: true })).toHaveCount(2, { timeout: 20_000 });
  } catch (error) {
    const diagnostic = await classifyPresenceFailure(page, tenancyPath, operationId);
    throw new Error(diagnostic, { cause: error });
  }
}

// Read the stored projection once after failure. Never log a request URL, payload or identity.
async function classifyPresenceFailure(page: Page, tenancyPath: string, operationId: string) {
  try {
    const response = await page.request.get(`/api${tenancyPath}/required-users`, { timeout: 2_000 });
    if (!response.ok()) return "E2E_REQUIRED_USERS_PROJECTION_UNAVAILABLE";
    const directory: RequiredUsersDirectory = await response.json();
    if (directory.pending_operation_id === operationId) return "E2E_REQUIRED_USERS_CHECK_PENDING";
    if (directory.users.length !== 2 || directory.users.some(user => user.presence?.operation_id !== operationId)) {
      return "E2E_REQUIRED_USERS_RESULT_NOT_CURRENT";
    }
    if (directory.users.some(user => user.presence?.state !== "present" || user.presence.stale)) {
      return "E2E_REQUIRED_USERS_RESULT_NOT_PRESENT";
    }
    return "E2E_REQUIRED_USERS_PRESENT_AFTER_FAILURE";
  } catch {
    return "E2E_REQUIRED_USERS_PROJECTION_UNAVAILABLE";
  }
}


// Observe the exact scoped browser GET before asserting the pending projection and visible cards.
export async function expectPendingRequiredUsers(page: Page, setupUrl: string) {
  const operationId = new URL(setupUrl).pathname.split("/").pop()!;
  const setupResponse = await page.request.get(`/api/tenancy-onboarding/${operationId}`);
  expect(setupResponse.ok(), "E2E_PENDING_ONBOARDING_HTTP").toBe(true);
  const { tenancy_id: tenancyId } = await setupResponse.json();
  expect(typeof tenancyId, "E2E_PENDING_ONBOARDING_TENANCY").toBe("string");

  const path = `/tenancies/${tenancyId}`;
  const [response] = await Promise.all([
    page.waitForResponse(candidate =>
      candidate.request().method() === "GET" &&
      new URL(candidate.url()).pathname === `/api${path}/required-users`,
    ).catch(() => { throw new Error("E2E_PENDING_REQUIRED_USERS_REQUEST"); }),
    page.goto(path, { waitUntil: "domcontentloaded" }),
  ]);
  expect(response.ok(), "E2E_PENDING_REQUIRED_USERS_HTTP").toBe(true);
  const directory: RequiredUsersDirectory = await response.json();
  expect(directory.tenancy_status, "E2E_PENDING_REQUIRED_USERS_STATE").toBe("pending");
  expect(Array.isArray(directory.users), "E2E_PENDING_REQUIRED_USERS_RECORDS").toBe(true);
  expect(
    directory.users.map(user => [user.purpose, user.identity_state, user.identity != null]),
    "E2E_PENDING_REQUIRED_USERS_RECORDS",
  ).toEqual([["automation", "not_recorded", false], ["recovery", "not_recorded", false]]);

  const summary = page.getByRole("region", { name: "Required users", exact: true });
  const diagnostic = "E2E_PENDING_REQUIRED_USERS_RENDER";
  await expect(summary.getByText(/Setup is still in progress/), diagnostic).toBeVisible();
  for (const purpose of ["Automation user", "Recovery user"]) {
    const card = summary.locator(".required-user-card").filter({
      has: page.getByRole("heading", { name: purpose, exact: true }),
    });
    for (const label of ["Identity record", "Username"]) {
      const value = card.getByText(label, { exact: true }).locator("..").locator("dd");
      await expect(value, diagnostic).toHaveText("Not recorded");
    }
    await expect(card.locator("details.required-user-details"), diagnostic).toHaveCount(0);
  }
}
