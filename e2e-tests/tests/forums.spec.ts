import { expect, test } from '@playwright/test';
import { CATEGORY_SLUG, loginAsViewer } from './helpers';

test('forums list shows the seeded forum and search filters via HTMX', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/forums/');
  await expect(
    page.getByRole('heading', { name: 'Forums', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('link', { name: /E2E Forum/ }),
  ).toBeVisible();

  // The seed creates exactly one category, so a non-matching query
  // must empty the list via hx-get /forums/search/?q=... on keyup.
  const search = page.getByPlaceholder('Search forums...');
  await search.click();
  await search.type('no-such-forum', { delay: 80 });
  await expect(
    page.getByRole('link', { name: /E2E Forum/ }),
  ).toHaveCount(0);

  // Clearing the query restores the seeded category.
  await search.fill('');
  await search.press('Backspace');
  await expect(
    page.getByRole('link', { name: /E2E Forum/ }),
  ).toBeVisible();
});

test('forum detail lists all seeded threads', async ({ page }) => {
  await loginAsViewer(page);
  await page.goto(`/forums/${CATEGORY_SLUG}/`);
  await expect(
    page.getByRole('heading', { name: 'E2E Forum' }),
  ).toBeVisible();
  await expect(
    page.getByRole('link', { name: /E2E thread 25/ }),
  ).toBeVisible();
  await expect(
    page.getByRole('link', { name: /E2E thread 01/ }),
  ).toBeVisible();
});

test('unsubscribing from a forum swaps the button to Subscribe', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto(`/forums/${CATEGORY_SLUG}/`);
  // Seeded: viewer is subscribed, so the toggle reads "Unsubscribe".
  const unsubscribe = page.getByRole('button', { name: 'Unsubscribe' });
  await expect(unsubscribe).toBeVisible();
  await unsubscribe.click();

  // HTMX outerHTML swap of the toggle button.
  await expect(
    page.getByRole('button', { name: 'Subscribe' }),
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Unsubscribe' }),
  ).toHaveCount(0);

  // Restore the seeded subscription so later specs see the same state.
  await page.getByRole('button', { name: 'Subscribe' }).click();
  await expect(
    page.getByRole('button', { name: 'Unsubscribe' }),
  ).toBeVisible();
});

test('subscription settings lists the seeded subscription', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/settings/subscriptions/');
  await expect(
    page.getByRole('heading', { name: 'Manage subscriptions' }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { name: 'Subscriptions', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('link', { name: 'E2E Forum', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Unsubscribe' }),
  ).toBeVisible();
});
