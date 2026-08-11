# Phase 5B: Supabase `/auth/v1/user` Short-Lived Cache

Date: 2026-08-11

## Scope

This phase changes only the successful Supabase `/auth/v1/user` fallback in
`backend/catti_api/auth.py`. It does not change Bootstrap SQL, database
connections, JWT validation, authorization, frontend UI, or deployment
configuration.

## Behaviour Before

When a verified JWT did not contain a trusted email-confirmation signal, every
authenticated request called Supabase `GET /auth/v1/user`. On the live service,
this frequently added roughly 0.5 to 2.5 seconds to `supabase_user_ms` for an
otherwise normal request.

## Change

- Successful `/auth/v1/user` dictionary payloads are cached only in the current
  Python process.
- The key is `SHA-256(bearer token)`; neither the token nor the digest is logged.
- TTL is 30 seconds, capped at the already verified JWT `exp`.
- The cache is an `OrderedDict` protected by `threading.Lock`, capped at 128
  entries. Restarting Render clears it naturally.
- HTTP failures, invalid JSON, and non-object payloads are not cached.
- Cache hits do not call Supabase and therefore do not add
  `supabase_user_ms` or `external_http_request_count`.

Every request still performs all of the following:

- JWKS/signature verification and `exp`, `iss`, `aud`, `sub` validation;
- `resolve_cloud_user()` and the local `is_active`/`status` check;
- database-backed permission evaluation, including `require_admin()` /
  `require_permission()`.

JWT role and `user_metadata` are still not trusted for administrator access.

## Regression Coverage

New test file: `tests/test_supabase_user_cache.py`.

It verifies:

- the first same-token request calls `/user`, while the second uses the cache;
- different tokens do not share an entry;
- TTL expiry and a JWT expiry earlier than the TTL both revalidate;
- failed `/user` responses are never cached;
- the cache has a fixed 128-entry bound;
- timing/external-request observers do not receive a token, digest, or profile;
- a locally disabled user is rejected even with a profile cache hit;
- a demoted administrator loses dashboard access even with a profile cache hit.

Validation completed locally:

| Check | Result |
| --- | --- |
| `pytest tests/test_supabase_user_cache.py -q` | 9 passed |
| Existing cloud-auth + Phase 3 tests | 95 passed |
| Full Python regression | 204 passed, 2 skipped |
| `npm test` | 82 passed |
| `npm run lint` | passed |
| `python -m compileall -q backend tests` | passed |

## Deployment

- Git commit: `bf133870fa68d115fb08cea4974fe6b9785967b5`
- Commit message: `Cache successful Supabase user lookups`
- Render deployment: `dep-d9tcj1gae00c73au4q20`
- Trigger: GitHub `main` commit, Auto Deploy
- Started: `2026-08-11T07:04:38.4377Z`
- Live: `2026-08-11T07:07:14.308146Z`

Render reported the deployed commit as `bf133870fa68d115fb08cea4974fe6b9785967b5`.

## Live Evidence

All samples below are `web_request_performance` records from the live Render
instance. No token, token digest, email, or user profile was collected or
recorded.

### Cold Session Followed by Warm Bootstrap

| Request | Cache state | total_ms | auth_ms | supabase_user_ms | external_http_request_count | sql_query_count |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `/api/v1/session` | cold | 1660.588 | 776.794 | 279.361 | 2 | 5 |
| `/api/bootstrap` | warm, same browser session | 2981.422 | 0.634 | 0.000 | 0 | 26 |

The cold session made two external requests: one JWKS fetch and one
`/auth/v1/user` request. The following Bootstrap request still performed JWT
verification and local user resolution, but made no external auth request and
recorded `supabase_user_ms=0`.

### Admin Cold-Cache Samples

| Request | total_ms | auth_ms | supabase_user_ms | external_http_request_count | db_acquisition_ms | db_query_ms | sql_query_count |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `/api/v1/admin/dashboard` | 4605.116 | 2259.582 | 2259.183 | 1 | 1184.449 | 1092.351 | 10 |
| `/api/v1/admin/users` | 2725.789 | 548.570 | 547.943 | 1 | 1128.313 | 984.276 | 12 |

The initial admin-page mount intentionally prefetches multiple permitted
sections in parallel. On an empty cache, those requests can all reach
`/auth/v1/user` before the first one writes its result. This phase deliberately
does not add a single-flight/coalescing mechanism because that would broaden
the approved cache change.

### Admin Warm-Cache Measurement Limitation

The in-app browser control channel repeatedly timed out before dispatching the
second administrator-only UI request. The test was not bypassed by reading
browser storage or extracting a bearer token. Therefore an online warm sample
for `/api/v1/admin/dashboard` and `/api/v1/admin/users` is not claimed here.

The cache-hit behaviour itself is covered by the focused regression test and
was demonstrated online for the immediately following Bootstrap request. The
local tests additionally prove that cached user-info never bypasses local
disable or administrator-role checks.

## Remaining Constraints

- The cache is process-local. A Render restart or a future multi-instance
  deployment starts cold independently.
- A burst of simultaneous first requests for the same token can duplicate
  `/user` calls before any response populates the cache.
- TTL is intentionally short (30 seconds) to limit staleness. Local account
  status and business-database authorization remain live on every request.
- This phase does not change the separate PostgreSQL/Supabase region latency
  or the remaining Bootstrap SQL cost.

## Stop Point

Phase 5B is complete. No Auth restructuring, single-flight cache, database
change, service migration, or other performance optimization was performed
after this report.
