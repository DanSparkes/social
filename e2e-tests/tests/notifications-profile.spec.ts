import { expect, test } from '@playwright/test';
import { AUTHOR_USERNAME, loginAsViewer } from './helpers';

test('notifications page shows the empty state for a fresh viewer', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/notifications/');
  await expect(
    page.getByRole('heading', { name: 'Notifications' }),
  ).toBeVisible();
  await expect(
    page.getByText('No notifications yet.', { exact: true }),
  ).toBeVisible();
});

test('profile page shows the author with connection actions', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto(`/u/${AUTHOR_USERNAME}/`);
  await expect(
    page.getByRole('heading', { name: AUTHOR_USERNAME, exact: true }),
  ).toBeVisible();
  await expect(page.getByRole('button', { name: 'Connect' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Block' })).toBeVisible();
});
