# Helios Browser End-to-End Tests (`devlogin` + EC ElGamal)

Repeatable headless Chromium end-to-end tests that exercise the full Helios voting lifecycle using **Dev Login** and the new elliptic-curve cryptography (**P-384** and **P-521**):

1. Log in through Dev Login (`/auth/start/devlogin`).
2. Create an election via the web form and verify its `curve` field in the election JSON.
3. Add bounded (`0..1`) and approval (`0..∞`) questions through the Questions UI.
4. Add an external trustee, generate an EC keypair in the browser (`election_keygenerator.html`), upload the public key and Schnorr PoK, and verify the secret key (`trustee_check_sk.html`).
5. Enable open registration, preview the pre-freeze booth, and freeze the election.
6. Vote in the real voting booth (`vote.html` + `boothworker-single.js`), spoil & audit a ballot, post it to the tracking center, verify it in the single-ballot verifier (`single-ballot-verify.html` + `verifierworker.js`), then re-encrypt and cast a ballot.
7. Run the real Django background worker (`manage.py db_worker --batch`), compute the encrypted tally, decrypt with both the server-held Helios trustee and the browser-held external trustee (`trustee_decrypt_and_prove.html`), combine decryptions, and release results.
8. Independently verify the completed election in `heliosverifier/verify.html` and assert `ELECTION FULLY VERIFIED -- SUCCESS!` with zero browser errors.

## Prerequisites

- Local PostgreSQL with `createdb` / `dropdb` permissions (creates and drops an isolated temporary database per test run).
- `uv` with the repo Python environment synced (`uv sync`).
- Chromium installed (automatically finds cached Playwright Chromium under `~/.cache/ms-playwright/` or system Chrome/Chromium, or set `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH`). If no browser is installed yet, run `npx playwright-core install chromium`.

## Running

```bash
cd e2e
npm install
npm test
```

To watch the browser interactively:

```bash
HEADLESS=0 npm test
```

To test a specific curve only:

```bash
E2E_CURVES=P-384 npm test
```

To record videos of the test run into `e2e/videos/` (with 250 ms slow-mo by default):

```bash
RECORD_VIDEO=1 E2E_CURVES=P-384 npm test
```
