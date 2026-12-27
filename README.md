# cheaptracker

A serverless BitTorrent DHT media indexer and multilingual hybrid search API built with AWS Lambda (Python 3.12 on ARM64), S3, Parquet, DuckDB, TMDB, Step Functions, and Amazon Bedrock.

Only index content you are authorized to collect and serve.

## Architecture

```text
Step Functions Standard workflow
  RunCrawler -> Wait($.delay_sec) -> RunCrawler
                   |
                   v
          Crawler Lambda (reserved concurrency = 1)
                   |  DHT + BEP-10/BEP-9 + TMDB + Bedrock
                   v
          s3://bucket/raw/YYYY/MM/DD/timestamp.parquet
                   |
                   | EventBridge rate(1 day)
                   v
          Compactor Lambda + DuckDB
                   v
          s3://bucket/media/catalog.parquet
                   ^
                   | catalog + uncompacted raw batches
                   v
          Query Lambda Function URL + JWT auth + DuckDB + Bedrock
```

There are no EC2 instances, databases, search clusters, VPCs, or NAT gateways. Lambda functions have outbound internet access because they are not attached to a VPC. DHT uses UDP bootstrap routers and TCP peer connections; the HTTPS names sometimes shown in BitTorrent documentation are not used as HTTPS endpoints for DHT.

## Project layout

```text
template.yaml                         SAM infrastructure and least-privilege IAM
samconfig.toml                        Default deployment settings
statemachine/sequential_crawl.asl.json  Sequential crawler loop
shared/schema.py                      Canonical PyArrow media/torrent schema
shared/parsing.py                     PTN parsing and embedding context
crawler/                              DHT, peer metadata, TMDB, and crawl handler
compactor/                            Nightly DuckDB compaction handler
query/                                JWT auth, hybrid search handler, and ARM64 container
tests/                                Local schema, protocol, compaction, and search tests
```

## Data layout

- `raw/YYYY/MM/DD/{timestamp}.parquet`: immutable output from one crawler invocation.
- `media/catalog.parquet`: compacted master catalog, sorted by numeric `tmdb_id` and then `media_key`.
- `cache/tmdb/v2/{append_sha256}/{media_type}_{tmdb_id}.json`: complete unmodified TMDB detail responses, including images and other currently unused appendages. The digest isolates different appendage sets and prevents legacy narrow entries from being reused.

Each catalog row represents one `movie:{tmdb_id}` or `tv:{tmdb_id}`. This media key is canonical because TMDB IDs are unique only within a media type; IMDb IDs remain optional secondary metadata. Localized titles and descriptions are maps, and all discovered torrents are nested in a `torrents` array. Torrent entries contain the lowercase SHA-1 infohash, raw name, optional season/episode, quality, byte size, and creation timestamp. Vectors have 256 `float32` dimensions when available; an isolated embedding failure leaves a null vector so the item remains text-searchable instead of aborting the whole batch. See `shared/schema.py` for the canonical Arrow schema.

The crawler validates and normalizes the appendage list before every cache read, then caches the full TMDB JSON response under a SHA-256 digest of that list before extracting search fields. Legacy or different-appendage entries therefore cannot satisfy a newer request. Movie and TV requests include broad `append_to_response` sets covering changes, credits, external IDs, images, keywords, recommendations, reviews, similarities, translations, videos, and type-specific data such as release dates, lists, content ratings, and episode groups. Image posters, backdrops, logos, and their URLs are preserved as JSON metadata; binary image assets are not downloaded. Set `TMDB_APPEND_TO_RESPONSE` to override the appendage list when needed; TMDB accepts between 1 and 20 comma-separated appendages per request. Broad appendage sets can increase TMDB latency and S3 cache storage.

Raw batches expire after three days and the TMDB cache after 30 days as a cost guardrail. The compactor deletes only the raw objects included in a successful, verified catalog write. It has 2048 MB of temporary storage for staging large catalogs; its first S3 cold start installs `httpfs` into `/tmp` if the extension is not already present, so outbound network access is required.

## Prerequisites

- Python 3.12 and Docker for local builds.
- AWS SAM CLI and configured AWS credentials.
- An AWS region supporting Lambda ARM64, Bedrock Titan Text Embeddings V2, and Lambda Function URLs.
- Bedrock model access enabled for `amazon.titan-embed-text-v2:0`.
- A TMDB v4 read access token or v3 API key.
- A random master API key containing at least 32 bytes.

## Build and deploy

Follow the [step-by-step AWS deployment guide](docs/DEPLOYMENT.md) for service setup, exact parameters, outputs, JWT creation, crawling, compaction, rotation, troubleshooting, and cleanup.

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
sam build --use-container
sam deploy --guided
```

Enter either `TMDBApiReadAccessToken` or `TMDBApiKey` when prompted, and answer **no** when SAM asks whether to save arguments to `samconfig.toml`, so deployment secrets are not written to the tracked file. After deployment, set `MASTER_API_KEY` directly in the Query Lambda's environment as shown in the deployment guide, and reapply it after every stack update because the template intentionally does not manage that variable. The master key is not a stack parameter and is not stored by the application or in CloudFormation; neither are JWTs or token hashes. The stack outputs the bucket, state machine ARN, compactor and query function names, and query URL.

The query URL defaults to `AuthType: NONE`, which controls network access only; application bearer authentication is still required. Set `QueryAuthType=AWS_IAM` to add AWS IAM authorization as another layer. S3 remains fully private in either mode.

## Start and stop crawling

Start the continuous sequential workflow with an explicit delay:

```bash
aws stepfunctions start-execution \
  --state-machine-arn "$STATE_MACHINE_ARN" \
  --input '{"delay_sec":120}'
```

Each crawler result supplies the next `delay_sec`; `DEFAULT_DELAY_SEC` is used when the input omits it. The workflow waits after the preceding invocation finishes, and the crawler also has `ReservedConcurrentExecutions: 1`, so two crawl invocations cannot overlap. Transient task errors are retried; after the retries are exhausted, the workflow waits for the input delay or `DefaultDelaySec` before continuing.

The workflow is intentionally continuous. Stop it when it is not needed, especially for persistent configuration errors:

```bash
aws stepfunctions stop-execution \
  --execution-arn "$EXECUTION_ARN" \
  --cause "Manual cost control"
```

## Authentication and JWTs

Tokens are stateless HS256 JWTs signed with `MASTER_API_KEY`. The validator hardcodes `HS256` and verifies the signature, issuer, audience, role, actions, token ID, issue time, and expiry. No admin/read token records or hashes are stored.

| Credential | Included actions | Can mint admin/read JWTs | Renew itself |
|---|---|---:|---:|
| `MASTER_API_KEY` environment variable | `admin` only; no search, info, or renew | Yes | No |
| Admin JWT | `admin`, `info`, `search`, `renew` | Yes | Yes |
| Read JWT | `info`, `search`, `renew` | No | Yes |

The `search` action allows hybrid/text/vector queries at `GET /`. The `info` action allows `GET /movie/{tmdb_id}` and `GET /tv/{tmdb_id}`. The `admin` action allows `POST /admin/tokens`; `renew` allows `POST /auth/renew`.

### Endpoint summary

| Method and path | Credential and action | Request | Success response |
|---|---|---|---|
| `GET /` | Admin/read JWT with `search` | Query parameters below | `200` with `count` and `results` |
| `GET /movie/{tmdb_id}` | Admin/read JWT with `info` | Optional `lang` | `200` with one movie detail |
| `GET /tv/{tmdb_id}` | Admin/read JWT with `info` | Optional `lang` | `200` with one TV detail |
| `GET /movie/{tmdb_id}/torrents` | Admin/read JWT with `info` | No query parameters | `200` with movie identity, `count`, and `torrents` |
| `GET /tv/{tmdb_id}/torrents` | Admin/read JWT with `info` | No query parameters | `200` with the show-level torrent collection |
| `GET /tv/{tmdb_id}/seasons` | Admin/read JWT with `info` | No query parameters | `200` with discovered seasons |
| `GET /tv/{tmdb_id}/seasons/{season}` | Admin/read JWT with `info` | No query parameters | `200` with one season summary |
| `GET /tv/{tmdb_id}/seasons/{season}/episodes` | Admin/read JWT with `info` | No query parameters | `200` with discovered episodes |
| `GET /tv/{tmdb_id}/seasons/{season}/episodes/{episode}` | Admin/read JWT with `info` | No query parameters | `200` with one episode summary |
| `GET /tv/{tmdb_id}/seasons/{season}/episodes/{episode}/torrents` | Admin/read JWT with `info` | Optional `limit` and `offset` | `200` with one page of exact-episode torrents |
| `POST /admin/tokens` | `MASTER_API_KEY` or admin JWT with `admin` | JSON `role` and optional `ttl_sec` | `201` with a new JWT and its claims |
| `POST /auth/renew` | Admin/read JWT with `renew` | Optional JSON `ttl_sec` | `200` with a replacement JWT and its claims |
| `OPTIONS` on any path | None | CORS preflight | `204` with an empty body |

All non-OPTIONS routes require `Authorization: Bearer <credential>`. Unknown paths return `404`; known paths with the wrong method return `405`.

The default lifetime is 900 seconds. The stack's maximum lifetime is 3600 seconds by default and can be set to any integer from 900 through 3600. `ttl_sec` can be set to any shorter positive integer within that bound when creating or renewing a token.

Create a read token with the master key (the Function URL output includes a trailing slash):

```bash
curl --request POST "${QUERY_URL}admin/tokens" \
  --header "Authorization: Bearer $MASTER_API_KEY" \
  --header "Content-Type: application/json" \
  --data '{"role":"read","ttl_sec":900}'
```

Save the returned `token` securely as `READ_TOKEN`. An admin JWT can call the same endpoint with either `admin` or `read` as the role; a read JWT receives `403`.

`POST /admin/tokens` requires a JSON object with `role` (`admin` or `read`) and accepts optional `ttl_sec`. The `201` response contains `token`, `token_id` (`jti`), `role`, `actions`, `issued_at`, `expires_at`, and `ttl_sec`. The service does not store the JWT. Request bodies are limited to 4096 bytes; malformed JSON, unknown fields, invalid roles, and out-of-range TTLs return `400`.

Renew a token before it expires:

```bash
curl --request POST "${QUERY_URL}auth/renew" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --header "Content-Type: application/json" \
  --data '{"ttl_sec":900}'
```

Renewal accepts an empty JSON object or one containing only `ttl_sec`. Its `200` response has the same fields as token creation and preserves the original role/actions while issuing a new `jti`, `iat`, and `exp`. Renewal returns a **new JWT**. Because the service is stateless, the old JWT remains valid until its original `exp`; renewal does not revoke it. There is no revocation database. Changing `MASTER_API_KEY` invalidates existing JWTs after the Lambda configuration update rolls out and previous warm execution environments have drained; it is the emergency revocation mechanism, not an instantaneous distributed revocation list.

## Query

```bash
curl --get "$QUERY_URL" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --data-urlencode "q=Breaking Bad" \
  --data-urlencode "season=2" \
  --data-urlencode "episode=10" \
  --data-urlencode "lang=fr"

curl --get "$QUERY_URL" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --data-urlencode "q=space worms desert" \
  --data-urlencode "mode=vector" \
  --data-urlencode "lang=en"
```

### Movie and TV detail by TMDB ID

Use `GET /movie/{tmdb_id}` or `GET /tv/{tmdb_id}` with an admin/read JWT. Both routes accept only the optional `lang` query parameter and return localized title/description and media metadata without torrent objects, search scores, or the embedding vector.

```bash
curl --fail-with-body --get "${QUERY_URL}movie/693134" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --data-urlencode "lang=fr"

curl --fail-with-body "${QUERY_URL}tv/1396" \
  --header "Authorization: Bearer $READ_TOKEN"
```

A positive numeric TMDB ID is required. Unknown IDs return `404`, malformed IDs or unsupported parameters return `400`, and non-GET methods return `405`.

### TV season and episode hierarchy

TV hierarchy routes are derived **only from discovered torrents**. They do not provide a complete TMDB episode guide: seasons and episodes with no discovered torrents are absent, except that an existing show with no torrents returns an empty `seasons` list. Torrents with a null season are excluded entirely. Season packs with a null episode contribute only to season-level `torrent_count`; they do not create episodes or appear in episode routes. Series packs with both values null are excluded.

- `GET /tv/{tmdb_id}/seasons` returns `count` and `seasons`. Each season contains `season`, `episode_count` (distinct non-null episodes), and `torrent_count` (including season packs).
- `GET /tv/{tmdb_id}/seasons/{season}` returns one season with the same fields plus the show identity.
- `GET /tv/{tmdb_id}/seasons/{season}/episodes` returns `count` and `episodes`. Each episode contains `episode` and its exact-episode `torrent_count`.
- `GET /tv/{tmdb_id}/seasons/{season}/episodes/{episode}` returns the show identity, `season`, `episode`, and `torrent_count`, without a `torrents` array.

```bash
curl --fail-with-body "${QUERY_URL}tv/1396/seasons" \
  --header "Authorization: Bearer $READ_TOKEN"

curl --fail-with-body "${QUERY_URL}tv/1396/seasons/2/episodes" \
  --header "Authorization: Bearer $READ_TOKEN"

curl --fail-with-body "${QUERY_URL}tv/1396/seasons/2/episodes/10" \
  --header "Authorization: Bearer $READ_TOKEN"
```

These routes require `info` and accept no query parameters. Unknown shows, seasons, or episodes return `404`; invalid numbers return `400`.

### Torrent collections

Movie and show-level collections are available through `GET /movie/{tmdb_id}/torrents` and `GET /tv/{tmdb_id}/torrents`. They accept no query parameters and return up to 100 objects with `media_key`, `media_type`, `tmdb_id`, `imdb_id`, `count`, and `torrents`. The show-level TV collection includes episode torrents, season packs, and series packs.

```bash
curl --fail-with-body "${QUERY_URL}movie/693134/torrents" \
  --header "Authorization: Bearer $READ_TOKEN"

curl --fail-with-body "${QUERY_URL}tv/1396/torrents" \
  --header "Authorization: Bearer $READ_TOKEN"
```

Exact-episode torrents use `GET /tv/{tmdb_id}/seasons/{season}/episodes/{episode}/torrents`. Season and series packs are excluded. Pagination is available through `limit` (1–100, default 100) and `offset` (0–2,147,483,647, default 0):

```bash
curl --fail-with-body --get "${QUERY_URL}tv/1396/seasons/2/episodes/10/torrents" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --data-urlencode "limit=100" \
  --data-urlencode "offset=0"
```

The response contains the show identity, `season`, `episode`, `total` (all exact-episode torrents before pagination), `count` (objects in this page), `offset`, and `torrents`. An offset beyond the total returns an empty page when the episode exists. Torrent objects contain `infohash`, `name`, `season`, `episode`, `quality`, `size_bytes`, and `created_at`.

### Search parameters

| Parameter | Values | Default |
|---|---|---|
| `q` | Title, description, or raw torrent text; maximum 200 characters | empty |
| `mode` | `text`, `vector`, `hybrid`; `vector` requires non-empty `q` | `hybrid` |
| `lang` | ISO 639-1 language | `en` |
| `imdb_id` | Exact IMDb ID (secondary metadata) | none |
| `tmdb_id` | Exact numeric TMDB ID | none |
| `type` | `movie`, `tv` | none |
| `actor`, `director`, `franchise` | Substring or fuzzy match | none |
| `genre` | Genre substring | none |
| `season` | Integer from 0 through 1000 | none |
| `episode` | Integer from 0 through 10000 | none |
| `sort_by` | `relevance`, `popularity`, `rating`, `recent` | `relevance` |
| `min_rating` | Number from 0 through 10 | none |
| `min_votes` | Integer from 0 through 2,000,000,000 | none |
| `limit` | Result count, 1–100 | `20` |

A season/episode query returns matching single episodes and full-season packs. Vector and hybrid modes embed non-empty queries through Bedrock. Text matching covers localized titles, descriptions, and nested torrent names. Results combine the compacted catalog and current raw batches so newly crawled torrents do not wait for compaction.

### Response schemas

`GET /` returns `{"count": <number>, "results": [...]}`. Each result contains `media_key`, `media_type`, `tmdb_id`, `imdb_id`, localized `title` and `description`, `lang`, `actors`, `director`, `genres`, `franchise`, `popularity`, `vote_average`, `vote_count`, `release_date`, `base_score`, `score`, and `relevance`. Torrent objects are not included.

Movie/TV detail responses contain the same media fields and localized `title`/`description`, but omit `base_score`, `score`, `relevance`, and `torrents`. The separate torrents subresources return at most 100 objects containing `infohash`, `name`, `season`, `episode`, `quality`, `size_bytes`, and `created_at`. Embedding vectors are never returned.

### API errors

| Status | Meaning |
|---|---|
| `400` | Invalid query parameter, TMDB ID, JSON body, role, TTL, or unsupported field |
| `401` | Missing, malformed, tampered, or expired bearer credential; responses include `WWW-Authenticate: Bearer` |
| `403` | Credential is valid but lacks the required `admin`, `info`, `search`, or `renew` action |
| `404` | Unknown route or no media matches the requested type and TMDB ID |
| `405` | Known route called with an unsupported method |
| `500` | Unexpected search or request failure |
| `502` | Bedrock embedding provider unavailable for a vector/hybrid query |
| `503` | `MASTER_API_KEY` is missing or the authentication environment is invalid |

Run compaction manually when needed:

```bash
aws lambda invoke \
  --function-name "$COMPACTOR_FUNCTION_NAME" \
  --cli-binary-format raw-in-base64-out \
  --payload '{}' /tmp/compactor-result.json
```

## Configuration

| Environment variable | Purpose | Default |
|---|---|---|
| `BUCKET` | S3 bucket name | CloudFormation bucket |
| `MASTER_API_KEY` | HS256 master secret read from the Lambda environment | required; no application storage |
| `TOKEN_TTL_SEC` | Default JWT lifetime | `900` |
| `TOKEN_MAX_TTL_SEC` | Maximum JWT lifetime; template accepts integers 900–3600 | `3600` |
| `TOKEN_ISSUER` | Required JWT `iss` claim | `cheaptracker` |
| `TOKEN_AUDIENCE` | Required JWT `aud` claim | `cheaptracker-api` |
| `DEFAULT_DELAY_SEC` | Delay when the workflow input omits one | `120` |
| `CRAWL_DURATION_SEC` | Active DHT walk duration per invocation | `90` |
| `TARGET_LANGS` | Comma-separated TMDB languages | `en,fr,es,de` |
| `TMDB_API_READ_ACCESS_TOKEN` | TMDB v4 bearer token | empty |
| `TMDB_API_KEY` | TMDB v3 API key | empty |
| `TMDB_APPEND_TO_RESPONSE` | Optional override for raw TMDB detail appendages | Broad movie/TV defaults including images |
| `BEDROCK_MODEL_ID` | Embedding model | `amazon.titan-embed-text-v2:0` |

## Local verification

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

Tests use local Parquet/DuckDB files, mocked protocol peers, and mocked AWS services. They do not require AWS credentials, TMDB access, Bedrock access, or a live DHT crawl. `sam build --use-container` additionally verifies Lambda packaging; actual AWS provisioning and live network acceptance tests require a deployment.

An opt-in integration test runs the real DuckDB `httpfs` S3 path against a loopback-only Moto server. Install the extension once, then enable that test:

```bash
export DUCKDB_EXTENSION_DIRECTORY=/tmp/cheaptracker-duckdb-extensions
python -c "import duckdb, os; con = duckdb.connect(config={'extension_directory': os.environ['DUCKDB_EXTENSION_DIRECTORY']}); con.execute('INSTALL httpfs'); con.execute('LOAD httpfs')"
RUN_S3_INTEGRATION=1 pytest tests/test_s3_integration.py
```

The extension installation downloads from DuckDB; the test itself uses only `127.0.0.1` and fake credentials. Without `RUN_S3_INTEGRATION=1`, the default suite remains network-independent and skips this test.

The query image installs DuckDB's `httpfs` extension during the image build and makes it available under runtime `HOME=/tmp`, avoiding extension downloads during cold starts.

## Cost and security guardrails

The architecture removes always-on compute, but **less than $1/month is not guaranteed**. Step Functions Standard transitions, continuous crawling, Lambda duration/memory, S3 requests/storage, logs, public query traffic, and Bedrock invocations all affect cost. Configure an AWS Budgets alert and stop the state machine when idle. Use `QueryAuthType=AWS_IAM` as an additional layer for private deployments; application JWT authentication is required in either mode.

The crawler is limited to one reserved concurrent execution. Compactor and query functions receive 1769 MB (one full vCPU), while the crawler receives 512 MB. IAM policies are scoped to the created bucket, required prefixes, and the Titan model ARN. The master key comes only from the Lambda environment, JWTs are stateless, and no credentials are stored in source control. Protect admin JWTs carefully: they can mint more admin tokens, and stateless renewal does not revoke the old token.
