// Machine smoke only. Never records BFS/FUE persona execution or PASS.
import { chromium } from 'playwright';
import assert from 'node:assert/strict';
import { readFile, writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import path from 'node:path';

const root = process.argv[2];
const sha = process.env.GITHUB_SHA;
const runId = process.env.GITHUB_RUN_ID;
const attempt = process.env.GITHUB_RUN_ATTEMPT;
assert.equal(process.env.RUNNER_ENVIRONMENT, 'github-hosted');
assert.equal(process.env.GITHUB_REPOSITORY, 'datarelay-labs/datarelay-control');
assert.match(sha, /^[0-9a-f]{40}$/);
assert.match(runId, /^[0-9]+$/);
assert.match(attempt, /^[0-9]+$/);
const admitted = JSON.parse(await readFile(path.join(root, 'result.json'), 'utf8'));
assert.equal(admitted.commit, sha);
assert.equal(admitted.run_id, runId);
assert.equal(admitted.attempt, attempt);
assert.equal(admitted.scope, 'browser-preflight');
const proof = admitted.steps['browser-host-admission'];
assert.equal(proof.status, 'PASS');
assert.equal(proof.user_acceptance_qualified, false);
const cert = await readFile(path.join(root, 'browser-public-ca.crt'));
assert.equal(createHash('sha256').update(cert).digest('hex'), proof.public_ca_sha256);
const origin = 'https://localhost:18443';
const browser = await chromium.launch({headless: true});
try {
  const context = await browser.newContext({ignoreHTTPSErrors: false});
  // The test is loopback-only; remote resources are not required to render
  // the installed login form. Record any request outside the tested origin.
  const foreign = [];
  await context.route('**/*', async route => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    foreign.push(new URL(route.request().url()).origin);
    return route.abort();
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', err => errors.push(err.name));
  const response = await page.goto(origin + '/', {waitUntil: 'domcontentloaded'});
  assert.equal(response.status(), 200);
  assert.equal(new URL(page.url()).origin, origin);
  await page.getByLabel('Username', {exact: true}).waitFor({state: 'visible'});
  await page.getByLabel('Password', {exact: true}).waitFor({state: 'visible'});
  assert.equal(await page.getByRole('button', {name: /sign in/i}).count(), 1);
  const body = await page.evaluate(async () => {
    const health = await fetch('/health/ready', {redirect: 'error', cache: 'no-store'});
    if (health.status !== 200) throw new Error('readiness failed');
    return health.json();
  });
  assert.equal(body.status, 'ok');
  assert.equal(body.build_identity.git_sha, sha);
  assert.equal(body.build_identity.git_dirty, false);
  assert.equal(body.route_processing_enabled, true);
  assert.deepEqual(errors, []);
  // No sign-in, product mutation, network settings change, or persona action.
  const result = {commit: sha, run_id: runId, attempt,
    scope: 'installed-browser-machine-preflight', login_form_rendered: true,
    tls_verified: true, ready_exact_head: true, foreign_requests: foreign.length,
    browser_version: browser.version(), user_acceptance_qualified: false,
    surface_reconciliation: 'NOT_RUN', full_user_e2e: 'NOT_RUN'};
  await writeFile(path.join(process.env.RUNNER_TEMP, 'native-browser-preflight.json'),
    JSON.stringify(result) + '\n', {flag: 'wx', mode: 0o600});
  await context.close();
} finally {
  await browser.close();
}
