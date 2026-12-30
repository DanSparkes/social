import { test } from '@playwright/test';
import { VIEWER_USERNAME, loginAsViewer } from './helpers';
test('debug', async ({ page }) => {
  await loginAsViewer(page);
  await page.goto(`/u/${VIEWER_USERNAME}/`);
  const body = await page.content();
  for (const needle of ['Pinned posts','Recent posts','pinned_threads','can_view_profile_posts','profile-thread-list','id="thread-feed"','E2E profile owner thread','No posts yet']) {
    console.log(needle + '=' + body.includes(needle));
  }
});
