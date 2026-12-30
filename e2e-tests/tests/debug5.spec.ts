import { test } from '@playwright/test';
import { VIEWER_USERNAME, loginAsViewer } from './helpers';
test('debug', async ({ page }) => {
  await loginAsViewer(page);
  await page.goto(`/u/${VIEWER_USERNAME}/`);
  const body = await page.content();
  for (const needle of ['can_view_profile_posts','profile-section-posts','Pinned Posts','Recent posts','No posts yet','Active Forums']) {
    console.log(needle + '=' + body.includes(needle));
  }
});
