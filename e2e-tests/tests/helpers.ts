import { expect, type Page } from '@playwright/test';

// Seeded by e2e-tests/seed_feed.py (run by the webServer in
// playwright.config.ts): e2e_viewer is subscribed to the E2E Forum
// category (e2e-forum) with 25 threads.
export const VIEWER_USERNAME = 'e2e_viewer';
export const VIEWER_PASSWORD = 'e2e-password-123';
export const AUTHOR_USERNAME = 'e2e_author';
export const MODERATOR_USERNAME = 'e2e_moderator';
export const CATEGORY_SLUG = 'e2e-forum';

async function loginAs(page: Page, username: string): Promise<void> {
  await page.goto('/login/');
  await expect(
    page.getByRole('heading', { name: 'Welcome back' }),
  ).toBeVisible();
  await page.getByLabel('Username').fill(username);
  await page.getByLabel('Password').fill(VIEWER_PASSWORD);
  await page.getByRole('button', { name: 'Sign In' }).click();
  await page.waitForURL('/');
}

/** Log in through the UI (login is a plain form POST, not HTMX). */
export async function loginAsViewer(page: Page): Promise<void> {
  await loginAs(page, VIEWER_USERNAME);
}

export async function loginAsModerator(page: Page): Promise<void> {
  await loginAs(page, MODERATOR_USERNAME);
}

export async function loginAsAuthor(page: Page): Promise<void> {
  await loginAs(page, AUTHOR_USERNAME);
}
