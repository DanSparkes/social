import { expect, test } from '@playwright/test';
import { CATEGORY_SLUG, loginAsViewer } from './helpers';

// Thread pks are deterministic in the e2e database: seed_feed.py creates
// "E2E thread 01".."25" in order, so "E2E thread 25" is pk 25.
const THREAD_URL = `/forums/${CATEGORY_SLUG}/threads/25/`;

test('thread detail shows the thread and the reply form', async ({ page }) => {
  await loginAsViewer(page);
  await page.goto(THREAD_URL);
  await expect(
    page.getByRole('heading', { name: 'E2E thread 25' }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { name: 'Post a Reply' }),
  ).toBeVisible();
  await expect(
    page.getByRole('heading', { name: /^\d+ Repl(?:y|ies)$/ }),
  ).toBeVisible();
});

test('reply button inserts the mention once and puts the caret after it', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto(THREAD_URL);
  const reply = page.getByLabel('Your reply');
  const existing = 'Existing text for @e2e_author here';
  await reply.fill(existing);

  await page.locator('[data-reply-to="e2e_author"]').first().click();

  await expect(reply).toHaveValue(existing);
  const selection = await reply.evaluate((el: HTMLTextAreaElement) => ({
    start: el.selectionStart,
    end: el.selectionEnd,
  }));
  const mentionEnd = existing.indexOf('@e2e_author ') + '@e2e_author '.length;
  expect(selection).toEqual({ start: mentionEnd, end: mentionEnd });
});

test('posting a reply appends it via HTMX and bumps the reply count', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto(THREAD_URL);

  // Capture the reply count before posting. The seed DB is shared, so
  // earlier runs may have left replies behind; assert relative to the
  // starting state instead of assuming zero.
  const replyCountHeading = page.getByRole('heading', {
    name: /^\d+ Repl(?:y|ies)$/,
  });
  const beforeMatch = /(\d+)/.exec(await replyCountHeading.innerText());
  const before = Number(beforeMatch?.[1]);

  const replyText = `E2E reply from Playwright ${Date.now()}.`;
  await page.getByLabel('Your reply').fill(replyText);
  await page.getByRole('button', { name: 'Post Reply' }).click();

  // Post-swap state: the replies section is replaced wholesale, so
  // re-query locators after the swap settles.
  await expect(
    page.getByRole('heading', {
      name: `${before + 1} ${before + 1 === 1 ? 'Reply' : 'Replies'}`,
    }),
  ).toBeVisible();
  await expect(page.getByText(replyText, { exact: true })).toBeVisible();
  await expect(page).toHaveURL(THREAD_URL);
});

test('report panels stay closed after a reply swap and toggle independently', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto(THREAD_URL);

  const replies = page.locator('#replies-section');
  const panelSelector = '[id^="report-panel-"]';
  const panels = replies.locator(panelSelector);
  await expect(panels.first()).toBeAttached();

  const afterSettle = () =>
    page.evaluate(
      () =>
        new Promise<void>((resolve) => {
          document.body.addEventListener('htmx:afterSettle', () => resolve(), {
            once: true,
          });
        }),
    );

  const replyText = `E2E report-panel check ${Date.now()}.`;
  await page.getByLabel('Your reply').fill(replyText);
  const replySettled = afterSettle();
  await page.getByRole('button', { name: 'Post Reply' }).click();
  await replySettled;
  await expect(page.getByText(replyText, { exact: true })).toBeVisible();

  const afterReply = await panels.all();
  expect(afterReply.length).toBeGreaterThan(0);
  for (const panel of afterReply) {
    await expect(panel).toBeHidden();
  }

  const reportButton = replies.getByRole('button', { name: 'Report' }).first();
  await reportButton.click();
  await expect(panels.first()).toBeVisible();
  for (const panel of (await panels.all()).slice(1)) {
    await expect(panel).toBeHidden();
  }

  const sortSettled = afterSettle();
  await page.getByText('Newest', { exact: true }).click();
  await sortSettled;
  for (const panel of await panels.all()) {
    await expect(panel).toBeHidden();
  }
});
