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
