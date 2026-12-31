import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { expect, test, type Locator, type Page } from '@playwright/test';
import {
  AUTHOR_USERNAME,
  VIEWER_USERNAME,
  loginAsAuthor,
  loginAsViewer,
} from './helpers';

const OWNER_POST_MARKER = 'E2E profile owner post body';
const RICH_POST_MARKER = 'E2E profile rich post';
const XSS_POST_MARKER = 'E2E profile unsafe payload attempt';
const COMPOSER_PREFIX = 'E2E composer post';
const REPLY_PREFIX = 'E2E profile reply';
const PROFILE_URL = `/u/${VIEWER_USERNAME}/`;
const PROFILE_THREAD_PATH = new RegExp(`/u/${VIEWER_USERNAME}/threads/\\d+/$`);

const CLEANUP_SCRIPT = `
import os
import sys

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nexopia.test_settings")
django.setup()

from django.contrib.contenttypes.models import ContentType
from dashboard.models import Notification
from forum.models import Post, Thread

viewer_username, composer_prefix, reply_prefix = sys.argv[1:4]
seeded_titles = [
    "E2E profile owner thread",
    "E2E profile rich thread",
    "E2E profile xss thread",
]

composer_threads = Thread.objects.filter(
    author__username=viewer_username,
    forum_posts__content__contains=composer_prefix,
).distinct()
composer_post_ids = list(
    Post.objects.filter(thread__in=composer_threads).values_list("pk", flat=True)
)
reply_post_ids = list(
    Post.objects.filter(content__contains=reply_prefix).values_list("pk", flat=True)
)
post_ct = ContentType.objects.get_for_model(Post)
Notification.objects.filter(
    content_type=post_ct, object_id__in=composer_post_ids + reply_post_ids
).delete()
Post.objects.filter(pk__in=reply_post_ids).delete()
composer_threads.delete()
Thread.objects.filter(
    author__username=viewer_username, title__in=seeded_titles
).update(
    is_pinned=False,
    pinned_at=None,
    is_hidden=False,
    hidden_at=None,
    hidden_by=None,
    is_locked=False,
)
`;

function resetProfileState(): void {
  const repoRoot = path.resolve(__dirname, '..', '..');
  const python = process.env.PYTHON ?? path.join(repoRoot, '.venv', 'bin', 'python');
  execFileSync(
    python,
    ['-c', CLEANUP_SCRIPT, VIEWER_USERNAME, COMPOSER_PREFIX, REPLY_PREFIX],
    {
      cwd: path.join(repoRoot, 'src'),
      env: {
        ...process.env,
        PYTHONDONTWRITEBYTECODE: '1',
        SECRET_KEY: process.env.SECRET_KEY ?? 'e2e-test',
        DATABASE_URL:
          process.env.DATABASE_URL ?? 'postgres://dbadmin@localhost:5432/nexopia_e2e',
        DJANGO_SETTINGS_MODULE: 'nexopia.test_settings',
      },
      stdio: 'pipe',
    },
  );
}

type ProfileThreadAction =
  | 'pin'
  | 'unpin'
  | 'hide'
  | 'unhide'
  | 'lock'
  | 'unlock';

function profileThreadCard(page: Page, marker: string): Locator {
  return page.locator('#thread-feed [data-thread-id]').filter({ hasText: marker });
}

function pinnedThreadCard(page: Page, marker: string): Locator {
  return page.locator('#pinned-thread-list [data-thread-id]').filter({ hasText: marker });
}

function recentThreadCard(page: Page, marker: string): Locator {
  return page.locator('#thread-list [data-thread-id]').filter({ hasText: marker });
}

async function performThreadAction(
  page: Page,
  card: Locator,
  action: ProfileThreadAction,
): Promise<void> {
  const label = `${action[0].toUpperCase()}${action.slice(1)}`;
  await page.evaluate(() => {
    (window as unknown as { __profileActionMarker?: string }).__profileActionMarker =
      'same-document';
  });
  const responsePromise = page.waitForResponse((response) => {
    if (response.request().method() !== 'POST') return false;
    const pathname = new URL(response.url()).pathname;
    return pathname.startsWith('/profile-threads/') && pathname.endsWith(`/${action}/`);
  });
  // HX-Refresh triggers a full browser reload; catching the load event proves
  // the page updated itself instead of relying on page.goto/reload.
  const reloadPromise = page.waitForEvent('load');
  await card.getByRole('button', { name: label, exact: true }).click();
  const response = await responsePromise;
  expect(response.status()).toBe(204);
  expect(response.headers()['hx-refresh']).toBe('true');
  await reloadPromise;
  const marker = await page.evaluate(
    () =>
      (window as unknown as { __profileActionMarker?: string })
        .__profileActionMarker,
  );
  expect(marker).toBeUndefined();
}

async function normalizeOwnerThread(page: Page): Promise<void> {
  const pinned = pinnedThreadCard(page, OWNER_POST_MARKER);
  if ((await pinned.count()) > 0) {
    await performThreadAction(page, pinned.first(), 'unpin');
  }
  const recent = recentThreadCard(page, OWNER_POST_MARKER);
  await expect(recent).toBeVisible();
  if (
    (await recent.getByRole('button', { name: 'Unlock', exact: true }).count()) > 0
  ) {
    await performThreadAction(page, recent, 'unlock');
  }
  if (
    (await recent.getByRole('button', { name: 'Unhide', exact: true }).count()) > 0
  ) {
    await performThreadAction(page, recent, 'unhide');
  }
}

test.describe('profile space interactions (ticket 011)', () => {
  test.describe.configure({ mode: 'serial' });
  test.beforeAll(resetProfileState);
  test.afterAll(resetProfileState);

  test('profile shows pinned/recent sections, rich formatting, and sanitized content', async ({
    page,
  }) => {
    const dialogs: string[] = [];
    page.on('dialog', async (dialog) => {
      dialogs.push(dialog.message());
      await dialog.dismiss();
    });

    await loginAsViewer(page);
    await page.goto(PROFILE_URL);

    await expect(page.getByRole('heading', { name: VIEWER_USERNAME, exact: true })).toBeVisible();
    await expect(page.getByText('Pinned Posts', { exact: true })).toBeVisible();
    await expect(page.getByText('Recent Posts', { exact: true })).toBeVisible();

    const richCard = profileThreadCard(page, RICH_POST_MARKER).first();
    await expect(richCard).toBeVisible();
    await expect(
      richCard.locator('strong', { hasText: 'bold emphasis' }),
    ).toBeVisible();
    await expect(
      richCard.locator('em', { hasText: 'italic style' }),
    ).toBeVisible();
    await expect(richCard.getByRole('link', { name: 'A safe link' })).toHaveAttribute(
      'href',
      'https://example.com/safe',
    );
    await expect(
      richCard.getByRole('link', { name: `@${AUTHOR_USERNAME}` }),
    ).toHaveAttribute('href', `/u/${AUTHOR_USERNAME}/`);

    const xssCard = profileThreadCard(page, XSS_POST_MARKER).first();
    await expect(xssCard).toBeVisible();
    await expect(xssCard.locator('script')).toHaveCount(0);
    await expect(xssCard.locator('[onerror]')).toHaveCount(0);
    await expect(xssCard.locator('a[href^="javascript:"]')).toHaveCount(0);
    const cardHtml = await xssCard.innerHTML();
    expect(cardHtml).not.toContain('__xss');
    expect(cardHtml.toLowerCase()).not.toContain('onerror');
    expect(cardHtml.toLowerCase()).not.toContain('javascript:');
    const injected = await page.evaluate(
      () => (window as unknown as { __xss?: number }).__xss,
    );
    expect(injected).toBeUndefined();
    expect(dialogs).toEqual([]);
  });

  test('owner pins and unpins a profile thread via HX-Refresh without page.goto', async ({
    page,
  }) => {
    await loginAsViewer(page);
    await page.goto(PROFILE_URL);
    await normalizeOwnerThread(page);

    const recent = recentThreadCard(page, OWNER_POST_MARKER);
    await expect(recent).toBeVisible();
    await expect(
      recent.getByRole('button', { name: 'Pin', exact: true }),
    ).toBeVisible();
    await expect(pinnedThreadCard(page, OWNER_POST_MARKER)).toHaveCount(0);

    await performThreadAction(page, recent, 'pin');

    const pinned = pinnedThreadCard(page, OWNER_POST_MARKER);
    await expect(pinned).toBeVisible();
    await expect(
      pinned.getByRole('button', { name: 'Unpin', exact: true }),
    ).toBeVisible();
    await expect(
      pinned.getByRole('link', { name: 'View thread', exact: true }),
    ).toBeVisible();
    await expect(recent).toHaveCount(0);

    await page.reload();
    await expect(pinned).toBeVisible();
    await expect(recent).toHaveCount(0);

    await performThreadAction(page, pinned, 'unpin');
    await expect(recent).toBeVisible();
    await expect(
      recent.getByRole('button', { name: 'Pin', exact: true }),
    ).toBeVisible();
    await expect(pinned).toHaveCount(0);

    await page.reload();
    await expect(recent).toBeVisible();
    await expect(pinned).toHaveCount(0);
  });

  test('owner can lock, unlock, hide and unhide a profile thread', async ({
    page,
  }) => {
    await loginAsViewer(page);
    await page.goto(PROFILE_URL);
    await normalizeOwnerThread(page);

    const card = recentThreadCard(page, OWNER_POST_MARKER);
    await expect(card.getByRole('button', { name: 'Lock', exact: true })).toBeVisible();
    await expect(card.getByRole('button', { name: 'Hide', exact: true })).toBeVisible();

    await performThreadAction(page, card, 'lock');
    await expect(
      card.getByRole('button', { name: 'Unlock', exact: true }),
    ).toBeVisible();
    await performThreadAction(page, card, 'unlock');
    await expect(card.getByRole('button', { name: 'Lock', exact: true })).toBeVisible();

    await performThreadAction(page, card, 'hide');
    await expect(
      card.getByRole('button', { name: 'Unhide', exact: true }),
    ).toBeVisible();
    await performThreadAction(page, card, 'unhide');
    await expect(card.getByRole('button', { name: 'Hide', exact: true })).toBeVisible();
  });

  test('non-owner visitor cannot see owner management or composer controls', async ({
    page,
  }) => {
    await loginAsAuthor(page);
    await page.goto(PROFILE_URL);

    await expect(page.getByRole('heading', { name: VIEWER_USERNAME, exact: true })).toBeVisible();
    const card = profileThreadCard(page, OWNER_POST_MARKER).first();
    await expect(card).toBeVisible();
    await expect(
      card.getByRole('link', { name: 'View thread', exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole('button', { name: /^(Pin|Unpin|Hide|Unhide|Lock|Unlock)$/ }),
    ).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'New Post', exact: true })).toHaveCount(0);
    await expect(page.locator('#create-thread-form')).toHaveCount(0);
  });

  test('profile composer assets load, posting renders a mention link, and author is notified', async ({
    browser,
    page,
  }) => {
    const staticStatuses = new Map<string, number>();
    page.on('response', (response) => {
      const pathname = new URL(response.url()).pathname;
      if (
        pathname === '/static/css/output.css' ||
        pathname === '/static/js/quill-editor.js'
      ) {
        staticStatuses.set(pathname, response.status());
      }
    });

    await loginAsViewer(page);
    await page.goto(PROFILE_URL);

    await expect
      .poll(() =>
        page.evaluate(
          () => typeof (window as unknown as { quillEditor?: unknown }).quillEditor,
        ),
      )
      .toBe('function');
    expect(staticStatuses.get('/static/css/output.css')).toBe(200);
    expect(staticStatuses.get('/static/js/quill-editor.js')).toBe(200);

    await page.getByRole('button', { name: 'New Post', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'New post' });
    await expect(dialog).toBeVisible();
    const submit = dialog.getByRole('button', { name: 'Post', exact: true });
    await expect(submit).toBeVisible();
    await expect(
      dialog.getByRole('button', { name: 'Create Topic', exact: true }),
    ).toHaveCount(0);
    await expect(dialog.locator('#create-thread-form')).toBeVisible();

    const editor = dialog.locator('#editor .ql-editor');
    await expect(editor).toBeVisible({ timeout: 15000 });
    const uniqueText = `${COMPOSER_PREFIX} ${Date.now()}`;
    const postText = `${uniqueText} pinging @${AUTHOR_USERNAME}`;
    await editor.click();
    await editor.pressSequentially(postText);
    const hiddenContent = dialog.locator('#content');
    await expect(hiddenContent).toHaveValue(new RegExp(uniqueText));
    expect(await hiddenContent.inputValue()).toContain(`@${AUTHOR_USERNAME}`);

    const authorContext = await browser.newContext();
    try {
      const authorPage = await authorContext.newPage();
      await loginAsAuthor(authorPage);
      await authorPage.goto('/notifications/');
      const authorRows = authorPage.locator('#notification-list .notification-row');
      const mentionRows = authorRows.filter({
        hasText: `${VIEWER_USERNAME} mentioned you`,
      });
      const mentionCountBefore = await mentionRows.count();

      const [response] = await Promise.all([
        page.waitForResponse((candidate) => {
          if (candidate.request().method() !== 'POST') return false;
          return new URL(candidate.url()).pathname.endsWith('/threads/new/');
        }),
        submit.click(),
      ]);
      expect(response.status()).toBe(200);
      expect(response.headers()['hx-trigger'] ?? '').toContain('threadCreated');

      await expect(dialog).toBeHidden();
      const createdCard = page
        .locator('#thread-list .window-panel')
        .filter({ hasText: uniqueText })
        .first();
      await expect(createdCard).toBeVisible();
      await expect(
        createdCard.getByRole('link', { name: `@${AUTHOR_USERNAME}` }),
      ).toHaveAttribute('href', `/u/${AUTHOR_USERNAME}/`);

      await page.reload();
      const persistedCard = recentThreadCard(page, uniqueText).first();
      await expect(persistedCard).toBeVisible();
      await expect(
        persistedCard.getByRole('link', { name: `@${AUTHOR_USERNAME}` }),
      ).toHaveAttribute('href', `/u/${AUTHOR_USERNAME}/`);
      await expect(
        persistedCard.getByRole('link', { name: 'View thread', exact: true }),
      ).toBeVisible();

      await authorPage.reload();
      await expect(
        authorPage.locator('#notification-list .notification-row').first(),
      ).toContainText(`${VIEWER_USERNAME} mentioned you`);
      if (mentionCountBefore < 20) {
        await expect(mentionRows).toHaveCount(mentionCountBefore + 1);
      }
    } finally {
      await authorContext.close();
    }
  });

  test('profile thread detail links back to profile and accepts HTMX replies', async ({
    page,
  }) => {
    await loginAsViewer(page);
    await page.goto(PROFILE_URL);
    const card = profileThreadCard(page, OWNER_POST_MARKER).first();
    await expect(card).toBeVisible();
    await card.getByRole('link', { name: 'View thread', exact: true }).click();
    await expect(page).toHaveURL(PROFILE_THREAD_PATH);
    const threadPath = new URL(page.url()).pathname;

    await expect(
      page.getByRole('heading', { name: 'E2E profile owner thread', exact: true }),
    ).toBeVisible();
    await expect(page.getByText(OWNER_POST_MARKER, { exact: true })).toBeVisible();
    const breadcrumb = page.getByRole('navigation', { name: 'Breadcrumb' });
    await expect(
      breadcrumb.getByRole('link', { name: VIEWER_USERNAME, exact: true }),
    ).toHaveAttribute('href', PROFILE_URL);
    await expect(
      page.getByRole('link', { name: `${VIEWER_USERNAME}'s space`, exact: true }),
    ).toHaveAttribute('href', PROFILE_URL);

    const replyCountHeading = page.getByRole('heading', { name: /^\d+ Repl(?:y|ies)$/ });
    await expect(replyCountHeading).toBeVisible();
    const countMatch = /(\d+)/.exec(await replyCountHeading.innerText());
    const before = Number(countMatch?.[1] ?? 0);

    const replyText = `${REPLY_PREFIX} ${Date.now()}`;
    await page.evaluate(() => {
      (window as unknown as { __replyMarker?: string }).__replyMarker = 'same-document';
    });
    const responsePromise = page.waitForResponse((response) => {
      if (response.request().method() !== 'POST') return false;
      return new URL(response.url()).pathname === threadPath;
    });
    await page.getByLabel('Your reply').fill(replyText);
    await page.getByRole('button', { name: 'Post Reply' }).click();
    const response = await responsePromise;
    expect(response.status()).toBe(200);
    expect(response.headers()['hx-trigger'] ?? '').toContain('replyCreated');

    const replyLabel = before + 1 === 1 ? 'Reply' : 'Replies';
    await expect(
      page.getByRole('heading', { name: `${before + 1} ${replyLabel}` }),
    ).toBeVisible();
    await expect(page.getByText(replyText, { exact: true })).toBeVisible();
    await expect(page).toHaveURL(threadPath);
    const marker = await page.evaluate(
      () => (window as unknown as { __replyMarker?: string }).__replyMarker,
    );
    expect(marker).toBe('same-document');

    await page.reload();
    await expect(
      page.getByRole('heading', { name: 'E2E profile owner thread', exact: true }),
    ).toBeVisible();
    await expect(page.getByText(replyText, { exact: true })).toBeVisible();
    await expect(
      page.getByRole('heading', { name: `${before + 1} ${replyLabel}` }),
    ).toBeVisible();
    const afterReloadMarker = await page.evaluate(
      () => (window as unknown as { __replyMarker?: string }).__replyMarker,
    );
    expect(afterReloadMarker).toBeUndefined();
  });

  test('locked profile thread hides reply composer from a non-owner', async ({
    browser,
    page,
  }) => {
    await loginAsViewer(page);
    await page.goto(PROFILE_URL);
    await normalizeOwnerThread(page);
    const card = recentThreadCard(page, OWNER_POST_MARKER);
    await performThreadAction(page, card, 'lock');
    const threadHref = await card
      .getByRole('link', { name: 'View thread', exact: true })
      .getAttribute('href');
    expect(threadHref ?? '').toMatch(PROFILE_THREAD_PATH);

    const authorContext = await browser.newContext();
    try {
      const authorPage = await authorContext.newPage();
      await loginAsAuthor(authorPage);
      await authorPage.goto(threadHref ?? '');
      await expect(
        authorPage.getByRole('heading', {
          name: 'E2E profile owner thread',
          exact: true,
        }),
      ).toBeVisible();
      await expect(authorPage.getByText(OWNER_POST_MARKER, { exact: true })).toBeVisible();
      await expect(
        authorPage.getByRole('heading', { name: 'Post a Reply' }),
      ).toHaveCount(0);
      await expect(authorPage.getByLabel('Your reply')).toHaveCount(0);
      await expect(authorPage.locator('#reply-form')).toHaveCount(0);
    } finally {
      await authorContext.close();
    }

    await performThreadAction(page, recentThreadCard(page, OWNER_POST_MARKER), 'unlock');
  });
});
