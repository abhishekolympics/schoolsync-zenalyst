# Notes on openapi.yaml (not changed; what I would change and why)

1. **Builds: return the job's URL.** `202` could carry `Location: /v1/tenants/{t}/jobs/{id}` (this service sends it
   anyway) and the job could carry `started_at` / `finished_at`, so clients don't have to guess how to poll.
2. **Approve on a rejected suggestion.** The contract only talks about `needs_review`. Allowing it (as this service
   does) is useful when a person can rename a column to fix it; the contract should say either way.
3. **Explicit error codes.** Listing the problem `type` codes per endpoint (`not_built`, `checks_failed`,
   `activation_refused`, `invalid_cursor`, ...) would let clients branch on them without reading prose.
4. **Bad query values.** `limit` above 1,000 or a malformed cursor needs a status; this service answers `422`.
5. **Versions as path integers.** A non-number in `/versions/{version}` is answered `404` here; the contract could
   declare it so clients don't see a framework-specific `422`.
6. **Join match rate with no left values.** The contract divides by "left rows with a non-empty value"; when there are
   none this service reports `0.0` (and so `unsafe`). Worth stating.
7. **Rejected values: `value` for missing keys.** A missing source value is reported as `null`, an empty or
   whitespace one as the string received; the contract could say so.
8. **Activation response.** Returning the previous version too (`{"active_version": 2, "previous_version": 1}`)
   would make rollback targets visible without another call.
9. **Health endpoint.** This service adds `GET /healthz` (no key, outside `/v1`) for load balancers; the contract
   could include it.
