import path from 'node:path';
import { defineConfig, devices } from '@playwright/test';

const e2eRoot = __dirname;
const repoRoot = path.resolve(e2eRoot, '..');
const python = process.env.PYTHON ?? path.join(repoRoot, '.venv', 'bin', 'python');
const seedScript = path.join(e2eRoot, 'seed_feed.py');
const run = (args: string[]) => `${JSON.stringify(python)} ${args.map((arg) => JSON.stringify(arg)).join(' ')}`;

export default defineConfig({
  testDir: './tests',
  // Serial: all specs share one seeded e2e database, and tests mutate
  // shared state (unsubscribing, posting replies) — parallel workers
  // race on the same rows.
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  reporter: 'html',
  use: {
    baseURL: 'http://127.0.0.1:8123',
    trace: 'on-first-retry',
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
  webServer: {
    // Isolated DB + test_settings (locmem cache, memory channel layer):
    // no Redis/broker needed. migrate -> idempotent seed -> runserver.
    command: [
      run(['manage.py', 'migrate', '--noinput']),
      run([seedScript]),
      // test_settings disables DEBUG; --insecure keeps runserver serving
      // staticfiles (output.css, quill-editor.js) during the E2E suite.
      run(['manage.py', 'runserver', '--noreload', '--insecure', '127.0.0.1:8123']),
    ].join(' && '),
    cwd: path.join(repoRoot, 'src'),
    url: 'http://127.0.0.1:8123',
    reuseExistingServer: !process.env.CI,
    timeout: 120000,
    env: {
      PYTHONDONTWRITEBYTECODE: '1',
      SECRET_KEY: process.env.SECRET_KEY ?? 'e2e-test',
      DATABASE_URL:
        process.env.DATABASE_URL ?? 'postgres://dbadmin@localhost:5432/nexopia_e2e',
      DJANGO_SETTINGS_MODULE: 'nexopia.test_settings',
    },
  },
});
