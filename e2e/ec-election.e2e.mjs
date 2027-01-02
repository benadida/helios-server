import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..');

function findChromiumExecutable() {
  if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH) {
    return process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
  }
  const cacheDir = path.join(os.homedir(), '.cache', 'ms-playwright');
  if (fs.existsSync(cacheDir)) {
    const entries = fs.readdirSync(cacheDir).filter((d) => d.startsWith('chromium-')).sort().reverse();
    for (const dir of entries) {
      const candidates = [
        path.join(cacheDir, dir, 'chrome-linux64', 'chrome'),
        path.join(cacheDir, dir, 'chrome-linux', 'chrome'),
      ];
      for (const c of candidates) {
        if (fs.existsSync(c)) return c;
      }
    }
  }
  return undefined;
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      srv.close(() => resolve(addr.port));
    });
  });
}

async function waitForServer(url, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const resp = await fetch(url);
      if (resp.status < 500) return;
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error(`Django server did not become ready at ${url} within ${timeoutMs}ms`);
}

function runManage(args, env) {
  return execFileSync('uv', ['run', 'python', 'manage.py', ...args], {
    cwd: repoRoot,
    env,
    encoding: 'utf8',
    maxBuffer: 20 * 1024 * 1024,
  });
}

async function stopServer(proc, graceMs = 5000) {
  if (!proc?.pid || proc.exitCode !== null || proc.signalCode !== null) return;
  const exited = once(proc, 'exit');
  const signalGroup = (sig) => {
    try {
      process.kill(-proc.pid, sig);
    } catch (err) {
      if (err.code !== 'ESRCH') throw err;
    }
  };
  signalGroup('SIGTERM');
  const timer = setTimeout(() => signalGroup('SIGKILL'), graceMs);
  try {
    await exited;
  } finally {
    clearTimeout(timer);
  }
}

async function withLiveServer(datatype, fn) {
  const dbName = `helios_e2e_${process.pid}_${Date.now()}`;
  const port = await getFreePort();
  const baseUrl = `http://127.0.0.1:${port}`;

  execFileSync('createdb', [dbName], { stdio: 'pipe' });

  const env = {
    ...process.env,
    DEBUG: '1',
    ALLOWED_HOSTS: '127.0.0.1,localhost',
    URL_HOST: baseUrl,
    SECURE_URL_HOST: baseUrl,
    DATABASE_URL: `postgres:///${dbName}`,
    DATABASE_SSL_REQUIRE: '0',
    HELIOS_DEFAULT_ELECTION_DATATYPE: datatype,
    EMAIL_USE_CONSOLE: '1',
  };

  let serverProc = null;
  let serverLogs = '';
  try {
    runManage(['migrate', '--noinput'], env);

    serverProc = spawn(
      'uv',
      ['run', 'python', 'manage.py', 'runserver', `127.0.0.1:${port}`, '--noreload'],
      { cwd: repoRoot, env, stdio: ['ignore', 'pipe', 'pipe'], detached: true }
    );
    serverProc.stdout.on('data', (d) => { serverLogs += d.toString(); });
    serverProc.stderr.on('data', (d) => { serverLogs += d.toString(); });

    await waitForServer(`${baseUrl}/`);

    const runWorker = () => runManage(['db_worker', '--batch'], env);
    const getTrusteeLoginPath = (electionUuid, email) => {
      const py = [
        'from helios.models import Trustee',
        `t = Trustee.objects.get(election__uuid=${JSON.stringify(electionUuid)}, email=${JSON.stringify(email)})`,
        'print(f"/helios/t/{t.election.short_name}/{t.email}/{t.secret}")',
      ].join('; ');
      return runManage(['shell', '-c', py], env).trim().split('\n').pop();
    };

    return await fn({ baseUrl, runWorker, getTrusteeLoginPath });
  } catch (err) {
    console.error('--- Django server logs ---\n' + serverLogs.slice(-4000));
    throw err;
  } finally {
    await stopServer(serverProc);
    try {
      execFileSync('dropdb', ['--if-exists', '--force', dbName], { stdio: 'pipe' });
    } catch {
      // ignore cleanup error
    }
  }
}

async function devLogin(page, baseUrl) {
  await page.goto(`${baseUrl}/auth/start/devlogin?return_url=/`);
  await page.getByRole('button', { name: 'Log in' }).click();
  await page.waitForURL(`${baseUrl}/`);
  await page.waitForSelector('text=Development User');
}

const ALL_SCENARIOS = [
  { curve: 'P-384', datatype: '2026/p384/Election' },
  { curve: 'P-521', datatype: '2026/p521/Election' },
];

const requestedCurves = process.env.E2E_CURVES
  ? new Set(process.env.E2E_CURVES.split(',').map((s) => s.trim()))
  : null;
const scenarios = requestedCurves
  ? ALL_SCENARIOS.filter((s) => requestedCurves.has(s.curve))
  : ALL_SCENARIOS;

const executablePath = findChromiumExecutable();
const headless = process.env.HEADLESS !== '0';
const recordVideo = process.env.RECORD_VIDEO === '1';
const slowMo = process.env.SLOW_MO ? Number(process.env.SLOW_MO) : (recordVideo ? 250 : 0);
const videoDir = process.env.VIDEO_DIR || path.join(__dirname, 'videos');

for (const { curve, datatype } of scenarios) {
  test(`Browser E2E with Dev Login: full ${curve} election lifecycle (create, browser trustee, audit, verify, vote, tally, decrypt, verify.html)`, async () => {
    await withLiveServer(datatype, async ({ baseUrl, runWorker, getTrusteeLoginPath }) => {
      if (recordVideo) {
        fs.mkdirSync(videoDir, { recursive: true });
      }
      const contextOpts = recordVideo
        ? { viewport: { width: 1280, height: 800 }, recordVideo: { dir: videoDir, size: { width: 1280, height: 800 } } }
        : { viewport: { width: 1280, height: 800 } };
      const browser = await chromium.launch({ headless, executablePath, slowMo });
      const pageErrors = [];
      const attachErrorTracking = (page) => {
        page.on('pageerror', (err) => pageErrors.push(`pageerror: ${err.message}`));
        page.on('dialog', (dialog) => dialog.accept());
      };

      try {
        // Admin/voter browser context
        const adminCtx = await browser.newContext(contextOpts);
        const page = await adminCtx.newPage();
        attachErrorTracking(page);

        // 1. Log in using Dev Login
        await devLogin(page, baseUrl);

        // 2. Create a new election via the web form
        const shortName = `e2e-${curve.toLowerCase()}-${Date.now()}`;
        await page.goto(`${baseUrl}/helios/elections/new`);
        await page.fill('input[name="short_name"]', shortName);
        await page.fill('input[name="name"]', `E2E ${curve} Election`);
        await page.fill('textarea[name="description"]', `Browser E2E test for ${curve}`);
        await page.click('#next_button');
        await page.waitForURL(/\/helios\/elections\/[^/]+\/view$/);

        const uuidMatch = page.url().match(/\/helios\/elections\/([^/]+)\/view$/);
        assert.ok(uuidMatch, `Expected election view URL, got ${page.url()}`);
        const electionUuid = uuidMatch[1];

        // Verify election JSON advertises the expected curve before freeze
        const unfrozenResp = await fetch(`${baseUrl}/helios/elections/${electionUuid}`);
        assert.equal(unfrozenResp.status, 200);
        const unfrozenJson = await unfrozenResp.json();
        assert.equal(unfrozenJson.curve, curve);
        assert.equal(unfrozenJson.public_key, null);

        // 3. Add two questions via the Questions UI (bounded 0..1 and approval 0..∞)
        await page.goto(`${baseUrl}/helios/elections/${electionUuid}/questions`);
        await page.waitForSelector('#question_form');

        // Question 1: President (0..1, Alice / Bob / Carol)
        await page.fill('#question_form input[name="question"]', 'Who should be president?');
        await page.selectOption('#question_form select[name="min"]', '0');
        await page.selectOption('#question_form select[name="max"]', '1');
        await page.fill('#question_form input[name="answer_1"]', 'Alice');
        await page.fill('#question_form input[name="answer_2"]', 'Bob');
        await page.fill('#question_form input[name="answer_3"]', 'Carol');
        await page.click('#question_form button[type="submit"]');
        await page.waitForSelector('#q_view_0');

        // Question 2: Approval measure (0..∞, Yes / No)
        await page.fill('#question_form input[name="question"]', 'Approve measure?');
        await page.selectOption('#question_form select[name="min"]', '0');
        await page.selectOption('#question_form select[name="max"]', '');
        await page.fill('#question_form input[name="answer_1"]', 'Yes');
        await page.fill('#question_form input[name="answer_2"]', 'No');
        await page.click('#question_form button[type="submit"]');
        await page.waitForSelector('#q_view_1');

        // 4. Add an external browser trustee, generate EC keypair in browser, upload PK, check SK
        await page.goto(`${baseUrl}/helios/elections/${electionUuid}/trustees/new`);
        const trusteeEmail = `trustee-${curve.toLowerCase()}@example.com`;
        await page.fill('input[name="name"]', 'Browser Trustee');
        await page.fill('input[name="email"]', trusteeEmail);
        await page.click('input[type="submit"]');
        await page.waitForURL(/\/trustees\/view$/);

        const trusteeCtx = await browser.newContext(contextOpts);
        const trusteePage = await trusteeCtx.newPage();
        attachErrorTracking(trusteePage);

        const trusteeLoginPath = getTrusteeLoginPath(electionUuid, trusteeEmail);
        await trusteePage.goto(`${baseUrl}${trusteeLoginPath}`);
        await trusteePage.click('a:has-text("setup your key")');
        await trusteePage.waitForSelector('#generate_button', { state: 'visible' });
        await trusteePage.click('#generate_button');
        await trusteePage.click('button:has-text("Show my secret key")');
        await trusteePage.waitForSelector('#sk_content', { state: 'visible' });

        const trusteeSecretKeyJson = (await trusteePage.locator('#sk_content').inputValue()).trim();
        const parsedSk = JSON.parse(trusteeSecretKeyJson);
        assert.equal(parsedSk.public_key.curve, curve);

        await trusteePage.click('a:has-text("I\'ve saved the key")');
        await trusteePage.waitForSelector('#pk_form', { state: 'visible' });
        await trusteePage.click('#pk_form input[type="submit"]');
        await trusteePage.waitForSelector('text=You have successfully uploaded your public key.');

        // Verify Check Secret Key page accepts the EC secret key
        await trusteePage.click('a:has-text("verify that you have the right secret key")');
        await trusteePage.waitForSelector('textarea[name="secret_key"]', { state: 'visible' });
        await trusteePage.fill('textarea[name="secret_key"]', trusteeSecretKeyJson);
        await trusteePage.click('input[value="check"]');
        await trusteePage.waitForSelector('text=your secret key matches!');

        // 5. Open registration, preview booth before freeze, then freeze election
        await page.goto(`${baseUrl}/helios/elections/${electionUuid}/voters/list`);
        await page.check('input[name="eligibility"][value="openreg"]');
        await page.click('input[value="update"]');
        await page.waitForSelector('text=Anyone can vote.');

        // Quick pre-freeze booth preview check
        await page.goto(`${baseUrl}/booth/vote.html?election_url=/helios/elections/${electionUuid}`);
        await page.waitForSelector('button:has-text("Start")');

        // Freeze the election
        await page.goto(`${baseUrl}/helios/elections/${electionUuid}/freeze`);
        await page.click('input[value="Freeze the ballot"]');
        await page.waitForURL(/\/helios\/elections\/[^/]+\/view$/);

        const frozenResp = await fetch(`${baseUrl}/helios/elections/${electionUuid}`);
        const frozenJson = await frozenResp.json();
        assert.equal(frozenJson.curve, curve);
        assert.equal(frozenJson.public_key.curve, curve);

        // 6. Vote in the real voting booth: encrypt in worker, audit, verify audited ballot, re-encrypt, cast!
        await page.click('a:has-text("Vote in this election")');
        await page.waitForURL(/\/booth\/vote\.html/);
        await page.waitForSelector('button:has-text("Start")');
        await page.click('button:has-text("Start")');

        // Q0: select Bob (index 1)
        await page.waitForSelector('#answer_0_1');
        await page.click('#answer_0_1');
        await page.click('button:has-text("Next")');

        // Q1: select Yes (index 0)
        await page.waitForSelector('#answer_1_0');
        await page.click('#answer_1_0');
        await page.click('button:has-text("Proceed")');

        // Wait for Web Worker EC encryption to finish and reach Review screen
        await page.waitForSelector('#proceed_button', { state: 'visible', timeout: 30000 });

        // Audit the ballot, post it to tracking center, and verify in single-ballot-verify.html
        await page.click('a:has-text("Spoil & Audit")');
        await page.waitForSelector('button:has-text("Spoil & Audit")', { state: 'visible' });
        await page.click('button:has-text("Spoil & Audit")');
        await page.waitForSelector('#audit_trail', { state: 'visible' });

        const auditTrail = (await page.locator('#audit_trail').inputValue()).trim();
        await page.click('#post_audited_ballot_button');
        await page.waitForTimeout(300);

        // Verify the audited ballot in the real single-ballot verifier (with verifierworker.js)
        const sbvPage = await adminCtx.newPage();
        attachErrorTracking(sbvPage);
        await sbvPage.goto(
          `${baseUrl}/booth/single-ballot-verify.html?election_url=/helios/elections/${electionUuid}`
        );
        await sbvPage.waitForSelector('textarea[name="audit_trail"]', { state: 'visible' });
        await sbvPage.fill('textarea[name="audit_trail"]', auditTrail);
        await sbvPage.click('input[value="Verify"]');
        await sbvPage.waitForSelector('#results:has-text("SUCCESSFUL VERIFICATION, DONE!")', { timeout: 30000 });
        const sbvText = await sbvPage.locator('#results').innerText();
        assert.match(sbvText, /Question #1.*Bob/);
        assert.match(sbvText, /Question #2.*Yes/);
        const sbvVideoPath = recordVideo ? await sbvPage.video()?.path() : null;
        await sbvPage.close();

        // Confirm audited ballot tracker posted on server matches the single-ballot verifier's tracker
        const trackerMatch = sbvText.match(/ballot tracker is (\S+)/);
        assert.ok(trackerMatch, 'Expected ballot tracker in single-ballot verifier output');
        const auditedListResp = await fetch(
          `${baseUrl}/helios/elections/${electionUuid}/audited-ballots/?vote_hash=${encodeURIComponent(trackerMatch[1])}`
        );
        assert.equal(auditedListResp.status, 200);

        // Return to voting, re-encrypt, and cast the ballot
        await page.click('button:has-text("back to voting")');
        await page.waitForSelector('#proceed_button', { state: 'visible', timeout: 30000 });
        await page.click('#proceed_button');

        // Confirm and cast on cast_confirm (already logged in via Dev Login!)
        await page.waitForURL(/\/cast_confirm$/);
        await page.click('button:has-text("CAST this ballot")');
        await page.waitForURL(/\/cast_done$/);
        await page.waitForSelector('text=Vote Successfully Cast!');

        // 7. Run background worker to verify and store the cast vote
        runWorker();

        // LOGOUT_ON_CONFIRMATION logs the voter out via an iframe on cast_done; log back in as admin via Dev Login
        await devLogin(page, baseUrl);

        // 8. Compute encrypted tally via UI + run background worker (computes tally + Helios trustee decrypts)
        await page.goto(`${baseUrl}/helios/elections/${electionUuid}/compute_tally`);
        await page.click('input[value="compute encrypted tally!"]');
        await page.waitForURL(/\/helios\/elections\/[^/]+\/view$/);
        runWorker();

        // 9. External trustee decrypts & proves in the browser and uploads
        await trusteePage.goto(`${baseUrl}${trusteeLoginPath}`);
        await trusteePage.click('a:has-text("decrypt with your key")');
        await trusteePage.waitForSelector('#sk_textarea', { state: 'visible' });
        await trusteePage.fill('#sk_textarea', trusteeSecretKeyJson);
        await trusteePage.click('button:has-text("Generate partial decryption")');
        await trusteePage.waitForSelector('button:has-text("Upload decryption factors to server")', {
          state: 'visible',
          timeout: 30000,
        });
        await trusteePage.click('button:has-text("Upload decryption factors to server")');
        await trusteePage.waitForSelector('#done_div', { state: 'visible', timeout: 30000 });
        const trusteeVideoPath = recordVideo ? await trusteePage.video()?.path() : null;
        await trusteeCtx.close();

        // 10. Combine decryptions & release result
        await page.goto(`${baseUrl}/helios/elections/${electionUuid}/combine_decryptions`);
        await page.click('input[value="compute the tally!"]');
        await page.waitForURL(/\/helios\/elections\/[^/]+\/view$/);

        await page.goto(`${baseUrl}/helios/elections/${electionUuid}/release_result`);
        await page.uncheck('input[name="send_email"]');
        await page.click('input[value="release result!"]');
        await page.waitForURL(/\/helios\/elections\/[^/]+\/view$/);

        const resultResp = await fetch(`${baseUrl}/helios/elections/${electionUuid}/result`);
        assert.deepEqual(await resultResp.json(), [[0, 1, 0], [1, 0]]);

        // 11. Independently verify the entire election in heliosverifier/verify.html
        // Run on the main page so a single continuous video captures the full end-to-end flow.
        await page.goto(
          `${baseUrl}/verifier/verify.html?election_url=/helios/elections/${electionUuid}`
        );
        await page.waitForSelector('input[value="start verification"]', { state: 'visible' });
        await page.click('input[value="start verification"]');
        await page.waitForSelector('#results:has-text("ELECTION FULLY VERIFIED -- SUCCESS!")', {
          timeout: 30000,
        });
        const verifyText = await page.locator('#results').innerText();
        assert.match(verifyText, /election public key CORRECTLY FORMED/);
        assert.match(verifyText, /Answer #2: Bob - COUNT = 1/);
        assert.match(verifyText, /Answer #1: Yes - COUNT = 1/);
        assert.doesNotMatch(verifyText, /VERIFICATION FAILED/);
        assert.doesNotMatch(verifyText, /==== ERROR/);

        if (recordVideo) {
          // Pause briefly on the final verified screen so it's readable in the recording
          await page.waitForTimeout(1500);
        }

        assert.deepEqual(pageErrors, [], `Unexpected browser errors: ${pageErrors.join('\n')}`);
        const mainVideoPath = recordVideo ? await page.video()?.path() : null;
        await adminCtx.close();

        if (recordVideo && mainVideoPath && fs.existsSync(mainVideoPath)) {
          const namedMain = path.join(videoDir, `e2e-${curve.toLowerCase()}-main.webm`);
          fs.renameSync(mainVideoPath, namedMain);
          console.log(`Saved E2E video: ${namedMain}`);
        }
        if (recordVideo && trusteeVideoPath && fs.existsSync(trusteeVideoPath)) {
          const namedTrustee = path.join(videoDir, `e2e-${curve.toLowerCase()}-trustee.webm`);
          fs.renameSync(trusteeVideoPath, namedTrustee);
          console.log(`Saved trustee E2E video: ${namedTrustee}`);
        }
        if (recordVideo && sbvVideoPath && fs.existsSync(sbvVideoPath)) {
          const namedSbv = path.join(videoDir, `e2e-${curve.toLowerCase()}-single-ballot-verify.webm`);
          fs.renameSync(sbvVideoPath, namedSbv);
          console.log(`Saved single-ballot verifier E2E video: ${namedSbv}`);
        }
      } finally {
        await browser.close();
      }
    });
  });
}
