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
          Query Lambda Function URL + DuckDB + Bedrock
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
query/                                Hybrid search handler and ARM64 container
tests/                                Local schema, protocol, compaction, and search tests
```

## Data layout

- `raw/YYYY/MM/DD/{timestamp}.parquet`: immutable output from one crawler invocation.
- `media/catalog.parquet`: compacted master catalog, sorted by `imdb_id` and `media_key`.
- `cache/tmdb/{media_type}_{tmdb_id}.json`: cached TMDB detail responses.

Each catalog row represents one `movie:{tmdb_id}` or `tv:{tmdb_id}`. Localized titles and descriptions are maps, and all discovered torrents are nested in a `torrents` array. Torrent entries contain the lowercase SHA-1 infohash, raw name, optional season/episode, quality, byte size, and creation timestamp. Vectors have 256 `float32` dimensions when available; an isolated embedding failure leaves a null vector so the item remains text-searchable instead of aborting the whole batch. See `shared/schema.py` for the canonical Arrow schema.

Raw batches expire after three days and the TMDB cache after 30 days as a cost guardrail. The compactor deletes only the raw objects included in a successful, verified catalog write. It has 2048 MB of temporary storage for staging large catalogs; its first S3 cold start installs `httpfs` into `/tmp` if the extension is not already present, so outbound network access is required.

## Prerequisites

- Python 3.12 and Docker for local builds.
- AWS SAM CLI and configured AWS credentials.
- An AWS region supporting Lambda ARM64, Bedrock Titan Text Embeddings V2, and Lambda Function URLs.
- Bedrock model access enabled for `amazon.titan-embed-text-v2:0`.
- A TMDB v4 read access token or v3 API key.

## Build and deploy

```bash
sam build --use-container
sam deploy --guided
```

Enter either `TMDBApiReadAccessToken` or `TMDBApiKey` when prompted. The default region can be selected during guided deployment. The stack outputs the bucket, state machine ARN, compactor function name, and query URL.

The query URL defaults to `AuthType: NONE` to match the anonymous API requirement. For a non-public deployment, set `QueryAuthType=AWS_IAM` during deployment. S3 remains fully private in either mode.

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

## Query

```bash
curl --get "$QUERY_URL" \
  --data-urlencode "q=Breaking Bad" \
  --data-urlencode "season=2" \
  --data-urlencode "episode=10" \
  --data-urlencode "lang=fr"

curl --get "$QUERY_URL" \
  --data-urlencode "q=space worms desert" \
  --data-urlencode "mode=vector" \
  --data-urlencode "lang=en"
```

Supported parameters:

| Parameter | Values | Default |
|---|---|---|
| `q` | Title, description, or raw torrent text | empty |
| `mode` | `text`, `vector`, `hybrid` | `hybrid` |
| `lang` | ISO 639-1 language | `en` |
| `imdb_id` | Exact IMDb ID | none |
| `type` | `movie`, `tv` | none |
| `actor`, `director`, `franchise` | Substring or fuzzy match | none |
| `genre` | Genre substring | none |
| `season`, `episode` | Integer nested-torrent filters | none |
| `sort_by` | `relevance`, `popularity`, `rating`, `recent` | `relevance` |
| `min_rating`, `min_votes` | Numeric quality thresholds | none |
| `limit` | Result count, 1–100 | `20` |

A season/episode query returns matching single episodes and full-season packs. Vector and hybrid modes embed non-empty queries through Bedrock. Text matching covers localized titles, descriptions, and nested torrent names. Results combine the compacted catalog and current raw batches so newly discovered torrents do not wait for compaction.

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
| `DEFAULT_DELAY_SEC` | Delay when the workflow input omits one | `120` |
| `CRAWL_DURATION_SEC` | Active DHT walk duration per invocation | `90` |
| `TARGET_LANGS` | Comma-separated TMDB languages | `en,fr,es,de` |
| `TMDB_API_READ_ACCESS_TOKEN` | TMDB v4 bearer token | empty |
| `TMDB_API_KEY` | TMDB v3 API key | empty |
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

The architecture removes always-on compute, but **less than $1/month is not guaranteed**. Step Functions Standard transitions, continuous crawling, Lambda duration/memory, S3 requests/storage, logs, public query traffic, and Bedrock invocations all affect cost. Configure an AWS Budgets alert, stop the state machine when idle, and restrict the Function URL with `QueryAuthType=AWS_IAM` for anything beyond a public demonstration.

The crawler is limited to one reserved concurrent execution. Compactor and query functions receive 1769 MB (one full vCPU), while the crawler receives 512 MB. IAM policies are scoped to the created bucket, required prefixes, and the Titan model ARN. No credentials are stored in source control.
