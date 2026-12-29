import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import {
  AUTHOR_USERNAME,
  CATEGORY_SLUG,
  MODERATOR_USERNAME,
  VIEWER_USERNAME,
  loginAsModerator,
  loginAsViewer,
} from './helpers';

const REPORTABLE_THREAD_TITLE = 'E2E thread 25';
const REPORTABLE_POST_CONTENT = 'E2E reportable post for moderation workflow';
const THREAD_URL = `/forums/${CATEGORY_SLUG}/threads/25/`;
const REPORT_DETAILS = 'E2E report details for moderation';
const HIDE_NOTE = 'E2E hide action note';
const DISMISS_NOTE = 'E2E dismiss action note';

const CLEANUP_SCRIPT = `
import os
import sys

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nexopia.test_settings")
django.setup()

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from dashboard.models import Notification
from forum.models import Post
from moderation.models import ModerationAction, Report

viewer_username, author_username, content, thread_title = sys.argv[1:5]
post = Post.objects.filter(
    content=content,
    author__username=author_username,
    thread__title=thread_title,
).first()
if post is None:
    raise RuntimeError("Seeded reportable post not found")
content_type = ContentType.objects.get_for_model(Post)
reports = Report.objects.filter(
    content_type=content_type,
    object_id=post.pk,
    reporter__username=viewer_username,
)
actions = ModerationAction.objects.filter(
    Q(report__in=reports) | Q(target_content_type=content_type, object_id=post.pk)
)
action_ids = list(actions.values_list("pk", flat=True))
report_ids = list(reports.values_list("pk", flat=True))
Notification.objects.filter(
    Q(data__action_id__in=action_ids) | Q(data__report_id__in=report_ids)
).delete()
actions.delete()
reports.delete()
Post.objects.filter(pk=post.pk).update(is_hidden=False, hidden_at=None, hidden_by=None)
`;

function resetModerationState(): void {
  const repoRoot = path.resolve(__dirname, '..', '..');
  const python = process.env.PYTHON ?? path.join(repoRoot, '.venv', 'bin', 'python');
  execFileSync(
    python,
    [
      '-c',
      CLEANUP_SCRIPT,
      VIEWER_USERNAME,
      AUTHOR_USERNAME,
      REPORTABLE_POST_CONTENT,
      REPORTABLE_THREAD_TITLE,
    ],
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

function reportCard(page: Page) {
  return page.locator('.window-panel').filter({ hasText: REPORTABLE_POST_CONTENT });
}

async function submitReport(page: Page, reason: string, details: string): Promise<void> {
  const card = reportCard(page);
  await card.getByRole('button', { name: 'Report' }).click();
  const form = card.getByRole('form', { name: 'Report content' });
  await form.getByLabel('Reason').selectOption(reason);
  await form.getByLabel('Additional details (optional)').fill(details);
  await form.getByRole('button', { name: 'Submit report' }).click();
}

async function applyAction(page: Page, action: string, notes: string): Promise<number> {
  const [response] = await Promise.all([
    page.waitForResponse(
      (res) => res.url().includes('/action/') && res.request().method() === 'POST',
    ),
    (async () => {
      await page.getByLabel('Action', { exact: true }).selectOption(action);
      await page.getByLabel('Reason note').fill(notes);
      await page.getByRole('button', { name: 'Apply action' }).click();
    })(),
  ]);
  return response.status();
}

function reportDetailsSection(page: Page) {
  return page.locator('section[aria-labelledby="report-summary-heading"]');
}

function contentContextSection(page: Page) {
  return page.locator('section[aria-labelledby="target-content-heading"]');
}

function priorActionsSection(page: Page) {
  return page.locator('section[aria-labelledby="prior-actions-heading"]');
}

test.describe('moderation workflow', () => {
  test.describe.configure({ mode: 'serial' });

  test.beforeAll(resetModerationState);
  test.afterAll(resetModerationState);

  let reportId: number;

  test('access control redirects anonymous users and returns 403 for non-staff', async ({
    page,
  }) => {
    await page.goto('/moderation/');
    await expect(page).toHaveURL(/\/login\//);
    await expect(page.getByRole('heading', { name: 'Welcome back' })).toBeVisible();
    await expect(
      page.getByRole('heading', { name: 'Moderation dashboard' }),
    ).toHaveCount(0);

    await loginAsViewer(page);
    for (const path of ['/moderation/', '/moderation/reports/']) {
      const response = await page.goto(path);
      expect(response?.status()).toBe(403);
      await expect(page.getByRole('heading', { name: '403 Forbidden' })).toBeVisible();
      await expect(page.getByText('Moderation dashboard')).toHaveCount(0);
      await expect(page.getByText('Matching reports')).toHaveCount(0);
    }
  });

  test('member report intake creates a report and deduplicates a repeat', async ({
    page,
  }) => {
    await loginAsViewer(page);
    await page.goto(THREAD_URL);
    await expect(reportCard(page)).toContainText(REPORTABLE_POST_CONTENT);

    await submitReport(page, 'spam', REPORT_DETAILS);
    const confirmation = reportCard(page).getByRole('status');
    await expect(confirmation).toHaveAttribute('data-report-outcome', 'created');
    await expect(confirmation).toContainText(
      'Thanks — your report has been submitted for review.',
    );

    await page.reload();
    await submitReport(page, 'spam', REPORT_DETAILS);
    await expect(reportCard(page).getByRole('status')).toHaveAttribute(
      'data-report-outcome',
      'duplicate',
    );
    await expect(reportCard(page).getByRole('status')).toContainText(
      'You already reported this content recently.',
    );
  });

  test('staff dashboard, queue filters, and report detail show the new report', async ({
    page,
  }) => {
    await loginAsModerator(page);
    await page.goto('/moderation/');
    await expect(
      page.getByRole('heading', { name: 'Moderation dashboard' }),
    ).toBeVisible();
    await expect(
      page.getByRole('heading', { name: 'Reports by status' }),
    ).toBeVisible();
    await expect(
      page.getByRole('heading', { name: 'Moderation actions by type' }),
    ).toBeVisible();
    const openQueueCard = page.getByText('Open queue', { exact: true }).locator('..');
    expect(Number((await openQueueCard.innerText()).match(/\d+/)?.[0])).toBeGreaterThanOrEqual(
      1,
    );

    await page.getByRole('link', { name: 'Report queue' }).click();
    await expect(page).toHaveURL(/\/moderation\/reports\/$/);
    await expect(page.getByRole('heading', { name: 'Report queue' })).toBeVisible();
    await expect(
      page.getByRole('heading', { name: /Matching reports \(\d+\)/ }),
    ).toBeVisible();

    const row = page.locator('tbody tr').filter({ hasText: REPORTABLE_POST_CONTENT });
    await expect(row).toHaveCount(1);
    await expect(row).toContainText('1 reporter');
    await expect(row).toContainText('1 report on target');
    await expect(row).not.toContainText(VIEWER_USERNAME);
    await expect(page.locator('main')).not.toContainText(VIEWER_USERNAME);
    const link = row.getByRole('link', { name: /#\d+/ });
    const match = /#(\d+)/.exec((await link.innerText()).trim());
    expect(match).not.toBeNull();
    reportId = Number(match?.[1]);

    const filterForm = page.getByRole('form', { name: 'Filter reports' });
    await filterForm.getByLabel('Status').selectOption('open');
    await filterForm.getByLabel('Reason').selectOption('spam');
    await filterForm.getByRole('button', { name: 'Apply filters' }).click();
    await expect(page).toHaveURL(/status=open/);
    await expect(page).toHaveURL(/reason=spam/);
    await expect(
      page.locator('tbody tr').filter({ hasText: REPORTABLE_POST_CONTENT }),
    ).toHaveCount(1);
    await filterForm.getByLabel('Status').selectOption('dismissed');
    await filterForm.getByRole('button', { name: 'Apply filters' }).click();
    await expect(
      page.locator('tbody tr').filter({ hasText: REPORTABLE_POST_CONTENT }),
    ).toHaveCount(0);

    await page.goto(`/moderation/reports/${reportId}/`);
    await expect(
      page.getByRole('heading', { name: `Report #${reportId}` }),
    ).toBeVisible();
    await expect(reportDetailsSection(page).getByText('Open', { exact: true })).toBeVisible();
    await expect(reportDetailsSection(page).getByText('Spam', { exact: true })).toBeVisible();
    await expect(
      reportDetailsSection(page).getByText(VIEWER_USERNAME, { exact: true }),
    ).toBeVisible();
    await expect(reportDetailsSection(page).getByText(REPORT_DETAILS)).toBeVisible();
    await expect(
      contentContextSection(page).getByText(REPORTABLE_THREAD_TITLE),
    ).toBeVisible();
    await expect(
      contentContextSection(page).getByText(REPORTABLE_POST_CONTENT),
    ).toBeVisible();
    await expect(
      contentContextSection(page).getByText('Visible', { exact: true }),
    ).toBeVisible();
    for (const heading of [
      'Safety assessments',
      'Prior reports on this target',
      'Prior reports on this author/user',
      'Prior moderation actions on this target/user',
      'Moderation action',
    ]) {
      await expect(
        page.getByRole('heading', { name: heading, exact: true }),
      ).toBeVisible();
    }
  });

  test('hide removes the post for members while staff keep access; unhide restores it', async ({
    browser,
    page,
  }) => {
    await loginAsModerator(page);
    await page.goto(`/moderation/reports/${reportId}/`);
    expect(await applyAction(page, 'hide', HIDE_NOTE)).toBe(302);
    await expect(page.getByRole('status')).toContainText(
      `Applied hide content to report #${reportId}.`,
    );
    await expect(
      reportDetailsSection(page).getByText('Actioned', { exact: true }),
    ).toBeVisible();
    await expect(
      contentContextSection(page).getByText('Hidden', { exact: true }),
    ).toBeVisible();
    await expect(
      contentContextSection(page).getByText(MODERATOR_USERNAME, { exact: true }),
    ).toBeVisible();
    await expect(priorActionsSection(page)).toContainText('Hide');
    await expect(priorActionsSection(page)).toContainText(HIDE_NOTE);

    const memberContext = await browser.newContext();
    try {
      const memberPage = await memberContext.newPage();
      await loginAsViewer(memberPage);
      await memberPage.goto(THREAD_URL);
      await expect(
        memberPage.getByRole('heading', { name: REPORTABLE_THREAD_TITLE }),
      ).toBeVisible();
      await expect(memberPage.getByText(REPORTABLE_POST_CONTENT)).toHaveCount(0);

      await page.goto(THREAD_URL);
      await expect(page.getByText(REPORTABLE_POST_CONTENT)).toBeVisible();

      await page.goto(`/moderation/reports/${reportId}/`);
      expect(await applyAction(page, 'unhide', 'E2E unhide restores content')).toBe(302);
      await expect(page.getByRole('status')).toContainText(
        `Applied unhide content to report #${reportId}.`,
      );
      await expect(
        contentContextSection(page).getByText('Visible', { exact: true }),
      ).toBeVisible();

      await memberPage.reload();
      await expect(memberPage.getByText(REPORTABLE_POST_CONTENT)).toBeVisible();
    } finally {
      await memberContext.close();
    }
  });

  test('dismiss_report closes another report and empty notes are rejected with 400', async ({
    browser,
    page,
  }) => {
    await loginAsModerator(page);
    const memberContext = await browser.newContext();
    try {
      const memberPage = await memberContext.newPage();
      await loginAsViewer(memberPage);
      await memberPage.goto(THREAD_URL);
      await submitReport(memberPage, 'other', DISMISS_NOTE);
      await expect(reportCard(memberPage).getByRole('status')).toHaveAttribute(
        'data-report-outcome',
        'created',
      );

      await page.goto('/moderation/reports/');
      const filterForm = page.getByRole('form', { name: 'Filter reports' });
      await filterForm.getByLabel('Status').selectOption('open');
      await filterForm.getByLabel('Reason').selectOption('other');
      await filterForm.getByRole('button', { name: 'Apply filters' }).click();
      const row = page.locator('tbody tr').filter({ hasText: REPORTABLE_POST_CONTENT });
      await expect(row).toHaveCount(1);
      const link = row.getByRole('link', { name: /#\d+/ });
      const match = /#(\d+)/.exec((await link.innerText()).trim());
      expect(match).not.toBeNull();
      const secondReportId = Number(match?.[1]);
      await link.click();
      await expect(
        page.getByRole('heading', { name: `Report #${secondReportId}` }),
      ).toBeVisible();
      await expect(reportDetailsSection(page).getByText(DISMISS_NOTE)).toBeVisible();

      expect(await applyAction(page, 'dismiss', DISMISS_NOTE)).toBe(302);
      await expect(page.getByRole('status')).toContainText(
        `Applied dismiss report to report #${secondReportId}.`,
      );
      await expect(
        reportDetailsSection(page).getByText('Dismissed', { exact: true }),
      ).toBeVisible();
      await expect(
        contentContextSection(page).getByText('Visible', { exact: true }),
      ).toBeVisible();
      await memberPage.reload();
      await expect(memberPage.getByText(REPORTABLE_POST_CONTENT)).toBeVisible();

      expect(await applyAction(page, 'hide', '')).toBe(400);
      await expect(page.getByRole('alert')).toContainText(
        'A note is required for destructive moderation actions.',
      );
      await expect(
        reportDetailsSection(page).getByText('Dismissed', { exact: true }),
      ).toBeVisible();
      await expect(
        contentContextSection(page).getByText('Visible', { exact: true }),
      ).toBeVisible();
    } finally {
      await memberContext.close();
    }
  });
});
