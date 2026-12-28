import { expect, test } from '@playwright/test';

// Seeded by e2e-tests/seed_feed.py (run by the webServer in
// playwright.config.ts): e2e_viewer is subscribed to a forum with
// 25 threads, so the home feed's first page (20 items) shows a
// "Load more" button and the oldest five threads are on page 2.
const VIEWER_USERNAME = 'e2e_viewer';
const VIEWER_PASSWORD = 'e2e-password-123';

test('home feed: Load more appends the remaining threads via HTMX', async ({
  page,
}) => {
  // Log in through the UI (login is a plain form POST, not HTMX).
  await page.goto('/login/');
  await expect(
    page.getByRole('heading', { name: 'Welcome back' }),
  ).toBeVisible();
  await page.getByLabel('Username').fill(VIEWER_USERNAME);
  await page.getByLabel('Password').fill(VIEWER_PASSWORD);
  await page.getByRole('button', { name: 'Sign In' }).click();

  // First page: newest 20 threads, oldest five not yet rendered.
  await page.waitForURL('/');
  await expect(
    page.getByRole('heading', { name: 'Your Nexopia' }),
  ).toBeVisible();
  await expect(
    page.getByRole('link', { name: 'E2E thread 25', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('link', { name: 'E2E thread 01', exact: true }),
  ).toHaveCount(0);

  // HTMX swap: hx-get /feed/?cursor=... into #feed-items (beforeend).
  const loadMore = page.getByRole('button', { name: 'Load more' });
  await expect(loadMore).toBeVisible();
  await loadMore.click();

  // Assert on the post-swap DOM: re-query locators after the swap.
  // The OOB swap of #feed-load-more removes the button when no
  // next_cursor remains, so all 25 threads are now present.
  await expect(
    page.getByRole('link', { name: 'E2E thread 05', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('link', { name: 'E2E thread 01', exact: true }),
  ).toBeVisible();
  await expect(loadMore).toHaveCount(0);
  await expect(page).toHaveURL('/');
});
