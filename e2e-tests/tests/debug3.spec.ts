import { test } from '@playwright/test';
import { VIEWER_USERNAME, loginAsViewer } from './helpers';
test('debug', async ({ page }) => {
  await loginAsViewer(page);
  await page.goto(`/u/${VIEWER_USERNAME}/`);
  const titles = await page.locator('.profile-thread a.font-bold').allTextContents();
  console.log('TITLES=' + JSON.stringify(titles.slice(0,10)));
  console.log('COUNT=' + titles.length);
});
