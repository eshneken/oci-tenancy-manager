import type { Locator, Page } from "@playwright/test";

// Keep visual review captures local so CI spends the journey budget exercising assertions.
export async function captureLocalScreenshot(
  target: Page | Locator,
  options: { path: string; fullPage?: boolean },
) {
  if (!process.env.CI) await target.screenshot(options);
}
