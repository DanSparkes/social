import { expect, test } from '@playwright/test';
import { VIEWER_PASSWORD, VIEWER_USERNAME, loginAsViewer } from './helpers';

test('wrong password shows an error and stays on /login/', async ({ page }) => {
  await page.goto('/login/');
  await page.getByLabel('Username').fill(VIEWER_USERNAME);
  await page.getByLabel('Password').fill('wrong-password');
  await page.getByRole('button', { name: 'Sign In' }).click();

  await expect(page).toHaveURL('/login/');
  await expect(
    page.getByText('Invalid username or password', { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { name: 'Welcome back' }),
  ).toBeVisible();
});

test('unauthenticated visitors are redirected to /login/ with next', async ({
  page,
}) => {
  await page.goto('/forums/');
  await expect(page).toHaveURL('/login/?next=/forums/');
  await expect(
    page.getByRole('heading', { name: 'Welcome back' }),
  ).toBeVisible();
});

test('signing out returns to /login/ and home requires auth again', async ({
  page,
}) => {
  await loginAsViewer(page);
  await expect(
    page.getByRole('heading', { name: 'Your Nexopia' }),
  ).toBeVisible();

  await page.getByRole('button', { name: 'Sign out' }).click();
  await expect(page).toHaveURL('/login/');

  await page.goto('/');
  await expect(page).toHaveURL('/login/?next=/');
});
