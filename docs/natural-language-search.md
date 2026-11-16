# Natural-language search (SI)

SI lets a user type a plain-English request in the Science Data Portal. The
backend asks an LLM to turn it into a small structured filter, validates that
filter against an allow-list, builds a MongoDB query from it, and returns the
usual search response. If anything goes wrong the user transparently gets
normal full-text results.

SI is **off by default**, can be switched off instantly for every worker, and
every request is logged and monitored.

## Diagrams

Plain-language pictures of the system. Sources and a render script are in
[diagrams/](diagrams/) (`./diagrams/build.sh` regenerates the PNGs with Chrome).

![The journey of a question](diagrams/1-journey.png)

![The stack](diagrams/2-stack.png)

![What we store, and why](diagrams/3-storage.png)

![Why the AI can't break anything](diagrams/4-safe-query.png)

![The safety nets](diagrams/5-safety-nets.png)

## Architecture

```
POST /search/nl
  |
  v
guards ---- kill switch (cached 5s) -> blocklist -> rate limit -> budget
  |   any miss: skip SI, serve full-text, report nl2filter.fallback
  v
translator -- versioned prompt + user text -> LLM (one call, 8s timeout, no retry)
  v
validator --- JSON only, pydantic schema, field/operator/collection allow-list
  v
query_builder  the ONLY place Mongo operators are created (re.escape, operator allow-list)
  v
executor ---- RecordCRUD.run_query (same paging, dedup and response shape as /records)
  v
query_log (every request, including blocked and switched-off ones)
```

| Module (`app/si/`) | Role |
|---|---|
| `schema_config.py` | Allowed collections, fields, operators, type labels, limits. Add a field here. |
| `models.py` / `validator.py` | `NL2FilterRequest` and LLM-output validation |
| `query_builder.py` | Validated filter -> Mongo query |
| `interpretation.py` | Validated filter -> `[{label, value}]` shown to the user |
| `providers/` | `LLMProvider` protocol, `OpenAIProvider`, `FakeProvider`. The only code that talks to an LLM. |
| `prompts/nl2filter_v2.txt` | System prompt (v1 is kept for reference); its version is logged with every request |
| `translator.py` | Timeout, concurrency cap, query sanitising |
| `control.py` | Kill switch state and runtime limits (MongoDB, cached in-process) |
| `guards.py`, `ratelimit.py`, `usage.py`, `blocklist.py`, `breaker.py` | Abuse protection |
| `query_log.py`, `audit.py` | Observability |
| `admin_auth.py` | Admin authentication (swap this file for SSO/JWT) |
| `service.py`, `executor.py` | Request orchestration and execution |

Because nothing in the request path trusts the LLM, prompt injection can at
worst produce a different valid filter. It cannot produce a Mongo operator, an
unlisted field or collection, or an unescaped regex.

## Public endpoints

`POST /rmm/search/nl`

```json
{ "query": "datasets about entropy from 2019 to 2023 by Jane Doe", "page": 1, "size": 10 }
```

The response is the normal search response plus:

```json
"nl2filter": {
  "fallback": null,
  "interpretation": [
    {"label": "Topic", "value": "entropy"},
    {"label": "Type", "value": "Datasets"},
    {"label": "Author", "value": "Jane Doe"},
    {"label": "Years", "value": "2019 \u2013 2023"}
  ]
}
```

`fallback` is `null` or one of `disabled`, `rate_limited`, `budget_exceeded`,
`llm_unavailable`, `invalid_json`, `no_results`. In every non-null case the
results come from the standard full-text search and `interpretation` is empty.
The endpoint does not return an error because of SI.

Mapping notes: a validation failure is reported as `invalid_json`; an
unexpected internal SI failure as `llm_unavailable`; a blocklisted client as
`rate_limited`; anything that makes SI state unreadable as `disabled`.
Queries longer than the limit are truncated.

`GET /rmm/search/nl/status` returns only `{"enabled": true|false}` with
`Cache-Control: public, max-age=30`. The frontend uses it to show or hide the
SI toggle.

## Configuration

Set through the usual settings mechanism (`app/.env` or the environment).

| Variable | Default | Description |
|---|---|---|
| `SI_ENABLED` | `false` | Must be `true` to run SI. `false` is a hard override that beats the database switch. |
| `SI_PROVIDER` | `openai` | `openai` or `fake` (deterministic, no network; for local dev) |
| `SI_MODEL` | `gpt-4o-mini` | Model name sent to the provider |
| `SI_API_KEY` | empty | Provider API key. Never logged. |
| `SI_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible base URL |
| `SI_LLM_TIMEOUT_S` | `8` | Hard timeout for the LLM call |
| `SI_LLM_MAX_CONCURRENCY` | `4` | Concurrent LLM calls per worker |
| `SI_LLM_MAX_OUTPUT_TOKENS` | `400` | |
| `SI_PRICE_IN_PER_MTOK` / `SI_PRICE_OUT_PER_MTOK` | `0.15` / `0.60` | USD per million tokens, used for cost estimates |
| `SI_PROMPT_VERSION` | `nl2filter_v2` | File name under `app/si/prompts/` |
| `IP_HASH_SALT` | empty | **Required.** Secret salt for client hashing. SI stays off without it. |
| `SI_TRUSTED_PROXY_HOPS` | `0` | Number of reverse proxies whose `X-Forwarded-For` entry is trusted |
| `SI_LOG_RETENTION_DAYS` | `90` | TTL for `si_query_log` |
| `SI_CONTROL_CACHE_TTL_S` | `5` | How long each worker caches the kill-switch state |
| `SI_MONGO_URI`, `SI_DB_NAME` | main URI / DB | Optional separate MongoDB for SI collections (needs write access) |
| `ADMIN_KEYS` | empty | `name=sha256hex` pairs, comma separated. Empty means admin routes return 404. |
| `ADMIN_ALLOWED_CIDRS` | empty | Optional comma-separated CIDRs allowed to reach admin routes |
| `ADMIN_RATE_LIMIT_PER_MIN` | `60` | Per admin key |
| `ADMIN_MAX_FAILED_AUTH` / `ADMIN_LOCKOUT_MINUTES` | `5` / `15` | Failed-auth lockout per source IP |

Runtime limits start from these settings and can be changed with
`PATCH /admin/si/limits` (stored in MongoDB, validated bounds):
`SI_RATE_LIMIT_PER_MIN` (10), `SI_GLOBAL_RATE_LIMIT_PER_MIN` (120),
`SI_MAX_QUERY_LENGTH` (300), `SI_DAILY_TOKEN_BUDGET` (1,000,000),
`SI_DAILY_COST_BUDGET_USD` (5), `SI_MONTHLY_TOKEN_BUDGET` (20,000,000),
`SI_MONTHLY_COST_BUDGET_USD` (100), `SI_BREAKER_ERROR_RATE_PCT` (50),
`SI_BREAKER_WINDOW_MINUTES` (5), `SI_BREAKER_MIN_SAMPLES` (20),
`SI_BREAKER_RATE_ANOMALY_RPM` (600), `SI_BREAKER_TRIP_ON_BUDGET` (true).

## Kill switch

State lives in the `si_control` collection (one document), so all workers and
instances share it. Each worker caches it for `SI_CONTROL_CACHE_TTL_S`
seconds, so a change takes effect everywhere within about 5 seconds.

SI is enabled only when **all** of these hold:

1. `SI_ENABLED=true` in the environment
2. `IP_HASH_SALT` is set
3. the database switch is not disabled
4. the control state can be read (if MongoDB cannot be read, SI is treated as
   disabled and full-text results are served)

The circuit breaker disables SI itself (`tripped_by: "auto"`, with a reason)
when the LLM error rate over the window exceeds the threshold, when a budget
is exhausted (optional), or when global requests per minute exceed the anomaly
ceiling. An admin must re-enable it. Invalid model output does not count
toward the error rate, so hostile input cannot trip the breaker.

### Emergency disable

Fastest, from any machine with admin access:

```bash
curl -X POST https://HOST/admin/si/disable \
  -H "X-Admin-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"reason": "unexpected cost spike"}'
```

If the admin API is unreachable, set `SI_ENABLED=false` and restart or redeploy
the service. The environment override wins over the database. If MongoDB is
down SI is already off.

## Admin API

Mounted at `/admin/si` (not under `/rmm`), absent from `/docs` and
`openapi.json`, and authenticated on every route with the `X-Admin-Key`
header.

- No admin key configured: every route returns 404.
- Missing key, wrong key and locked-out clients get the same 401.
- Failed attempts count per source, and after `ADMIN_MAX_FAILED_AUTH` failures
  that source is locked out for `ADMIN_LOCKOUT_MINUTES` (even with a valid key).
  A source is an IPv4 address or a whole IPv6 /64. There is no sleep on
  failure, so bad requests cannot tie up workers that also serve the public API.
- If the lockout is ever triggered against you (for example by someone sharing
  your address), `SI_ENABLED=false` in the environment is still a complete
  emergency stop.
- Keys are stored as SHA-256 hashes and compared in constant time. Each key
  has a name, which is what appears in the audit log. Rotate by adding a new
  name, switching clients, then removing the old one.
- Write actions are recorded in `si_admin_audit` (who, what, when, source IP,
  old and new values).

Create a key and its hash:

```bash
KEY=$(openssl rand -hex 32)
echo -n "$KEY" | shasum -a 256      # put the digest in ADMIN_KEYS=alice=<digest>
```

| Route | Purpose |
|---|---|
| `GET /admin/si/status` | State, reason, who/when, budget used, breaker state |
| `POST /admin/si/disable` | Body `{"reason": "..."}` (required) |
| `POST /admin/si/enable` | Re-enable (also required after an automatic trip) |
| `GET /admin/si/stats?window=1h\|24h\|7d` | Volume, fallbacks, p50/p95 latency, tokens, cost, top blocked clients |
| `GET /admin/si/logs` | Filters `since`, `until`, `fallback`, `client_ip_hash`, `q`; `cursor`, `limit` (max 200) |
| `GET /admin/si/blocklist` | Active entries |
| `POST /admin/si/blocklist` | `{"client_ip_hash", "reason", "expires_at"?}` |
| `DELETE /admin/si/blocklist?client_ip_hash=...` | Remove an entry |
| `GET /admin/si/limits`, `PATCH /admin/si/limits` | Runtime limits |

```bash
H="X-Admin-Key: $KEY"
curl -H "$H" https://HOST/admin/si/status
curl -H "$H" "https://HOST/admin/si/stats?window=24h"
curl -H "$H" "https://HOST/admin/si/logs?fallback=rate_limited&limit=20"
curl -H "$H" "https://HOST/admin/si/logs?q=entropy&cursor=NEXT_CURSOR"
curl -X POST -H "$H" -H "Content-Type: application/json" \
  -d '{"client_ip_hash":"0123456789abcdef0123456789abcdef","reason":"scraping","expires_at":"2030-01-01T00:00:00Z"}' \
  https://HOST/admin/si/blocklist
curl -X PATCH -H "$H" -H "Content-Type: application/json" \
  -d '{"rate_limit_per_min": 5, "daily_cost_budget_usd": 2}' \
  https://HOST/admin/si/limits
curl -X POST -H "$H" https://HOST/admin/si/enable
```

### Admin console

A browser console for the same routes is served at `/admin/si/ui/` (and under
`/rmm/admin/si/ui/` when behind the prefix). It shows the on/off switch with
the circuit-breaker state, requests and fallbacks over time, latency, tokens
and cost, budget usage, the request log, the blocklist, limits and an activity
list.

- It uses the same admin key. You type it into the page; it is kept only in
  the page's memory (never in a cookie, `localStorage`, the URL or a log),
  sent as `X-Admin-Key`, and forgotten on reload, on **Lock**, or after 15
  minutes without activity.
- The page files carry no data. They are still hidden (404) when no admin key
  is configured or the client is outside `ADMIN_ALLOWED_CIDRS`, and the proxy
  rule below covers them (`/admin/`).
- It is served with a strict Content-Security-Policy (no inline code, no
  third-party resources, no framing), `no-store` caching and no referrer. It
  builds the page with text nodes only, so logged queries and model output
  cannot inject markup.
- Light and dark follow the system setting.

### Settings from oar-config

When the app loads its configuration from oar-config (`USE_REMOTE_CONFIG`),
add these keys to the `oar-rmm*.yml` file for the environment. Quote the
values; an unquoted YAML `false` is read as empty and ignored.

```yaml
oar.si.enabled: "true"                 # SI_ENABLED  (off unless true)
oar.si.provider: "openai"              # SI_PROVIDER
oar.si.model: "gpt-4o-mini"            # SI_MODEL
oar.si.api.key: "..."                  # SI_API_KEY
oar.si.ip.hash.salt: "..."             # IP_HASH_SALT (long random string)
oar.si.trusted.proxy.hops: "1"         # SI_TRUSTED_PROXY_HOPS
oar.si.admin.keys: "alice=<sha256 hex of alice's key>"   # ADMIN_KEYS
oar.si.admin.allowed.cidrs: "10.0.0.0/8"                 # ADMIN_ALLOWED_CIDRS
```

Other optional keys: `oar.si.base.url`, `oar.si.llm.timeout`,
`oar.si.log.retention.days`. Put only the **SHA-256 digest** of each admin key
in `oar.si.admin.keys`, never the key itself, so the config repository never
holds a usable credential. Environment variables still work as before.

### Block the admin routes at the proxy

The RMM is a public API, so the app-level key is a second layer, not the only
one. Admin routes must be reachable only from the internal network or VPN.
Block both the bare and the prefixed path:

```nginx
location ~ ^/(rmm/)?admin/ {
    allow 10.0.0.0/8;      # internal / VPN ranges
    deny  all;
    proxy_pass http://rmm_backend;
}
```

`ADMIN_ALLOWED_CIDRS` enforces the same rule inside the app.

**Behind a proxy, set `SI_TRUSTED_PROXY_HOPS` to the number of proxies in
front of the app (for example `1`).** The app then reads the client address
from the right-hand end of `X-Forwarded-For` (all header lines are joined, and
only entries added by your own proxies are trusted). With the default of `0`
the address is the socket peer, so behind a proxy every user looks like one
client: the SI rate limit becomes a single shared bucket, one anonymous user
can lock the admin API out for everyone, and `ADMIN_ALLOWED_CIDRS` is checked
against the proxy rather than the user. Your proxy must also overwrite or
append to `X-Forwarded-For`, never pass a client-supplied value through as the
last entry.

## Monitoring

- **Admin console and stats**: `/admin/si/ui/` and `GET /admin/si/stats`
  read the shared `si_query_log`, so they show volume, fallbacks, latency,
  tokens, cost and top blocked clients across all workers and instances.
- **Logs**: one JSON line per request on logger `app.si`, carrying `request_id`.
  Provider errors never include the API key.
- **MongoDB collections**: `si_control`, `si_query_log`, `si_admin_audit`,
  `si_blocklist`, `si_rate_limit`, `si_usage`, `si_breaker_buckets`.
- Budgets log a warning once per day/month when 80% is reached.

## Privacy and retention

`si_query_log` stores, per request: timestamp, request id, **salted hash** of
the client address (never the address; IPv6 clients are grouped by /64), truncated user agent, the query text truncated to
the max length and redacted of obvious emails and phone numbers, prompt
version, provider/model, token and cost estimates, latencies, truncated raw
model output (also redacted), validation result, the validated filter, result
count, fallback, error class and, when the model call fails, a short error
detail (the HTTP status and the provider's message, with keys and tokens
removed and the text truncated). The detail is visible only in the admin
console and the server log; it is never returned to API clients. Documents expire after `SI_LOG_RETENTION_DAYS`
(default 90) through a TTL index; lowering it applies at the next start.
Nothing is stored (no query text, user agent or client hash) while SI is off in
the environment (`SI_ENABLED` not true) or `IP_HASH_SALT` is unset; requests
are only logged while SI is configured on, including while it is switched off
through the kill switch.
Rotating `IP_HASH_SALT` unlinks all previously logged hashes and stops existing
blocklist entries from matching. The admin audit log records the admin's source IP
and is not subject to the TTL.

## Runbook: abuse detected

1. Confirm: `GET /admin/si/stats?window=1h` (volume, fallbacks, top blocked
   clients) and `GET /admin/si/logs?fallback=rate_limited`.
2. If cost or load is at risk, stop it first: `POST /admin/si/disable`
   (or `SI_ENABLED=false`). Users keep getting full-text search.
3. Identify clients: in the logs, find the dominant `client_ip_hash`.
4. Block them: `POST /admin/si/blocklist` with a reason and, if appropriate,
   an expiry. Blocked clients get full-text results with `rate_limited`.
5. Tighten limits if it was distributed: `PATCH /admin/si/limits`
   (`rate_limit_per_min`, `global_rate_limit_per_min`, budgets).
6. Check the audit trail and budget: `GET /admin/si/status`.
7. Re-enable with `POST /admin/si/enable` once traffic is normal. After an
   automatic trip, read `reason` in the status first.
8. Afterwards: review `si_admin_audit`, rotate the admin key if it may have
   leaked, and note the incident.

## Extending

- New searchable field: add one `FieldSpec` entry in `schema_config.py`.
  Validation, query building, interpretation and the prompt follow.
- New prompt: add `prompts/nl2filter_v3.txt` and set `SI_PROMPT_VERSION`.
- New provider: implement `LLMProvider.translate` and register it in
  `providers/__init__.py`.

## Limits worth knowing

- Rate limits use fixed one-minute windows, so a burst of up to twice the
  limit is possible across a boundary.
- The date range applies to the `modified` field (the only date every record
  has); change `DATE_FIELDS` in `schema_config.py` to use another.
- Tests never call a real LLM; they use `FakeProvider`:
  `python -m pytest tests/si`.
