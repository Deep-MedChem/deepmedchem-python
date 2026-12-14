# Changelog

## Unreleased

## 0.4.0b9 — 2026-12-10

- The hosted API no longer has a guest tier (removed on the server on 2026-12-10), so the
  SDK is keyed-only for it. A hosted client without an API key raises `DeepMedChemError`
  with `code="missing_api_key"` on its first request, before anything is sent, and points to
  https://cheese.deepmedchem.com/ for a free account.
- `guest=True` (clients and module-level functions) and CLI `--guest` are deprecated: they emit
  a `DeprecationWarning` (the CLI prints a warning) and leave the client without credentials,
  which ends in the same `missing_api_key` error. `--guest` is hidden from `--help`.
  `is_guest` is kept and is always `False`.
- Removed the guest route allowlist and the `guest_limit` no-retry case; a 429 is retried
  like any other rate limit. On-prem clients are unchanged and need no key.

## 0.4.0b8 — 2026-12-08

First PyPI release since 0.4.0b7. It also contains the on-prem builds 0.4.0b7+onprem1 to
+onprem3 listed below.

- A search is sent once: a POST that may still be running on the service is no longer
  re-sent after a read timeout, a dropped connection or a 504. 429 and 503 are still retried.
- Add `Selection.require_similarity(metric, reference=..., gt=/gte=/lt=/lte=)`: similarity
  bounds every returned molecule must pass, while `maximize_similarity` keeps the ranking.
- Substructure searches default to automatic database routing.
- On-prem CHEESE: one site URL discovers the installed libraries and routes each search.
- Otava orders and quotes go to the new address.
- An automatic search that selects no database now says why and what to pass, instead of
  "No database supports this request.": for example that one catalogue was left out because
  catalogues were not requested, and that `include_catalogues=True` or a named `database`
  searches it. The reasons come from the plan the service attaches to the error.
- On-prem CHEESE: `Hit.structure_id` (the same structure has the same ID in every library) and
  `Hit.also_in` (the other installed catalogues that hold it) are typed fields. `also_in` is
  `None` when the site did not look and empty when no other catalogue holds the structure.
- Add `combine_results(results, library_order=...)`: searches of several libraries as one row
  per structure, best score first, with the cheapest priced source chosen (else the first
  library) and every source listed. Requires a site that sends `structure_id`.

## 0.4.0b7+onprem2 — 2026-11-23

- A notebook kernel or shell can set `DEEPMEDCHEM_ON_PREM_URL` once for keyless Python and CLI access to its own CHEESE installation.

## 0.4.0b7+onprem1 — 2026-11-19 (offline V2 pilot build; not for PyPI)

- Add `Client(api_url=..., on_prem=True)` / `AsyncClient(..., on_prem=True)`: talk only to the
  given site, read no profile, saved, environment or provider credentials, and apply no guest
  restrictions. An explicit `api_key` is still sent.
- On-prem `search_many` sends one synchronous search per query (`max_concurrency`, default 1,
  at most 8), keeping query IDs, order and per-query errors (`run_id=None`). `state_file`,
  `poll_interval` and `resume_search_many` raise `UnsupportedOnPremError`
  (`code="unsupported_on_prem"`).

## 0.4.0b7 — 2026-11-03

- Allow structural catalogue sampling through the sync/async sample helpers and CLI; the server checks each release's capabilities. Synthon sampling with structural constraints remains unsupported.

- Keep search summaries to the searched population and similarity range. Automatic search
  sums catalogue populations of successfully searched releases, using compact K/M/B/T counts.
- Default single-query similarity searches to automatic routing over orderable synthon
  spaces. `--all` / `include_catalogues=True` also admits orderable enumerated/in-stock
  catalogues; research/hypothetical scope remains a separate explicit choice.
- Add `--synthesis 7d` / `synthesis="7d"` for server-enforced vendor synthesis upper bounds
  in business days, plus CLI availability filtering and auto `--explain` planning.
- Add the synthesis column (full unit words), per-hit database column in auto mode and
  typed `SynthesisEstimate` result metadata. Preserve full SMILES and same-source prices,
  timings and provenance in output and exports. Requires the matching backend release.
- Reuse native chemical queries across search, substructure search, selections and optimization, including nested boolean/count filters, linker paths, R-group conditions and embedding relationships.
- Add sync/async query validation and CLI `--query-file` support.


- Allow guest catalog, unfiltered similarity search and sampling when no credentials are
  configured; add explicit `guest=True` to sync/async clients and convenience functions,
  and `--guest` to CLI operations. Account-only operations fail locally without a key.
- Expose response `mode`, preserve guest warnings and budget/login details, and avoid
  retrying exhausted guest budgets or downgrading invalid credentials to guest access.
  Guest availability and limits remain controlled by the selected API deployment.

- Accept `(lower, upper)` objective scales and validate duplicate objective sources, external-only
  objective lists, and service collection caps locally. Exclusions require positive match counts
  and disallow upper count bounds so extra matches cannot bypass an exclusion.
- Reuse typed chemistry in `Selection.constrain`, `Selection.where`, and search `where`, `require`
  and `exclude` filters. Add repeatable optimization CLI structure flags alongside JSON constraints.
- Accept descriptor aliases `MolLogP`, `NumHDonors`, `NumHAcceptors`, `NumRotatableBonds`,
  `FractionCSP3` and `NumAromaticRings` in property ranges, selection `where`, and CLI `--where`.
  Text filters now accept digits in descriptor names, including `FractionCSP3` and `fsp3`.

- Add immutable, validated chemistry objects for optimization: property and ADMET ranges,
  required/excluded/alternative structures, normalization scales, and maximize/minimize
  objectives over properties, predictions, similarity or external scores.
- Accept typed constraints/objectives consistently in `optimize` and sync/async optimization
  creation; infer aggregate maximize direction for objective terms. Legacy dictionaries and
  property windows remain supported. Refresh the README and optimization examples.

## 0.4.0b4 (2026-10-21)

- Add the `onepot` alias for Onepot CORE 2.0 Lite and supplier information: 1 mg pricing ($250 for two components; $375 for three or more), estimated synthesis time and success, and US delivery timing.
- Preserve the source reaction and ordered vendor synthon IDs in Onepot order drafts addressed to `hello@onepot.ai`.
- Expose supplier offers alongside search and sampling results for reproducible ordering. Library availability remains determined by the live server catalog.

## 0.4.0b3 (2026-10-16)

### Added

- Per-database optimization capability discovery through synchronous and asynchronous
  `client.optimizations.capabilities(database)`, including release pins and supported ADMET units.
- Native ADMET optimization examples: supported constraints and objectives guide CP16
  acquisition and receive final full-product teacher validation; custom docking stays in
  the external scoring callback. Endpoint availability depends on the selected deployment
  and database.
- Native optimization constraints and objectives, streaming results, and campaign resume
  support from the intervening development updates.

## 0.4.0b2 (2026-10-13)

### Added

- **Price limits.** `search(..., max_price=200)`, `sample(..., max_price=200)` (module, `Client`,
  `AsyncClient`), `Selection.max_price()` and `dmc search/sample --max-price 200` keep molecules
  whose estimated price (whole USD, 1 mg, US delivery) is at most the limit. The server applies
  the limit inside the synthon search and prices every returned molecule again; nothing is
  filtered on the client. Unpriced molecules are dropped unless `keep_unpriced=True` /
  `--keep-unpriced`. Needs a platform release whose catalog lists `max_price` under
  `pricing.constraints`.

## 0.4.0b1 (2026-10-13)

### Breaking changes

The SDK now talks only to the DeepMedChem platform API (`/api/v2/...`). Classic CHEESE Search
(`api.cheese.deepmedchem.com`) will be deprecated soon, and nothing in the package calls it any
more.

- **Classic CHEESE catalogues removed.** The enumerated and in-stock catalogues added in 0.3.0b5 (#33, #40)
  are no longer routed to CHEESE Search: ENAMINE-REAL, ENAMINE-AA, CHEMSPACE-5B-RO5,
  CHEMSPACE-5B-BEYOND-RO5, CHEMSPACE-5B-FREEDOM, EXPLORE-ENUMERATED, EXPLORE-DIVERSE,
  EXPLORE-5P4B, SYNPLE-4B, XTALPI, MOLECULE-ONE, CHEMRIYA, MCULE-IN-STOCK, MCULE-FULL, MCULE-AA,
  MCULE-AA-IN-STOCK, MCULE-UNNATURAL-AA, MCULE-UNNATURAL-AA-IN-STOCK, MOLPORT,
  CHEMSPACE-SCREENING and ZINC15. Their IDs (in any case, e.g. `MCULE-IN-STOCK` or
  `mcule-in-stock`) now go to the platform API casefolded, like any other database ID, because
  the platform API will serve several of them under those IDs; this SDK reaches each one as soon
  as it does. Until then, `search`, `search_cheese`, `search_substructure`, `sample`,
  `search_many`, selections, runs and the matching `dmc` commands raise
  `deepmedchem.RetiredDatabaseError` (a `DeepMedChemError` and a `ValueError`, code
  `retired_database`) when the platform API answers that it does not serve the database. These
  rejected requests cost no credits. `optimize` reports the platform's own "not offered for
  optimizations" error. Other unknown or private database IDs still pass through unchanged.
- **`catalog()` / `dmc databases` list the platform catalog only.** They no longer merge in
  `/available_databases_full` or emit the `RuntimeWarning` when CHEESE Search is unreachable.
- **Usage now comes from the platform API.** `Client.usage()`, `AsyncClient.usage()`,
  `deepmedchem.usage()`, `deepmedchem.aio.usage()` and `dmc usage` read the new
  `GET /api/v2/usage` on the `api_url` host instead of classic `/rate-limit/status`. The balance is
  the same account-wide daily CHEESE Credit ledger, and reading it costs no credits. The `Usage`
  model follows the platform's snake_case wire format: `plan`, `limit`, `used`, `remaining`,
  `unlimited`, `window`, `usage_day`, `reset_at`, `seconds_to_reset`, `user_id`. The camelCase
  aliases (`resetAt`, `secondsToReset`, `userId`) and the `promo` block (`UsagePromotion`) are
  gone, and `dmc usage --json` prints the platform response. `limit` and `remaining` are `None`
  for unmetered service keys. A server that predates the endpoint (404) raises
  `DeepMedChemError` with code `usage_unavailable`. `dmc status --verify` still checks the key but no longer prints
  `plan` or `credits_*`; use `dmc usage`.
- **`account_url` removed.** The `account_url` client argument, the profile field and the
  `DEEPMEDCHEM_ACCOUNT_URL` environment variable are gone, and `dmc status` no longer prints
  `account_url`. Existing `config.toml` files that still contain `account_url` load normally;
  the key is ignored and dropped the next time the config is saved.

`dmc order` still recognises the vendor contacts for CSVs exported from the CHEESE web UI, so
existing exports of these catalogues can still be turned into quote requests.

### New features

- **Virtual subsets and SMARTS filters.** `dmc search` and `dmc sample` (and `search`/`sample`
  in Python) take `--subset NAME` (or `-d DATABASE:SUBSET`), `--where`, `--require`,
  `--require-count`, `--exclude` and `--explain`. Filters become one molecule selection sent to
  `/api/v2/selections`, so the server checks every result. `dmc subsets` lists the built-in
  subsets: amino acids, building blocks, warheads, ro5, ro3 and more.
- **Navigator optimization (beta).** `client.optimizations` and `dmc.optimize()` / `dmc optimize`
  drive resumable ask/tell optimizations of your own score over a chemical space, on accounts
  where the platform enables them.
- **Many query molecules in one run.** `Client.search_many()` runs each query as an item of one
  durable batch run and returns per-query hits in input order.
- **HTML export.** `SearchResult.to_html()` and `-o hits.html` save a self-contained page with
  2D structures.

### Fixes

- Browser login on the `dev` profile uses the dev CHEESE web app.
