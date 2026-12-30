import { test } from '@playwright/test';
import { VIEWER_USERNAME, loginAsViewer } from './helpers';
test('debug', async ({ page }) => {
  await loginAsViewer(page);
  await page.goto(`/u/${VIEWER_USERNAME}/`);
  console.log(await page.locator('a.mention').count());
  console.log(await page.locator('a.mention').allTextContents());
  console.log(await page.locator('[data-thread-id]').count());
  const html = await page.content();
  console.log(html.includes('class="mention"'));
  console.log(html.includes('@e2e_author'));
});
