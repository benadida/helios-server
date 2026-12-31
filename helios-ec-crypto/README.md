# helios-ec-crypto

Shared browser TypeScript library implementing elliptic-curve exponential ElGamal (`P-384` and `P-521`) for Helios Voting, per [`docs/ec-elgamal-spec.md`](../docs/ec-elgamal-spec.md).

## Rebuilding the Browser Bundles

The compiled classic-script IIFE bundle (`ec-crypto.js`) is committed directly to the three static paths served by Helios so production deployments (Fly.io, Heroku, plain Python) do not require Node.js:

- `helios/media/helios/ec-crypto.js` (trustee pages)
- `heliosbooth/js/ec-crypto.js` (voting booth, workers, single-ballot verifier)
- `heliosverifier/js/ec-crypto.js` (election verifier)

Whenever you edit files in `src/` (or update dependencies), rebuild and commit all three bundles:

```bash
cd helios-ec-crypto
npm ci            # Node 22+
npm run typecheck
npm run build     # runs build.mjs -> overwrites all 3 ec-crypto.js copies
npm test          # TS unit tests, Python<->TS vectors, load-order & worker tests
```

CI (`.github/workflows/ci.yml`) runs `npm run build` followed by `git diff --exit-code` on the three `ec-crypto.js` files and will fail if the committed bundles are out of date.
