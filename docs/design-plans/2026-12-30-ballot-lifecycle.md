# Legacy Ballot Lifecycle Protection

## Summary

Moving new elections to elliptic-curve ElGamal does nothing for ballots already cast under the legacy 2048-bit integer-group scheme (`legacy/Election` and `2011/01/Election`). This design protects those voters in two stages, with **no SQL schema migrations**:

1. **Shipped here — automatic request-time gates:** once a frozen legacy election has been closed for more than 5 days, Helios stops serving both individual ballot ciphertexts and voter identities to **all users (including election administrators)**.
2. **Next — database hygiene (follow-up):** destroy server-held Helios trustee secret keys on completed elections, clear `CastVote.cast_ip`, and audit `Election.private_key`.

## Threat Model

1. **Public harvesting:** anyone scraping old elections gets both named voter lists and 2048-bit ciphertexts ("harvest now, decrypt later"). Closing both surfaces stops future harvesting on every past legacy election immediately on deploy.
2. **Database or backup leaks:** `Election.generate_trustee` stores the Helios trustee's secret key in the database and never clears it. Where Helios is the sole trustee, a DB leak decrypts ballots with no cryptanalysis. That is addressed by the key-destruction follow-up.
3. **Limits:** request-time gates cannot undo copies scraped before deployment and do not hide a vote in a tiny election where the tally itself reveals everyone's choice.

## Request-Time Gates (Implemented)

### Trigger & Configuration

Two settings in `settings.py` control the post-closure grace window (both default to `5` days; set to `-1` or empty to disable):

- `HELIOS_LEGACY_BALLOT_CIPHERTEXT_CUTOFF_DAYS`
- `HELIOS_LEGACY_VOTER_IDENTITY_CUTOFF_DAYS`

Both gates apply **only** when:
- The election uses a legacy integer-group datatype (`legacy/Election` or `2011/01/Election`; `2026/*` EC elections are unaffected).
- The election is frozen (`frozen_at` is set) and closed for at least the configured number of days.

Closure timestamp (`Election._legacy_closed_at`) is strictly monotonic:
- Takes the earliest closure evidence among `tallying_started_at`, `voting_ended_at`, `tallies_combined_at`, `tallying_finished_at`, `result_released_at`, passed `voting_extended_until` / `voting_ends_at`, or `created_at` (if `encrypted_tally` exists without timestamps).
- Honours `result_released_at` only if results were released before the cutoff window elapsed from that earliest closure timestamp, so an expired gate can never be reopened by a late release.
- Ignores `archived_at` (a reversible admin toggle that does not close voting).

### What Is Withheld (All Users, Including Admins)

- **Individual ballot ciphertexts:**
  - `/ballots/<voter_uuid>/last` and `/ballots/<voter_uuid>/all` return `403`.
  - `/v/<vote_tinyhash>` and `/vh/<vote_hash>` keep the ballot tracker visible but omit the ciphertext.
  - `election_view.html` replaces the verifier link with a notice; `heliosverifier/verify.html` reports the `403` cleanly instead of hanging.
  - `/ballots/` (trackers only, no ciphertexts) and `/audited-ballots/` (spoiled ballots, not cast votes) stay available.
- **Voter identities:**
  - `/voters/` and `/voters/<voter_uuid>` (for both `legacy/Voter` and `2011/01/Voter`) emit only `election_uuid`, `uuid`, and `alias` (if present), dropping `name`, `voter_id_hash`, and `voter_type`.
  - `/voters/list` and `/voters/download-csv` omit `Actions`, `Login`, `Email Address`, `Name`, login icons, and `Vote Cast At` (CSV); sort by `alias` or `uuid` (never login ID); and restrict `?q=` search to `alias` and `vote_hash`.
  - `/v/<vote_tinyhash>` and `/vh/<vote_hash>` show `alias` or `voter.uuid` instead of `voter.name`.
  - `/log/download-csv` redacts `Voter <type>/<id>` entries; `/helios/stats/user-search` omits closed legacy elections from `elections_as_voter`; bulk `/voters/email` omits the sample voter's `voter_type`.
- **Admin bypasses closed:**
  - Re-POSTing `/release_result` returns `403` once `result_released_at` is set, and a late first release on an already-expired election does not reopen the gates.
  - `/compute_tally` returns `403` once results are released or either cutoff has passed, and preserves an existing `tallying_started_at` instead of resetting it.
  - `/extend` returns `403` once a frozen legacy election has stopped voting (preventing clock resets inside or past the grace window).
  - `/voters/email?voter_id=...`, `/voters/upload`, and `/voters/<uuid>/delete` return `403` once closed past cutoff.

### Effect on Hashes & Verification

- **Unchanged:** `election_hash`, `vote_hash` (Smart Ballot Tracker), `public_key_hash`, `encrypted_tally_hash`, and all zero-knowledge proofs. Nothing on the `Election` row is mutated.
- **`CastVote.voter_hash`:** recomputed from the redacted voter JSON (`{election_uuid, uuid[, alias]}`), so it leaks no name or email hash while staying consistent with `/voters/`.
- **Verifier trade-off:** full per-ballot tally recomputation in `verify.html` works through the 5-day post-release window and stops once ciphertexts are withheld.

## Follow-Up Work (Not in This PR)

1. **Destroy server-held trustee keys (highest priority next):** add a deliberate, logged management command to set the secret exponent inside `Trustee.secret_key` to `null` (keeping the key shell so Helios-trustee checks continue to work) on released elections past a retention window, guard `helios_trustee_decrypt` against null exponents, audit any non-null `Election.private_key`, clear `CastVote.cast_ip`, and align database backup retention.
2. **Encrypted-tally verification mode (optional):** expose `Election.encrypted_tally` and add a mode in `verify.html` so anyone can verify trustee decryption proofs against the encrypted tally even after individual ciphertexts are withheld.
3. **Aliases by default (policy decision):** consider enabling `use_voter_aliases` by default on new elections.
