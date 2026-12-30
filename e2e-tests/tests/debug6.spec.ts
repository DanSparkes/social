import { test } from '@playwright/test';
import { VIEWER_USERNAME, loginAsViewer } from './helpers';
test('debug', async ({ page }) => {
  await loginAsViewer(page);
  await page.goto(`/u/${VIEWER_USERNAME}/`);
  const body = await page.content();
  const idx = body.indexOf('id="thread-feed"');
  console.log(body.slice(Math.max(0, idx-50), idx+400));
});
