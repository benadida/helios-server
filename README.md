# Helios Election System

Helios is an end-to-end verifiable voting system.

## Documentation

- [User Manual](docs/user-manual.md): running an election step by step, and a guide for voters.
- [How Helios Works](docs/how-helios-works.md): elections, voting, privacy and verification, explained for administrators, voters and trustees.
- [Architecture](docs/architecture.md): how the server is built, for developers.
- [Elliptic-Curve ElGamal Spec](docs/ec-elgamal-spec.md): wire format, encodings, and proof transcripts for P-384 and P-521 elections.
- [Installation](INSTALL.md): setting up a Helios server.

## Rebuilding the Browser Crypto Bundle

The browser elliptic-curve crypto library lives in [`helios-ec-crypto/`](helios-ec-crypto/README.md). Its compiled bundle (`ec-crypto.js`) is committed directly into the static directories (`helios/media/helios/`, `heliosbooth/js/`, `heliosverifier/js/`) so production deployments do not need Node.js. After editing TypeScript under `helios-ec-crypto/src/`, rebuild and test before committing (CI fails if the bundles drift from source):

```bash
cd helios-ec-crypto && npm ci && npm run typecheck && npm run build && npm test
```
