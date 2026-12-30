import { expect, test } from '@playwright/test';
import { AUTHOR_USERNAME, VIEWER_USERNAME, loginAsViewer } from './helpers';

test.describe('profile space interactions (ticket 011)', () => {
  test('profile shows pinned/recent sections and renders content safely', async ({
    page,
  }) => {
    await loginAsViewer(page);
    await page.goto(`/u/${VIEWER_USERNAME}/`);

    await expect(page.getByRole('heading', { name: VIEWER_USERNAME })).toBeVisible();
    await expect(page.getByText('Pinned Posts', { exact: true })).toBeVisible();
    await expect(page.getByText('Recent Posts', { exact: true })).toBeVisible();
    await expect(page.getByText(`@${AUTHOR_USERNAME}`, { exact: false }).first()).toBeVisible();

    const injected = await page.evaluate(() => (window as unknown as { __xss?: number }).__xss === 1);
    expect(injected).toBe(false);
    await expect(page.locator('script', { hasText: '__xss' })).toHaveCount(0);
  });

  test('owner can pin, lock, hide and unhide a profile thread', async ({
    page,
  }) => {
    await loginAsViewer(page);
    await page.goto(`/u/${VIEWER_USERNAME}/`);

    const threadCard = page.locator('[data-thread-id]', {
      has: page.getByText('E2E profile owner post body', { exact: true }),
    }).first();
    await expect(threadCard).toBeVisible();

    const pinResp = page.waitForResponse((r) => r.url().includes('/profile-threads/') && r.request().method() === 'POST');
    await threadCard.getByRole('button', { name: 'Pin', exact: true }).click();
    expect((await pinResp).status()).toBe(204);
    await page.goto(`/u/${VIEWER_USERNAME}/`);
    await expect(page.locator('[data-thread-id]', { has: page.getByText('E2E profile owner post body', { exact: true }) }).first().getByRole('button', { name: 'Unpin', exact: true })).toBeVisible();

    const lockResp = page.waitForResponse((r) => r.url().includes('/profile-threads/') && r.url().includes('/lock/') && r.request().method() === 'POST');
    await page.locator('[data-thread-id]', { has: page.getByText('E2E profile owner post body', { exact: true }) }).first().getByRole('button', { name: 'Lock', exact: true }).click();
    expect((await lockResp).status()).toBe(204);
    await page.goto(`/u/${VIEWER_USERNAME}/`);
    await expect(page.locator('[data-thread-id]', { has: page.getByText('E2E profile owner post body', { exact: true }) }).first().getByRole('button', { name: 'Unlock', exact: true })).toBeVisible();

    const hideResp = page.waitForResponse((r) => r.url().includes('/profile-threads/') && r.url().includes('/hide/') && r.request().method() === 'POST');
    await page.locator('[data-thread-id]', { has: page.getByText('E2E profile owner post body', { exact: true }) }).first().getByRole('button', { name: 'Hide', exact: true }).click();
    expect((await hideResp).status()).toBe(204);
    await page.goto(`/u/${VIEWER_USERNAME}/`);
    await expect(page.locator('[data-thread-id]', { has: page.getByText('E2E profile owner post body', { exact: true }) }).first().getByRole('button', { name: 'Unhide', exact: true })).toBeVisible();

    const unhideResp = page.waitForResponse((r) => r.url().includes('/profile-threads/') && r.url().includes('/unhide/') && r.request().method() === 'POST');
    await page.locator('[data-thread-id]', { has: page.getByText('E2E profile owner post body', { exact: true }) }).first().getByRole('button', { name: 'Unhide', exact: true }).click();
    expect((await unhideResp).status()).toBe(204);
    await page.goto(`/u/${VIEWER_USERNAME}/`);
    await expect(page.locator('[data-thread-id]', { has: page.getByText('E2E profile owner post body', { exact: true }) }).first().getByRole('button', { name: 'Hide', exact: true })).toBeVisible();
  });
});
