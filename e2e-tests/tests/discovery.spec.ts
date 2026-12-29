import { expect, test } from '@playwright/test';
import { AUTHOR_USERNAME, CATEGORY_SLUG, loginAsViewer } from './helpers';

// Thread pks are deterministic in the e2e database: seed_feed.py creates
// "E2E thread 01".."25" in order, so "E2E thread 25" is pk 25.
const THREAD_URL = `/forums/${CATEGORY_SLUG}/threads/25/`;
const THREADS_TAB = 'Threads';

test('discovery pages redirect anonymous visitors to /login/ with next', async ({
  page,
}) => {
  for (const path of ['/search/', '/people/', '/explore/']) {
    await page.goto(path);
    await expect(page).toHaveURL(`/login/?next=${path}`);
    await expect(
      page.getByRole('heading', { name: 'Welcome back' }),
    ).toBeVisible();
  }
});

test('navbar and home Discover panel link to the new discovery pages', async ({
  page,
}) => {
  await loginAsViewer(page);
  await expect(
    page.getByRole('heading', { name: 'Your Nexopia' }),
  ).toBeVisible();

  const nav = page.locator('nav.retro-nav');
  await expect(nav.getByRole('link', { name: 'Search', exact: true })).toHaveAttribute(
    'href',
    '/search/',
  );
  await expect(nav.getByRole('link', { name: 'Explore', exact: true })).toHaveAttribute(
    'href',
    '/explore/',
  );
  await expect(nav.getByRole('link', { name: 'People', exact: true })).toHaveAttribute(
    'href',
    '/people/',
  );

  const discover = page.locator('#discover-panel');
  await expect(
    discover.getByRole('heading', { name: 'Discover', exact: true }),
  ).toBeVisible();
  await expect(discover.getByRole('link', { name: 'Search', exact: true })).toHaveAttribute(
    'href',
    '/search/',
  );
  await expect(discover.getByRole('link', { name: 'Explore', exact: true })).toHaveAttribute(
    'href',
    '/explore/',
  );
  await expect(discover.getByRole('link', { name: 'People', exact: true })).toHaveAttribute(
    'href',
    '/people/',
  );
  await expect(
    discover.getByRole('link', { name: 'Browse forums', exact: true }),
  ).toHaveAttribute('href', '/forums/');

  await nav.getByRole('link', { name: 'Search', exact: true }).click();
  await expect(page).toHaveURL('/search/');
  await expect(page.getByRole('heading', { name: 'Search', exact: true })).toBeVisible();

  await nav.getByRole('link', { name: 'Explore', exact: true }).click();
  await expect(page).toHaveURL('/explore/');
  await expect(page.getByRole('heading', { name: 'Explore', exact: true })).toBeVisible();

  await nav.getByRole('link', { name: 'People', exact: true }).click();
  await expect(page).toHaveURL('/people/');
  await expect(page.getByRole('heading', { name: 'People', exact: true })).toBeVisible();

  await page.goto('/forums/');
  await expect(
    page.getByRole('link', { name: 'Search all of Nexopia', exact: true }),
  ).toHaveAttribute('href', '/search/');
  await expect(
    page.getByRole('link', { name: 'explore active conversations', exact: true }),
  ).toHaveAttribute('href', '/explore/');
});

test('searching from /search/ swaps results across forums, threads, and people', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/search/');
  await expect(page.getByRole('heading', { name: 'Search', exact: true })).toBeVisible();
  await expect(
    page.getByRole('heading', {
      name: 'Search forums, threads, posts, and people',
    }),
  ).toBeVisible();

  await page.locator('#search-input').fill('e2e');

  const results = page.locator('#search-results');
  await expect(results.getByRole('heading', { name: 'Forums', exact: true })).toBeVisible();
  await expect(
    results.getByRole('link', { name: 'E2E Forum', exact: true }),
  ).toHaveAttribute('href', `/forums/${CATEGORY_SLUG}/`);
  await expect(results.getByRole('heading', { name: 'Threads', exact: true })).toBeVisible();
  // Scope to the Threads group: in the shared e2e database, persisted replies
  // containing "e2e" also produce Posts group cards whose title is the thread title.
  const threadsGroup = results.locator(
    'section[aria-labelledby="search-group-threads"]',
  );
  await expect(
    threadsGroup.getByRole('heading', { name: 'Threads', exact: true }),
  ).toBeVisible();
  await expect(
    threadsGroup.getByRole('link', { name: 'E2E thread 25', exact: true }),
  ).toBeVisible();
  await expect(
    threadsGroup.getByRole('link', { name: 'E2E thread 01', exact: true }),
  ).toHaveCount(0);
  await expect(
    threadsGroup.getByRole('link', { name: 'View all Threads', exact: true }),
  ).toBeVisible();
  await expect(results.getByRole('heading', { name: 'People', exact: true })).toBeVisible();
  await expect(
    results.getByRole('link', { name: 'e2e_author', exact: true }),
  ).toHaveAttribute('href', `/u/${AUTHOR_USERNAME}/`);
  await expect(
    results.getByRole('link', { name: 'e2e_viewer', exact: true }),
  ).toHaveAttribute('href', '/u/e2e_viewer/');

  // hx-push-url keeps the URL in sync without a page reload.
  await expect(page).toHaveURL(/\/search\/\?.*q=e2e/);
  // HTMX partial swapped the results container and the OOB hidden input in
  // place, without duplicating the #search-type-input id.
  await expect(page.locator('#search-type-input')).toHaveCount(1);
  await expect(page.locator('#search-type-input')).toHaveValue('all');
});

test('search tabs filter via HTMX and keep the hidden type input in sync', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/search/');
  await page.locator('#search-input').fill('e2e');

  const results = page.locator('#search-results');
  await expect(results.getByRole('link', { name: 'E2E Forum', exact: true })).toBeVisible();

  const tabs = page.getByRole('navigation', { name: 'Search filters' });
  await tabs.getByRole('link', { name: THREADS_TAB, exact: true }).click();

  await expect(page).toHaveURL(/\/search\/\?.*type=threads/);
  await expect(
    tabs.getByRole('link', { name: THREADS_TAB, exact: true }),
  ).toHaveAttribute('aria-current', 'page');
  await expect(page.locator('#search-type-input')).toHaveValue('threads');
  await expect(results.getByRole('heading', { name: 'Forums', exact: true })).toHaveCount(0);
  await expect(results.getByRole('heading', { name: 'People', exact: true })).toHaveCount(0);
  await expect(results.getByRole('heading', { name: THREADS_TAB, exact: true })).toBeVisible();
  await expect(results.getByText('Page 1 of 2', { exact: true })).toBeVisible();
  await expect(results.getByRole('link', { name: 'E2E thread 25', exact: true })).toBeVisible();

  // Typing while the Threads tab is active must keep the type filter: the
  // form include reads the OOB-swapped hidden input.
  await page.locator('#search-input').fill('E2E thread 01');
  await expect(results.getByRole('link', { name: 'E2E thread 01', exact: true })).toBeVisible();
  await expect(results.getByRole('link', { name: 'E2E thread 25', exact: true })).toHaveCount(0);
  await expect(
    tabs.getByRole('link', { name: THREADS_TAB, exact: true }),
  ).toHaveAttribute('aria-current', 'page');
  await expect(page.locator('#search-type-input')).toHaveValue('threads');
  await expect(page.locator('#search-type-input')).toHaveCount(1);
});

test('threads search paginates with Next and Previous via HTMX', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/search/?q=E2E%20thread&type=threads');

  const results = page.locator('#search-results');
  await expect(results.getByText('Page 1 of 2', { exact: true })).toBeVisible();
  await expect(results.getByRole('link', { name: 'E2E thread 25', exact: true })).toBeVisible();
  await expect(results.getByRole('link', { name: 'E2E thread 01', exact: true })).toHaveCount(0);

  await results.getByRole('link', { name: /Next/ }).click();
  await expect(results.getByText('Page 2 of 2', { exact: true })).toBeVisible();
  await expect(results.getByRole('link', { name: 'E2E thread 01', exact: true })).toBeVisible();
  await expect(results.getByRole('link', { name: 'E2E thread 25', exact: true })).toHaveCount(0);
  await expect(page).toHaveURL(/page=2/);

  await results.getByRole('link', { name: /Previous/ }).click();
  await expect(results.getByText('Page 1 of 2', { exact: true })).toBeVisible();
  await expect(results.getByRole('link', { name: 'E2E thread 25', exact: true })).toBeVisible();
});

test('empty search, no-results state, and Clear filters dropping the type filter', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/search/');
  await expect(
    page.getByRole('heading', {
      name: 'Search forums, threads, posts, and people',
    }),
  ).toBeVisible();

  await page.goto('/search/?q=E2E%20thread%2001&type=forums');
  const results = page.locator('#search-results');
  await expect(results.getByRole('heading', { name: 'No results', exact: true })).toBeVisible();
  await expect(results.getByRole('link', { name: 'Clear filters', exact: true })).toBeVisible();

  await results.getByRole('link', { name: 'Clear filters', exact: true }).click();
  await expect(page).toHaveURL(/\/search\/\?q=E2E(%20|\+)thread(%20|\+)01$/);
  await expect(
    page.getByRole('heading', { name: 'Threads', exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole('link', { name: 'E2E thread 01', exact: true }),
  ).toBeVisible();
});

test('a new reply is findable in the Posts tab with its snippet and no subscribe button', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto(THREAD_URL);
  const replyText = `E2E searchable reply ${Date.now()}`;
  await page.getByLabel('Your reply').fill(replyText);
  await page.getByRole('button', { name: 'Post Reply' }).click();
  await expect(page.getByText(replyText, { exact: true })).toBeVisible();

  await page.goto(
    `/search/?q=${encodeURIComponent(replyText)}&type=posts`,
  );
  const results = page.locator('#search-results');
  await expect(results.getByRole('heading', { name: 'Posts', exact: true })).toBeVisible();

  const card = results.locator('article').filter({
    has: page.getByRole('link', { name: 'E2E thread 25', exact: true }),
  });
  await expect(card).toHaveCount(1);
  await expect(card.getByRole('link', { name: 'E2E thread 25', exact: true })).toHaveAttribute(
    'href',
    THREAD_URL,
  );
  await expect(card.locator('mark')).toBeVisible();
  await expect(card.getByRole('button', { name: /Subscribe/ })).toHaveCount(0);
});

test('search result cards toggle subscriptions via HTMX and restore state', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/search/?q=E2E%20thread%2025&type=threads');

  const results = page.locator('#search-results');
  const card = results.locator('article').filter({
    has: page.getByRole('link', { name: 'E2E thread 25', exact: true }),
  });
  await expect(card).toHaveCount(1);

  const subscribe = card.getByRole('button', { name: 'Subscribe', exact: true });
  await expect(subscribe).toBeVisible();
  await expect(subscribe).toHaveAttribute('aria-pressed', 'false');
  await subscribe.click();

  const unsubscribe = card.getByRole('button', { name: 'Unsubscribe', exact: true });
  await expect(unsubscribe).toBeVisible();
  await expect(unsubscribe).toHaveAttribute('aria-pressed', 'true');

  // Restore the seeded state (thread not subscribed).
  await unsubscribe.click();
  await expect(
    card.getByRole('button', { name: 'Subscribe', exact: true }),
  ).toBeVisible();

  // The seeded forum subscription renders as Unsubscribe on the forum card.
  await page.goto('/search/?q=E2E%20Forum&type=forums');
  const forumCard = page.locator('#search-results article').filter({
    has: page.getByRole('link', { name: 'E2E Forum', exact: true }),
  });
  await expect(
    forumCard.getByRole('button', { name: 'Unsubscribe', exact: true }),
  ).toHaveAttribute('aria-pressed', 'true');
});

test('people directory lists seeded members and filters via HTMX', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/people/');
  await expect(page.getByRole('heading', { name: 'People', exact: true })).toBeVisible();

  const results = page.locator('#people-results');
  await expect(
    results.getByRole('link', { name: 'e2e_author', exact: true }),
  ).toHaveAttribute('href', `/u/${AUTHOR_USERNAME}/`);
  await expect(
    results.getByRole('link', { name: 'e2e_viewer', exact: true }),
  ).toHaveAttribute('href', '/u/e2e_viewer/');

  await page.locator('#people-search').fill('e2e_author');
  await expect(
    results.getByRole('link', { name: 'e2e_author', exact: true }),
  ).toBeVisible();
  await expect(
    results.getByRole('link', { name: 'e2e_viewer', exact: true }),
  ).toHaveCount(0);
  await expect(page).toHaveURL(/\/people\/\?.*q=e2e_author/);

  await page.locator('#people-search').fill('zzz-no-such-person');
  await expect(results.getByRole('heading', { name: 'No results', exact: true })).toBeVisible();
  await results.getByRole('link', { name: 'Clear filters', exact: true }).click();

  await expect(page).toHaveURL('/people/');
  await expect(
    page
      .locator('#people-results')
      .getByRole('link', { name: 'e2e_viewer', exact: true }),
  ).toBeVisible();
});

test('explore page renders seeded sections and links into thread detail', async ({
  page,
}) => {
  await loginAsViewer(page);
  await page.goto('/explore/');
  await expect(page.getByRole('heading', { name: 'Explore', exact: true })).toBeVisible();

  for (const name of ['Active forums', 'Recent threads', 'New members']) {
    await expect(
      page.getByRole('heading', { name, exact: true }),
    ).toBeVisible();
  }

  await expect(
    page.getByRole('link', { name: 'E2E Forum', exact: true }),
  ).toHaveAttribute('href', `/forums/${CATEGORY_SLUG}/`);
  await expect(
    page.getByRole('link', { name: 'Browse all forums', exact: true }),
  ).toHaveAttribute('href', '/forums/');
  await expect(
    page.getByRole('link', { name: 'E2E thread 25', exact: true }),
  ).toHaveAttribute('href', THREAD_URL);
  await expect(
    page.getByRole('link', { name: 'e2e_author', exact: true }),
  ).toHaveAttribute('href', `/u/${AUTHOR_USERNAME}/`);
  await expect(
    page.getByRole('link', { name: 'Meet more people', exact: true }),
  ).toHaveAttribute('href', '/people/');

  await page.getByRole('link', { name: 'E2E thread 25', exact: true }).click();
  await expect(page).toHaveURL(THREAD_URL);
  await expect(
    page.getByRole('heading', { name: 'E2E thread 25', exact: true }),
  ).toBeVisible();
});
