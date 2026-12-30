import { test } from '@playwright/test';
import { VIEWER_USERNAME, loginAsViewer } from './helpers';
test('debug', async ({ page }) => {
  await loginAsViewer(page);
  await page.goto(`/u/${VIEWER_USERNAME}/`);
  console.log(await page.locator('a:has-text("E2E profile owner thread")').count());
  console.log(await page.locator('a:has-text("E2E profile xss thread")').count());
  const body = await page.content();
  const idx = body.indexOf('E2E profile xss thread');
  console.log('idx', idx);
});
