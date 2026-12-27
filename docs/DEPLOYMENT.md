# AWS deployment guide

This guide deploys the current project to a single AWS region using AWS SAM. The examples use `us-east-1`, `cheaptracker` as the stack name, and a Function URL with application JWT authentication. No resources are created by reading this guide.

## 1. Confirm service availability and account access

1. Sign in to an AWS account where you can create CloudFormation stacks, IAM roles, Lambda functions, S3 buckets, ECR repositories, Step Functions state machines, and EventBridge rules.
2. Choose a region that currently supports:
   - Lambda functions on ARM64 and Lambda Function URLs.
   - Amazon Bedrock with `amazon.titan-embed-text-v2:0`.
   - Step Functions Standard workflows and EventBridge schedules.
   `us-east-1` is used in these examples; verify current regional availability before choosing another region.
3. In the Bedrock console, open **Model access**, request access to **Titan Text Embeddings V2**, and wait until its status is **Granted**. See [Manage model access](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html).
4. Create a TMDB v4 read access token or v3 API key in your TMDB account. Keep it in a password manager.
5. Configure AWS credentials without committing them to the repository:

```bash
aws configure sso
aws sts get-caller-identity
export AWS_DEFAULT_REGION=us-east-1
```

If you already use a named profile, also run `export AWS_PROFILE=your-profile`. The deployer needs permission for every resource type in `template.yaml`, including IAM role creation. The functions' runtime policies are created separately and scoped by the template.

## 2. Install the build tools

Install [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html), Docker, Python 3.12, and optionally `jq` for the response examples.

```bash
sam --version
docker info
python3.12 --version
aws --version
```

Docker must be running. `sam build --use-container` uses container build images so the ZIP functions and the query image receive ARM64-compatible dependencies even when your workstation is x86_64.

## 3. Check out the code

For the current draft PR:

```bash
gh repo clone afoucret/cheaptracker
cd cheaptracker
gh pr checkout 1 --repo afoucret/cheaptracker
```

After the PR is merged, use the default branch instead:

```bash
gh repo clone afoucret/cheaptracker
cd cheaptracker
git checkout main
```

## 4. Generate the master key

Run this locally and store the output in a password manager:

```bash
python3.12 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Do not write the value into source files or commit it. Keep it available for step 7, where you will set it directly in the Query Lambda's `MASTER_API_KEY` environment variable. It is deliberately not a SAM or CloudFormation parameter. No JWTs, token hashes, or revocation records are stored.

Changing the master key invalidates existing JWTs after the Lambda configuration update rolls out and old warm execution environments have drained.

## 5. Build and deploy

From the repository root:

```bash
sam build --use-container
sam deploy --guided
```

Use these guided values:

| Setting | Value |
|---|---|
| Stack name | `cheaptracker` |
| AWS Region | `us-east-1`, or your chosen supported region |
| `TMDBApiReadAccessToken` | Your TMDB v4 token, or leave empty when using a v3 key |
| `TMDBApiKey` | Your TMDB v3 key, or leave empty when using a v4 token |
| `TokenMaxTtlSec` | `3600`, or any integer from 900 through 3600 |
| `DefaultDelaySec` | `120` |
| `CrawlDurationSec` | `90` |
| `TargetLangs` | `en,fr,es,de` |
| `CompactorSchedule` | `rate(1 day)` |
| `QueryAuthType` | `NONE` for the JWT-only examples below; `AWS_IAM` to also require SigV4 |
| `QueryCorsOrigin` | `*`, or your exact web origin for a browser deployment |
| Confirm changes before deploy | `y` |
| Allow SAM CLI IAM role creation | `y` |
| Save arguments to SAM configuration file | `n`; this keeps TMDB secrets and other parameters out of the tracked `samconfig.toml` |

The default JWT lifetime is fixed at 900 seconds by the template. `TokenMaxTtlSec` must be an integer from 900 through 3600, which guarantees a valid default/maximum pair and rejects fractional values at deployment time. `QueryAuthType=NONE` does **not** make search anonymous: a valid admin/read JWT is still required. With `QueryAuthType=AWS_IAM`, requests must also be signed with AWS SigV4, so the simple `curl` examples below will not be sufficient.

Review `samconfig.toml` after guided deployment. The tracked file contains no credentials; do not commit any local version that contains parameter secrets.

## 6. Read the stack outputs

```bash
export QUERY_URL=$(aws cloudformation describe-stacks \
  --stack-name cheaptracker \
  --query "Stacks[0].Outputs[?OutputKey=='QueryFunctionUrl'].OutputValue" \
  --output text)
export QUERY_FUNCTION_NAME=$(aws cloudformation describe-stacks \
  --stack-name cheaptracker \
  --query "Stacks[0].Outputs[?OutputKey=='QueryFunctionName'].OutputValue" \
  --output text)
export STATE_MACHINE_ARN=$(aws cloudformation describe-stacks \
  --stack-name cheaptracker \
  --query "Stacks[0].Outputs[?OutputKey=='SequentialCrawlLoopArn'].OutputValue" \
  --output text)
export COMPACTOR_FUNCTION_NAME=$(aws cloudformation describe-stacks \
  --stack-name cheaptracker \
  --query "Stacks[0].Outputs[?OutputKey=='CompactorFunctionName'].OutputValue" \
  --output text)
export BUCKET=$(aws cloudformation describe-stacks \
  --stack-name cheaptracker \
  --query "Stacks[0].Outputs[?OutputKey=='TorrentBucketName'].OutputValue" \
  --output text)

printf 'Query URL: %s\n' "$QUERY_URL"
```

The Query URL includes a trailing slash; the examples rely on that.

## 7. Set the master key in the Lambda environment

1. Open the [Lambda console](https://console.aws.amazon.com/lambda/home#/functions).
2. Select the region used for the stack and open the function named by `QUERY_FUNCTION_NAME`.
3. Choose **Configuration → Environment variables → Edit**.
4. Add `MASTER_API_KEY` with the random value generated in step 4, then save. Do not add it to `template.yaml`, `samconfig.toml`, or any other source file.
5. Confirm that `TOKEN_TTL_SEC` is `900` and `TOKEN_MAX_TTL_SEC` matches the stack parameter. The application returns `503 Authentication is not configured` until the master variable is set.
6. Repeat this step after every stack update: CloudFormation can reset manually managed environment variables because `MASTER_API_KEY` is intentionally absent from the template.

For CI/CD, inject the master key as a masked secret directly into this Lambda environment setting. Do not save it in SAM parameter overrides.

## 8. Create a read JWT

Set `MASTER_API_KEY` in your local shell only for this command, using your password-manager value. This local variable is separate from the Lambda environment variable.

```bash
curl --fail-with-body --request POST "${QUERY_URL}admin/tokens" \
  --header "Authorization: Bearer $MASTER_API_KEY" \
  --header "Content-Type: application/json" \
  --data '{"role":"read","ttl_sec":900}'
```

The response contains `token`, `token_id`, `role`, `actions`, `issued_at`, `expires_at`, and `ttl_sec`. A read JWT receives `info`, `search`, and `renew`; an admin JWT additionally receives `admin`. Save `token` securely. With `jq` installed:

```bash
export READ_TOKEN='paste-the-returned-token-here'
```

To create an admin JWT, use the same endpoint with `{"role":"admin","ttl_sec":900}`. An existing admin JWT can create either role. A read JWT cannot call this endpoint. The master key cannot use search, info, or renew actions; it only mints tokens.

## 9. Run a search

The catalog is empty until the crawler and compactor have produced data, so an empty result is expected initially.

```bash
curl --fail-with-body --get "$QUERY_URL" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --data-urlencode "q=Breaking Bad" \
  --data-urlencode "season=2" \
  --data-urlencode "episode=10" \
  --data-urlencode "lang=fr"
```

A semantic query uses Bedrock and therefore requires Titan model access:

```bash
curl --fail-with-body --get "$QUERY_URL" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --data-urlencode "q=space worms desert" \
  --data-urlencode "mode=vector" \
  --data-urlencode "lang=en"
```

Fetch one movie or TV detail by its numeric TMDB ID:

```bash
curl --fail-with-body --get "${QUERY_URL}movie/693134" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --data-urlencode "lang=fr"

curl --fail-with-body "${QUERY_URL}tv/1396" \
  --header "Authorization: Bearer $READ_TOKEN"
```

These routes return localized metadata without torrent objects. Unknown IDs return `404`; malformed IDs return `400`.

Fetch torrents separately from the movie/TV subresources:

```bash
curl --fail-with-body "${QUERY_URL}movie/693134/torrents" \
  --header "Authorization: Bearer $READ_TOKEN"

curl --fail-with-body "${QUERY_URL}tv/1396/torrents" \
  --header "Authorization: Bearer $READ_TOKEN"
```

Each show-level torrents response contains the media identity, `count`, and up to 100 torrent objects. Search and detail responses never include those objects.

List discovered TV seasons and episodes, then retrieve exact-episode torrents with pagination:

```bash
curl --fail-with-body "${QUERY_URL}tv/1396/seasons" \
  --header "Authorization: Bearer $READ_TOKEN"

curl --fail-with-body "${QUERY_URL}tv/1396/seasons/2/episodes" \
  --header "Authorization: Bearer $READ_TOKEN"

curl --fail-with-body --get "${QUERY_URL}tv/1396/seasons/2/episodes/10/torrents" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --data-urlencode "limit=100" \
  --data-urlencode "offset=0"
```

The hierarchy is derived only from discovered torrents, not the complete TMDB episode guide. Episode torrent responses include `total`, page `count`, `offset`, and `torrents`; increase `offset` by `limit` to retrieve subsequent pages. `limit` accepts 1–100 and `offset` accepts 0–2,147,483,647. Season and series packs are excluded from exact-episode results.

Renew before expiry. Renewal returns a new JWT with the same role; the old JWT remains valid until its original expiry because the service stores no revocation state.

```bash
curl --fail-with-body --request POST "${QUERY_URL}auth/renew" \
  --header "Authorization: Bearer $READ_TOKEN" \
  --header "Content-Type: application/json" \
  --data '{"ttl_sec":900}'
```

Replace `READ_TOKEN` with the newly returned token after renewal.

## 10. Start sequential crawling

This step is optional and starts a **continuous** workflow that incurs ongoing costs.

```bash
aws stepfunctions start-execution \
  --state-machine-arn "$STATE_MACHINE_ARN" \
  --input '{"delay_sec":120}'
```

Save the returned `executionArn`. Each crawler invocation finishes before the workflow waits and starts the next one. Lambda also reserves only one concurrent crawler execution.

Stop crawling with:

```bash
aws stepfunctions stop-execution \
  --execution-arn 'paste-the-execution-arn-here' \
  --cause "Manual cost control"
```

The crawler needs outbound UDP for DHT and outbound TCP for peer metadata. It also needs valid TMDB credentials and Bedrock Titan access. A random DHT walk can legitimately return no usable media in a short run.

Media is keyed canonically by `movie:{tmdb_id}` or `tv:{tmdb_id}`, and the compacted catalog is sorted by numeric TMDB ID. TMDB detail JSON is cached under `cache/tmdb/v2/{append_sha256}/{media_type}_{tmdb_id}.json` before field extraction, preserving images and other unused appendages. The appendage digest prevents stale or narrower cache entries from being reused. These are JSON image metadata and URLs, not binary image downloads. `TMDB_APPEND_TO_RESPONSE` can be set in the Crawler Lambda environment to override the default appendage list.

## 11. Compact the catalog

EventBridge invokes compaction once per day. To run it manually:

```bash
aws lambda invoke \
  --function-name "$COMPACTOR_FUNCTION_NAME" \
  --cli-binary-format raw-in-base64-out \
  --payload '{}' \
  /tmp/cheaptracker-compactor-result.json
cat /tmp/cheaptracker-compactor-result.json
aws s3 ls "s3://$BUCKET/media/catalog.parquet"
```

A `noop` result means there is no catalog or raw input yet. A `compacted` result includes media/raw counts. Raw objects are deleted only after the new catalog is written and verified. The compactor stages files in 2048 MB of `/tmp` storage and installs DuckDB `httpfs` into `/tmp` on its first S3 cold start if necessary.

## 12. Rotate the master key or change JWT lifetimes

Generate a new master key and repeat step 7 to replace `MASTER_API_KEY` directly in the Query Lambda environment. To change the maximum lifetime, redeploy with a new integer `TokenMaxTtlSec` from 900 through 3600; the default remains 900 seconds. Reapply `MASTER_API_KEY` after that redeployment if CloudFormation resets the manually managed environment.

A key change invalidates existing JWTs after the configuration update has rolled out and previous warm execution environments have drained. Lambda does not provide an instantaneous distributed revocation list, so allow old environments to drain when revocation is urgent.

## 13. Troubleshooting

| Symptom | Checks |
|---|---|
| `401 Invalid or expired token` | Confirm the full bearer value, token expiry, and master key. Mint a new token or renew before expiry. |
| `403 Admin role required` | Use the master key or an admin JWT at `POST /admin/tokens`; read JWTs cannot mint tokens. |
| `403 Search action required` | Use a read or admin JWT for `GET /`; the master key has no search action. |
| `403 Info action required` | Use a read or admin JWT for movie/TV detail routes; the master key has no info action. |
| `503 Authentication is not configured` | Complete step 7 and set `MASTER_API_KEY` in the Query Lambda environment. |
| `503 Authentication configuration is invalid` | Use a master key of at least 32 bytes and integer TTLs with `TOKEN_TTL_SEC <= TOKEN_MAX_TTL_SEC <= 3600`. |
| `400 ttl_sec must be...` | Request an integer lifetime from 1 through the configured maximum. |
| Bedrock `AccessDeniedException` | Enable Titan Text Embeddings V2 in Model access and verify the selected region. |
| Crawler returns zero records | Check TMDB credentials, Bedrock access, outbound UDP/TCP, and crawler logs; short random walks may find nothing. |
| Compactor cannot load `httpfs` | Verify outbound network access and available `/tmp` space. |
| SAM reports a concurrency limit | Check the account's Lambda concurrent-execution quota and unreserved concurrency. |
| Container build fails | Start Docker and rerun `sam build --use-container`; confirm public ECR access. |
| Function URL returns AWS `403` | If `QueryAuthType=AWS_IAM`, sign the request with SigV4 in addition to the bearer token. |
| Browser request fails CORS | Set `QueryCorsOrigin` to the exact origin and allow the `authorization` and `content-type` headers. |

Use CloudWatch Logs for the Query, Compactor, and Crawler functions. Do not paste environment variables, authorization headers, or JWTs into logs or support requests.

## 14. Control cost and remove the stack

1. Stop every continuous Step Functions execution using the command above.
2. Disable the nightly EventBridge compaction rule when it is not needed.
3. Configure an [AWS Budgets](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html) alert. Continuous crawling, Standard workflow transitions, public requests, logs, and Bedrock can exceed the target budget.
4. When finished, the following commands **permanently delete all catalog, raw, and cached data**:

```bash
aws s3 rm "s3://$BUCKET" --recursive
sam delete --stack-name cheaptracker
```

Check for retained S3 buckets, CloudWatch log groups, and ECR images in the console if your account requires separate cleanup.
