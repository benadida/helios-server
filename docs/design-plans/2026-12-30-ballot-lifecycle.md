# Ballot Lifecycle Design

## Summary

Changing the encryption scheme for new elections (`2026-12-30-ec-crypto-migration.md`) does nothing for ballots already cast. This plan reduces what an attacker can learn about those ballots, and about future ones, through three lifecycle measures applied once an election is final: obfuscating voter identities, destroying the trustee secret key the server holds, and retiring individual ballot ciphertexts from public access after an audit window.

It is independent of the curve migration and can ship before, during or after it.

**SQL data model: no schema change is required.** Every measure can be done with data updates to existing columns plus rows in the existing `ElectionLog` table. A cleaner long-term shape would add up to four nullable columns; that trade-off is set out under "SQL data model" and is a decision for the owner.

## Definition of Done

- A completed election can be put through each measure by an explicit, logged, administrator-run step.
- After obfuscation, no public surface ties a voter's identity to a ballot.
- After key destruction, the server cannot decrypt the election, and the result still verifies.
- After ciphertext retirement, the public can still verify the decryption of the tally.
- Election hashes, ballot trackers and stored proofs are unchanged by all three.

**Out of scope:** re-encrypting old ballots; recalling copies of public data already taken; ballot secrecy against a future break of the group (see the migration plan's risks).

## Policy decisions needed

These are not engineering questions.

1. When obfuscation happens: at result release, or after an audit window.
2. Length of the audit window and of the key-retention period.
3. Whether voter UUIDs are re-issued at obfuscation.
4. Whether new elections should use voter aliases from the start.
5. Whether retired ciphertexts are eventually deleted outright.
6. Whether administrators of past elections are notified before their elections are processed.

## Acceptance Criteria

**ballot-lifecycle.AC1: Voter identities are obfuscated**
- AC1.1: After obfuscation, no public page, JSON endpoint or download for the election returns a voter's name, login ID, email or `voter_id_hash`; administrators still see names.
- AC1.2: Aliases are assigned by a uniform random shuffle; on an election of at least 20 voters they are not in registration or name order.
- AC1.3: The public voter list is not ordered by login ID and cannot be searched by name.
- AC1.4: The election hash is unchanged, and the election's ballots and decryption proofs still verify.

**ballot-lifecycle.AC2: The server's trustee key is destroyed**
- AC2.1: After destruction, no stored value for the election contains the secret exponent, and the result still verifies from the stored decryption factors and proofs.
- AC2.2: The Helios trustee is still shown as the Helios trustee in the admin pages, and the server refuses to attempt decryption with a destroyed key.
- AC2.3 (failure): Destruction is refused for an election whose result has not been released.

**ballot-lifecycle.AC3: Ciphertexts are retired**
- AC3.1: After retirement, individual ballot ciphertexts are not served publicly; ballot trackers, the encrypted tally, the result and the decryption proofs still are.
- AC3.2: A digest of the ballot set is published with the result, and a retired ballot set released to an auditor checks against it, including after voter obfuscation.
- AC3.3: The verifier can check every trustee's decryption proof against the published encrypted tally without downloading any ballot.
- AC3.4 (failure): Retirement is refused for an election whose result has not been released.

**ballot-lifecycle.AC4: Data model**
- AC4.1: `makemigrations --check` reports no changes.

## Threats, most likely first

1. **The server's own keys.** `Election.generate_trustee` stores the Helios trustee's secret key in the database and nothing ever clears it. Where Helios is the only trustee, a database or backup leak decrypts every ballot with no cryptanalysis.
2. **Named ballots.** Unless an election uses voter aliases, public pages pair each name with a ballot tracker, so a decrypted ballot is attributable.
3. **A future break of the group.** Not practical today. A large quantum computer would break the 2048-bit group and both curves alike. Anyone who has already copied the ciphertexts keeps them.

## Design

### Recording state without new columns

Each measure is an explicit command that writes an `ElectionLog` row. Whether an election has been obfuscated or had its ciphertexts retired is read from the log. `ElectionLog` is indexed on election and time.

Not used: `Election.archived_at`, which is an existing reversible admin toggle with a different meaning; `Election.voters_hash` and `use_voter_aliases`, which are part of the election JSON and therefore of the election hash, so changing them after freeze would stop every ballot and proof from verifying.

### Voter identity obfuscation

A decrypted ballot only harms a voter if it can be tied to them, so this protects ballots even while their ciphertexts are public. It is the minimum measure.

- **Aliases.** Every voter of the election gets an alias in the existing `Voter.alias` column, in random order. Aliases are normally issued `V1`, `V2`, … in registration order, which for a bulk upload is often alphabetical and would give the voter away.
- **Voter JSON.** The `legacy/Voter` serializer already emits only `election_uuid`, `uuid` and `alias` when a voter has an alias, dropping `name` and `voter_id_hash`. The latter is an unsalted SHA-256 of the login ID, often an email address, and is reversible by guessing. This covers `/voters/` and `/voters/<voter_uuid>`.
- **HTML list and CSV.** These decide what to show from the election's `use_voter_aliases` setting, not from the voter's alias. They must also treat an obfuscated election as aliased.
- **Ordering and search.** The public list and CSV are ordered by login ID and accept a name search, which would reveal alphabetical position and map any name to its alias. For obfuscated elections: order by alias, no name search for non-administrators.
- **Cast-vote page.** `/v/<tinyhash>` and `/vh/<vote_hash>` show the voter's name and follow the same rule.
- **Voter UUIDs.** Cast-vote records carry `voter_uuid`. Anyone with an old copy of the named list can join on it, so protection against earlier copies is only complete if UUIDs are re-issued, which changes voter page URLs. Policy decision 3.
- **`voter_hash`.** Each cast vote's `voter_hash` is not stored; it is recomputed from the voter on every request, so it changes when the voter is aliased. The policy text must explain this to anyone who recorded the old values. `voters_hash` is not affected: the code that would compute it returns early, so it is empty.

Cost: the public can no longer check a finished election's voter roll for people who should not have been on it. Administrators still see names.

Limits: it cannot remove names from copies made earlier, and it cannot hide a voter in a very small election where the result itself reveals the vote.

### Destroying the server's trustee key

After result release plus the retention period, the secret exponent in `Trustee.secret_key` is overwritten with null while the rest of the stored key object stays. This was checked against today's code: the value loads and saves, and the places that recognize the Helios trustee by a non-empty `secret_key` (`get_helios_trustee`, `has_helios_trustee`, `list_trustees.html`) keep working. `helios_trustee_decrypt` gains a guard against a null exponent.

Nothing is lost for verification: the decryption factors and their proofs are already stored and served. The step is irreversible, so it is never automatic on a timer alone. Database backups need a matching retention rule or the key survives in them.

### Retiring ciphertexts

Public ciphertexts are what let anyone check the tally, so they stay public while an election is open and through the audit window. After that, retiring them prevents future harvesting, at the cost that later re-verification of individual ballots needs an auditor to request the set.

- **Endpoints that serve ciphertexts** and stop doing so publicly after retirement: `/ballots/<voter>/all`, `/ballots/<voter>/last`, the cast-vote pages `/v/<tinyhash>` and `/vh/<vote_hash>`, and the audited-ballot view. `/ballots/` serves trackers only and stays.
- **Public encrypted tally.** There is no endpoint for it today; the verifier rebuilds the tally by downloading every ballot. A new endpoint serves the stored `Election.encrypted_tally`, and the verifier gains a mode that checks each trustee's decryption proof against it. Without this, retirement would end public verification of the decryption.
- **Ballot-set digest.** Published with the result and visible through the audit window, recorded in the election log. It is computed over voter-independent data only: the sorted `(vote_hash, vote)` pairs of the counted ballots. Including `voter_uuid` or `voter_hash` would make it stop matching once voters are obfuscated.
- **Release to an auditor.** Administrators can export the retired set, which checks against the digest.

### SQL data model

| Need | Zero-migration approach | Cleaner alternative |
|------|-------------------------|---------------------|
| "Voters obfuscated" state | `ElectionLog` row | nullable `Election.voters_obfuscated_at` |
| "Ciphertexts retired" state | `ElectionLog` row | nullable `Election.ciphertexts_retired_at` |
| Ballot-set digest | `ElectionLog` row (88 characters; the column holds 500) | `Election.ballot_set_digest` |
| Destroyed-key marker | null exponent inside the existing `secret_key` value | `Trustee` boolean |
| Aliases | existing `Voter.alias` | none needed |
| Encrypted tally endpoint | existing `Election.encrypted_tally` | none needed |

The zero-migration approach costs a log lookup per check and depends on matching log text. The plan uses it, per the owner's preference. None of the alternatives alters an existing column or adds a table.

## Implementation Phases

### Phase 1: Voter obfuscation
**Goal:** No public surface ties identity to ballot on a completed election.

**Components:** the obfuscation command; random-order aliases; the HTML list, CSV and cast-vote page honoring obfuscation; alias ordering and no public name search; optional UUID re-issue; policy text.

**Dependencies:** Policy decisions 1, 3, 4.

**Done when:** ballot-lifecycle.AC1 and AC4 pass.

### Phase 2: Key destruction
**Goal:** The server can no longer decrypt a finished election.

**Components:** the destruction command with its release-and-retention check; the null-exponent guard; backup retention rule.

**Dependencies:** Policy decision 2.

**Done when:** ballot-lifecycle.AC2 and AC4 pass.

### Phase 3: Ciphertext retirement
**Goal:** Ballot ciphertexts stop being served after the audit window, without ending public verification.

**Components:** ballot-set digest; public encrypted-tally endpoint; verifier mode for it; the retirement command and endpoint checks; auditor export.

**Dependencies:** Policy decisions 2, 5. Edits `heliosverifier/verify.html`, which the curve migration's last phase also edits; coordinate the two.

**Done when:** ballot-lifecycle.AC3 and AC4 pass.

### Phase 4: Existing elections
**Goal:** The measures are applied to elections already completed.

**Components:** a one-time pass over completed elections, in the order obfuscate, destroy keys, retire; administrator notice if policy requires it.

**Dependencies:** Phases 1 to 3; policy decision 6.

**Done when:** every election whose result was released before the cutoff has been processed and logged.

## Risks

- **Irreversibility.** Key destruction and UUID re-issue cannot be undone. Each is a deliberate command with a logged record, never a side effect.
- **Partial benefit for old elections.** Anything public for years may already have been copied. These measures stop further exposure; they do not undo past exposure.
- **Verifiability trade.** Retiring ciphertexts narrows who can re-verify individual ballots later. The audit window is the control.
