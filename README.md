# RAI Subscription Monitor

Weekly, read-only cost, idle-resource, and usage monitor for configurable Azure subscriptions, with a separate email and report set for each subscription.

## Production deployment

| Setting | Value |
|---|---|
| Hosting subscription | `OpenAI RAI Dev` (`c920e969-c175-44e3-a64b-d3009bafe279`) |
| Default scan subscriptions | Hosting subscription, `Kensho` (`f92fab0a-38b9-44ed-b800-2ed55fa1b9d9`), `Cognitive Services Anomaly Finder API` (`c830bb7a-83f5-45e3-81fc-3c2053e7d16f`), `RAI AI Integrity Dev` (`c09db252-0fb9-4669-bada-906e110ddd9b`) |
| Resource group | `rai-devsub-monitor-rg` |
| Region | East US 2 |
| ACA job | `rai-devsub-monitor-job` |
| Schedule | Mondays at 15:00 UTC (`0 15 * * 1`) |
| Managed identity | `raiglobaldev/raiuai` |
| Managed identity client ID | `309f79d6-3efe-447f-823e-eaf5ad13431c` |
| Recipients | `email_to` (reports) and `monitor_owners` (failure alerts) in `monitor-config.json` (default `coreairaifte@microsoft.com`) |
| Cost threshold | Per subscription: USD 0 (no minimum) for Kensho, Cognitive Services Anomaly Finder API and RAI AI Integrity Dev; otherwise more than USD 100 by default, over the previous 30 complete UTC days |
| Estimated platform cost | Approximately USD 6-10/month |

## Implementation

The implementation is a Python 3.12 container executed as an Azure Container Apps scheduled job. It uses `DefaultAzureCredential` with the attached user-assigned managed identity and performs this workflow:

For each configured subscription:

1. Query every page of Azure Cost Management for actual cost over the previous 30 complete UTC days, grouped by resource ID, resource type, and resource group.
2. Apply the subscription's `cost_threshold_usd`, falling back to `COST_THRESHOLD_USD` (default 100). A positive threshold keeps strictly greater costs. Zero disables the cost filter and also includes inventoried resources with no resource-attributed cost row.
3. Resolve Azure Monitor metric definitions for supported resource types.
4. Query required usage metrics over the same 30-day window.
5. Classify a resource as `Idle candidate` only when every required metric has valid data on all 30 days in every returned time series, and all observations are zero.
6. Enrich supported idle and unknown findings with the latest nonzero usage metric bucket over the previous 90 complete UTC days.
7. Inventory all resources and list 30-day usage metrics independently of cost. Search configured repositories for references to resource IDs and distinctive names; label matches as likely consumers.
8. Store complete JSON/CSV findings, usage CSV and the HTML review summary in the private `reports` Blob container.
9. Send a separate HTML email identifying the subscription and its effective dollar threshold. It opens with a **summary**: headline counts (subscription cost over the 30 days, idle resource groups, idle candidates and unknown resources with their 30-day cost, resources inventoried or subscriptions not scanned), **30-day trend charts**, key takeaways, any subscriptions that could not be scanned, the **idle resource groups** for the last complete UTC day, the top 10 idle candidates by cost and next steps. The detailed tables follow as an **appendix**: all resource groups, `Idle candidate` and `Unknown` cost sections, usage/transactions for all inventoried resources, and how to read the report. `Active` rows are omitted from the cost sections, not from usage. The likely-consumer column shows only repository matches and is omitted entirely when no resource has a match; search status and errors stay in the JSON/CSV artifacts. The HTML uses inline styles and table layout so it renders in Outlook.

   A resource group is `Idle: 0 calls` when at least one of its resources has a usage metric with complete telemetry for that day, all such resources observed zero, and none observed activity. Resources without a usage metric or with missing telemetry for the day are counted as `No usage evidence` and do not block idle status. Any nonzero bucket that day makes the group `Active`. The summary covers every inventoried resource regardless of cost, requires usage to be enabled, and is also written as `resourceGroups` in report JSON; usage CSV records each metric's `last_day_covered`.
   Each subscription's report covers only that subscription. A subscription that could not be scanned gets its own **"not scanned" notice**, sent only to that subscription's recipients (subject `RAI cost monitor [<name> / <id>]: not scanned (<reason>)`), with the ARM error code/message and the action needed; it never appears in other subscriptions' reports. The notice has its own delivery-ledger record (`<subscription-id>-not-scanned`), so ACA retries do not resend it. Configuration gaps (below) are notified at once. A `Failed` subscription makes the execution fail, so ACA retries it (`JOB_RETRY_LIMIT`, deployed equal to the job's `replicaRetryLimit` of 2); its notice is deferred to the last attempt and is never sent if a retry scans it successfully. Attempts are counted in the ledger (`deliveries/<execution>/attempts.json`); when the count is unavailable the attempt is treated as the last, so a notice is never lost. Configuration gaps are logged as skipped and do not fail the execution, so ACA does not retry the whole job every week: a 401/403 (job identity lacks Reader or Cost Management Reader) is `Skipped: no permission`; a deleted, disabled or out-of-tenant subscription (`SubscriptionNotFound`, `InvalidSubscriptionId`, `ReadOnlyDisabledSubscription`, `SubscriptionDisabled`) is `Skipped: subscription unavailable`; and a Cost Management 400/422 that rejects the subscription's offer type is `Skipped: Cost Management not supported`. Other errors still fail the execution. An unexpected internal error (a bug, for example a `TypeError`) is contained to the affected resource or subscription and logged with a traceback; the rest of the run still completes and reports.
10. Require a synchronous Logic App acknowledgement for this subscription/run, returned only after Outlook's send action succeeds.

### 30-day trend charts

The summary shows three daily bar charts for the report window, built from table cells (no images or scripts) so they render in Outlook. Hovering over a bar shows its date and value. The same series are in the report JSON under `trends`.

- **Daily cost (whole subscription):** actual cost per UTC day from a separate daily Cost Management query, including charges not tied to a resource, with the 30-day total (also shown as the *Subscription cost* tile), the daily average and the change of the last 7 days against the 7 before. The most recent days can still be incomplete because of Cost Management latency. The query shares the cost cache (`-daily` suffix) and throttling budget; if it is throttled, the chart says so and the rest of the report is unaffected.
- **Resource groups** and **Resources:** the count at the end of each UTC day, for all resources (not only billed ones). Current resources and resource groups are dated by their ARM `createdTime`. Resources and groups deleted since the window started (up to the time of the run) are added back from successful Activity Log delete events, dated by their Activity Log create event when it is in the window, otherwise assumed to predate the window. An item deleted and later recreated under the same ID keeps its earlier lifetime. The created and deleted totals in each caption cover only the window, although an item deleted after the window ended still counts as existing on every day of it. Deleted IDs only count when their type is one seen in the inventory or the cost data, which excludes role assignments, deployments and similar. Resources removed only as part of a resource-group deletion may be missing from earlier days. These bars span the observed range rather than starting at zero, and each chart states its axis.

Reading the Activity Log takes about 5 to 9 minutes per subscription (three days are read in parallel; the API throttles beyond that). Reader is sufficient. Any failure leaves that chart marked unavailable with the reason and never blocks the report.

JSON and CSV retain all classifications for audit and troubleshooting. Unknown resources appear in email with the reason they could not be classified; they are review items, not deletion recommendations. Resource names link to Azure Portal. The scan excludes the incomplete current UTC day, and the report labels the end date as exclusive.

## Subscription and repository configuration

Edit `monitor-config.json` to configure the scan independently of the hosting subscription. The bundled configuration keeps the original subscription and adds the two new IDs above. The top-level `email_to` list is the default recipient list for every subscription report. The top-level `monitor_owners` list receives failed-run alerts (the Azure Monitor action group's `monitor-owner` receivers); when it is omitted, alerts go to the top-level `email_to` list. Each subscription entry can override the display name, its report recipients, and `cost_threshold_usd`:

```json
{
  "email_to": [
    "coreairaifte@microsoft.com",
    "another-alias@microsoft.com"
  ],
  "monitor_owners": [
    "coreairaifte@microsoft.com",
    "oncall-alias@microsoft.com"
  ],
  "subscriptions": [
    {
      "id": "c920e969-c175-44e3-a64b-d3009bafe279",
      "name": "OpenAI RAI Dev",
      "email_to": ["coreairaifte@microsoft.com", "dev-owners@microsoft.com"]
    },
    { "id": "f92fab0a-38b9-44ed-b800-2ed55fa1b9d9", "cost_threshold_usd": 0 },
    { "id": "c830bb7a-83f5-45e3-81fc-3c2053e7d16f", "cost_threshold_usd": 0 },
    { "id": "c09db252-0fb9-4669-bada-906e110ddd9b", "cost_threshold_usd": 0 }
  ],
  "repositories": [
    "https://dev.azure.com/msazure/Cognitive%20Services/_git/Service-ContentModerator-vnext",
    "https://dev.azure.com/msazure/Cognitive%20Services/_git/Service-RAI-ContentFiltering",
    "https://dev.azure.com/msazure/Cognitive%20Services/_git/RAI-Service-Ops-Platform"
  ],
  "usage_enabled": true
}
```

`cost_threshold_usd` is an optional finite, nonnegative JSON number, not a transaction-count threshold. When omitted, it inherits `COST_THRESHOLD_USD` (default 100). A positive threshold preserves the existing strictly-greater-than comparison; `0` disables cost filtering, including resources with no billed cost row in the inventory. Such resources are displayed as USD 0; this is not proof that they are free, because cost attribution and billing can lag. Thresholds do not change the required 30-day usage evidence. The effective value is recorded as `costThresholdUsd` in report JSON and stated in HTML/email.

Each `email_to` (top-level or per subscription) and `monitor_owners` accepts an array of addresses or a single string; a string may separate several addresses with `;` or `,`. Addresses are trimmed and deduplicated case-insensitively, and invalid or empty entries fail validation. A subscription's own `email_to` replaces (does not add to) the top-level list. Recipient precedence is subscription `email_to`, then top-level `email_to`, then the `EMAIL_TO` environment variable (which also accepts `;`/`,`-separated lists). Omitted names use the subscription ID. A `repositories` list of `[]` disables repository searches without disabling usage collection. `usage_enabled: false` disables the additional usage export and repository searches; with a zero threshold, inventory and idle-metric checks still run to include resources without cost rows.

Repository URLs accept both `https://dev.azure.com/{organization}/{project}/_git/{repository}` and the legacy `https://{organization}.visualstudio.com/{project}/_git/{repository}` form. Search requests and report links use the canonical `dev.azure.com` form; equivalent URLs are searched only once. Credentials, query strings, fragments, and arbitrary hosts are rejected.

Runtime configuration precedence is `SCAN_CONFIG_JSON`, then a file selected by `MONITOR_CONFIG_PATH`, then legacy `SUBSCRIPTION_ID`, then the bundled configuration. Explicit invalid configuration fails rather than falling back to another source. Legacy `SUBSCRIPTION_ID` mode retains the original single-subscription cost report without the additional usage pass.

Deployment reads `-ScanConfigPath` (default: the bundled file) and places its JSON into the job's `SCAN_CONFIG_JSON` environment variable. The deployment's `-SubscriptionId` parameter remains the **hosting** subscription; it does not change the scan list. Names, recipients and scan scope are not secrets; never put tokens in the configuration.

### Usage, transactions, and likely request sources

`list_usage` inventories every page of ARM resources in a subscription, not just resources above the cost threshold. Supported resource types reuse the usage signals listed below, with observed sums, aggregation, bucket interval, and daily coverage **per metric**. Unsupported resources, missing metrics and query failures are explicitly unavailable; incomplete coverage is partial, never inferred zero. The subscription resource inventory is not a discovery mechanism for every provider-specific child resource or external service.

`Unavailable` (the `status` value in JSON/CSV) now distinguishes unsupported resource types, required metrics not exposed (listing expected and available names), missing/null numeric buckets, and query failures. Each such usage row also carries an `unavailable_reason` code, and the email shows a reader-facing label instead of "Unavailable": **Not tracked** (`not_tracked`: no usage metric is defined for the resource type, e.g. NICs, identities), **Metrics not published** (`metrics_not_published`), **No data reported** (`no_data`), **Resource not found** (`resource_not_found`, HTTP 404), **No permission** (`access_denied`, 401/403), **Throttled** (`throttled`, 429) and **Query failed** (`query_failed`). The usage summary counts them as "Not measured: N (…by reason)". In the cost tables, Last observed activity likewise reads `Not tracked (no usage metric for this resource type)`, `Unknown: telemetry incomplete`, `Unknown: required metrics not published` or `Unknown: metrics query failed`. Evidence includes the UTC window, coverage, aggregation/time grain where available, HTTP status, ARM error code/message and next steps for permissions, deleted/moved resources, throttling or provider issues. Per-metric API errors are preserved. A 404 on an old cost row can mean the resource no longer exists, not that it is currently idle. `Partial` means some usable telemetry exists but complete coverage is missing. These explanations appear in HTML, JSON and usage CSV. Repository-search failures are a separate availability issue.

The usage summary counts full-coverage zero observations separately from idle candidates. A resource with complete zero activity can still be `Unknown` if its type has only an activity-history rule, not a validated idle rule. Removing the cost filter does not promote missing or unsupported telemetry to idle. With a zero threshold, classification reuses the inventory's current-window metric observations rather than querying them a second time.

There is deliberately no synthetic subscription-wide transaction total: requests, transactions, messages, bytes and CPU are different quantities. Sums of `Average` buckets (for example CPU or query rates) are workload/rate proxies, not transaction counts. This report does not change idle-classification safety.

Azure DevOps Code Search searches resource IDs and distinctive resource names only within the configured repositories. Reports include repository/file links, the matched term, errors, and a truncation flag. Matches are **likely consumers or deployment references, not verified request origins**; a deployment reference may not issue requests. No match does not prove a resource is unused. Indexed branches, generated settings, dynamically constructed endpoints, aliases and unindexed files can limit results. Actual caller identities, IP addresses, and request-by-request attribution require service-specific data-plane diagnostic logs; those are not queried by this implementation.

Repository search uses the Azure DevOps Entra token scope with the same credential as ARM. The identity must be onboarded to the Azure DevOps organization with a suitable access level and read/search permissions on each repository; Azure RBAC alone does not grant repository access. Alternatively, supply a short-lived, read-only **Code (Read)** PAT in the deployment process's `AZURE_DEVOPS_PAT` environment variable; deployment stores it as an ACA secret and injects a secret reference. It is never put in JSON configuration or an image. An update without this variable uses Entra authentication again. Repository errors are reported as unavailable/partial attribution rather than fabricated consumers and do not turn missing usage into zero. A repository returning 401/403 is logged once as `Repository search skipped ... no permission` and not searched again in the run. Azure DevOps returns the undocumented `infoCode 15` with `count: 0` for queries that have no matches (verified against `msazure` code search); that response is treated as **No matches**, not as an error.

Repository search runs only for resources that cost more than USD 250 in the 30-day window **and** whose usage is high: a nonzero observed sum in the top 25% of at least one usage metric among resources of the same type in that subscription (ties included). Resources without usable metrics are never "high". Other resources keep their usage rows and get a `Not searched` repository status explaining the filter; that status does not mean there are no consumers. The cost figure comes from the same Cost Management query as the idle scan, so the filter adds no extra cost API calls. The values are `REPOSITORY_SEARCH_MIN_COST_USD` and `REPOSITORY_SEARCH_USAGE_TOP_FRACTION` in `monitor.py`.

Search results are cached per repository/term, tokens are cached and refreshed through Azure Identity, and authentication failures are cached for the run. Each repository/term is limited to 50 matching files, three HTTP attempts per page, and a 60-second budget. Run-wide limits default to `REPOSITORY_SEARCH_MAX_REQUESTS=10000` HTTP attempts and `REPOSITORY_SEARCH_TIME_BUDGET_SECONDS=10800` (three hours) elapsed seconds starting with the first uncached search. Both settings accept positive integers. Exhaustion is reported as unavailable/incomplete attribution with a truncation flag, not as no consumers. Increase these budgets for large inventories; the elapsed-time budget includes time spent collecting intervening metrics and must stay within the six-hour job timeout.

For an authorized local run, `AZURE_TOKEN_CREDENTIALS=AzureCliCredential` selects the existing Azure CLI sign-in with the pinned Azure Identity version. Select the scan configuration explicitly, supply the existing storage/email workflow settings securely, and set the one-time recipient through `EMAIL_TO` (and any subscription recipient overrides). This does not grant the cloud job identity permissions or update the scheduled job. Never print or persist the signed workflow callback URL.

Use the [Azure resource inventory API](https://learn.microsoft.com/en-us/rest/api/resources/resources/list?view=rest-resources-2021-04-01) and [Azure DevOps Code Search API](https://learn.microsoft.com/en-us/rest/api/azure/devops/search/code-search-results/fetch-code-search-results?view=azure-devops-rest-7.1) for the corresponding service contracts.

## Classification safety

- `Idle candidate`: all required metrics have 30/30 daily coverage in every returned series and every observed value is zero.
- `Active`: at least one required metric has nonzero activity.
- `ZeroUsageButIncompleteData`: every observed value is zero, but at least one required metric is missing days in the window. A missing day is not proof of zero use, so this is not idle.
- `Not found`: Azure Monitor returned HTTP 404, so the billed resource no longer exists or was moved. Check that its charges have stopped.
- `Unknown`: the resource type is unsupported, required metrics are not published or have no data at all, or the metric request fails for a reason other than 404.

Each metric uses its explicit aggregation, never a fallback to sampling count. Evidence includes interval, daily coverage and aggregation. ACI does not support a daily time grain, so it uses hourly data and requires all 24 hourly buckets to count a day as covered. Other rules use daily buckets. Coverage verifies the returned buckets, not continuous raw telemetry within each bucket. A resource retaining data or serving as a standby may still need to be kept even when traffic is zero.

`Unknown`, `ZeroUsageButIncompleteData` and `Not found` are never converted to idle; all three are listed in email as review items. The monitor does not stop, scale, delete, or otherwise modify business resources. An idle candidate is a review recommendation, not deletion approval.

Idle likelihood describes the strength of available usage evidence: `High`, `Medium`, `Low`, or `Not assessed`. Full zero coverage produces `High`; partial zero coverage is graded by the minimum required-metric coverage; nonzero evidence produces `Low` and an `Active` classification. `Not assessed` means no usable resource-specific evidence exists and is not an idle signal.

For resource types without a deletion-safe idle rule, activity-only rules keep the classification as `Unknown` but provide review priority from 90-day usage history:

- `Low`: nonzero usage observed within the last 30 days.
- `Medium`: last observed usage was 31-60 days ago, or older positive evidence has incomplete history coverage.
- `High`: last observed usage was 61-90 days ago with complete coverage, or no nonzero usage was observed with complete 90-day coverage.
- `Not assessed`: the activity metric is unavailable or coverage is insufficient.

A likelihood is not deletion approval. Activity-only rules can miss service-specific dependencies or usage modes, so these resources remain `Unknown` even when likelihood is `High`.

Last observed activity comes only from Azure Monitor usage metrics, not administrative activity. Event Hubs, ACR, Azure AI Search and ADX use data-plane traffic, push/pull, query, indexing or ingestion signals. VM and ACI CPU/network metrics are labeled as workload activity proxies because they do not identify an end-user request. The observation uses daily buckets, except ACI uses hourly buckets. `Not observed in last 90 days` means every required metric had complete coverage and no nonzero bucket in that bounded window; it never means the resource was never used. Unsupported types read `Not tracked (no usage metric for this resource type)`, and incomplete or failed evidence reads `Unknown: …` with the cause.

## Supported MVP rules

| Resource type | Required evidence |
|---|---|
| Event Hubs namespace | Incoming/outgoing messages and bytes |
| Virtual machine | CPU and inbound/outbound network |
| Azure Container Registry | Successful push and pull counts |
| Azure AI Search | Search queries and indexing activity |
| Azure Data Explorer | `QueryResult` (`Count`) and ingestion volume/results (`Total`) |
| Azure Container Instance group | CPU and inbound/outbound network |
| Application Gateway | Successful requests (`TotalRequests`), failed requests (`FailedRequests`) and current client connections (`CurrentConnections`), each using `Total` |
| Azure Cache for Redis | Commands processed (`alltotalcommandsprocessed`, `Total`) |
| Managed disk | Read and write operations (`Composite Disk Read/Write Operations/sec`, `Average`); a disk on a stopped VM publishes no data and is not marked idle |
| PostgreSQL flexible server | Total transactions (`xact_total`, `Total`) **and** successful connections (`connections_succeeded`, `Total`) are both queried and reported. Transactions decide the outcome when the server reports them for the window; otherwise connections decide. Transactions are only emitted with enhanced metrics (server parameter `metrics.collector_database_activity=on`), which was off on all 10 servers checked on 2026-12-02. Connections include Azure's own background connections (~6–13k/day observed), so connection-only servers rarely reach zero |
| Cosmos DB account | Requests (`TotalRequests`, `Count`) |
| Azure Machine Learning workspace | Runs (`Runs`, `Total`) and active compute-cluster nodes (`Active Nodes`, `Average`); compute-instance use is not counted |
| Storage account | Transactions (`Transactions`, `Total`) |
| App Service plan | Bytes received and sent (`BytesReceived`/`BytesSent`, `Total`) |

Other resource types remain `Unknown` and are included in email when cost exceeds the threshold.

The Application Gateway rule is shared by idle classification, inventory usage reporting and the 90-day last-observed activity lookup. All three metrics must have complete 30-day zero coverage for an idle candidate. Failed-request-only traffic or existing client connections (including long-lived connections with no new requests) prevent an idle classification. Connection metric sums are not HTTP request totals. Missing metrics, null buckets and query errors remain `Unknown`, not zero. Metric names and aggregations follow the [official Application Gateway metric reference](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-metrics/microsoft-network-applicationgateways-metrics).

Application Gateway connection evidence is deliberately conservative: `CurrentConnections` also covers TLS/TCP proxy traffic, and on v2 it includes gateway-instance health probes. A gateway can therefore remain `Active` without application requests; the report labels this as a traffic/connection proxy that may include health probes, not proof of end-user requests. See the [SKU and TLS/TCP metric definitions](https://learn.microsoft.com/en-us/azure/application-gateway/monitor-application-gateway-reference#metrics-for-application-gateway-v2-sku).

## Activity-only rules for Unknown resources

| Resource type | Activity signal |
|---|---|
| CDN profile | Request count |
| Cognitive Services account | Calls or transactions |
| Virtual machine scale set | CPU and network workload proxy |
| Managed Grafana | HTTP request count |
| Data Factory | Pipeline run outcomes |
| Managed HSM | Service API calls |
| Azure Firewall | Data processed |
| Service Bus namespace | Incoming and outgoing messages |

These rules provide likelihood and last-observed activity only. They do not convert an `Unknown` resource into an idle candidate.

## Azure resources

- Azure Container Apps environment and scheduled job
- Basic Azure Container Registry for the scanner image
- Standard LRS Storage account with shared-key access disabled
- Private Blob container named `reports`
- Log Analytics workspace with 30-day retention
- Consumption Logic App
- Office 365 Outlook API connection authorized as `huliang@microsoft.com`
- Azure Monitor metric alert for failed job executions and an independent email action group

The Logic App callback is stored as an ACA secret. Reports use Entra ID authentication; no Storage account key is used. Weekly reports and failure alerts go to `coreairaifte@microsoft.com`; the existing Outlook sender authorization remains `huliang@microsoft.com`.

## Files

| File | Purpose |
|---|---|
| `monitor.py` | Cost query, metric classification, report generation, Blob upload, and notification |
| `config.py` / `monitor-config.json` | Validated scan subscriptions, default and per-subscription recipient lists, and repository list |
| `repositories.py` | Scoped, read-only Azure DevOps reference search |
| `Dockerfile` | Python 3.12 runtime image |
| `requirements.txt` | Pinned Python runtime dependencies |
| `logicapp.bicep` | Logic App and Office 365 connection deployment |
| `alerts.bicep` | Failed-execution alert and independent email action group |
| `deploy.ps1` | Idempotent Azure deployment and ACA configuration |
| `tests/test_monitor.py` | Classification, escaping, email filtering, and time-format regression tests |
| `tests/test_deployment.ps1` | Compiled Bicep contracts and deployment script syntax |
| `tests/test_live_metrics.py` | Opt-in, read-only checks of real metric names, aggregations and intervals |
| `tests/test_usage.py` | Subscription isolation, usage coverage, repository evidence rendering, and failure continuation |
| `tests/test_configuration.py` / `tests/test_repositories.py` | Configuration and repository-search contracts |

## Deploy or update

Authenticate Azure CLI to the Microsoft tenant and run `deploy.ps1`. The script:

- registers required resource providers;
- creates or updates the infrastructure;
- builds the container remotely with ACR Tasks, so local Docker is unnecessary;
- attaches `raiuai`;
- stores the signed Logic App callback as a secret; and
- configures the weekly schedule, a six-hour replica timeout, and up to two replica retries;
- deploys the failure alert, evaluated every five minutes over a 15-minute window.

For an existing deployment, use PowerShell 7 and a versioned image tag:

```powershell
.\deploy.ps1 -UpdateOnly -ImageTag (git rev-parse --short HEAD)
```

For the first multi-subscription update, grant the identity read access on **each** scan subscription (requires role-assignment privileges), or have a subscription administrator provision these permissions separately:

```powershell
.\deploy.ps1 -UpdateOnly -ScanConfigPath .\monitor-config.json -ConfigureScanPermissions
```

`-ConfigureScanPermissions` assigns Reader (inventory/metrics) and Cost Management Reader at each configured subscription scope. It is opt-in and does not change the hosting subscription or grant business-resource write access. All scan subscriptions must be accessible to the configured identity in its tenant. Blob Data Contributor remains scoped to the report storage account.

`-UpdateOnly` rebuilds the image, updates the workflow/job and deploys the alert without recreating the storage, identity or authorized Outlook connection. It requires the existing infrastructure. No job execution is started by deployment. The default image tag is a UTC timestamp; `latest` is no longer used.

After the first deployment, authorize the `office365` API connection in Azure Portal as `huliang@microsoft.com`. Redeployment normally preserves the authorized connection.

## Manual execution and validation

Start `rai-devsub-monitor-job` from Azure Portal or Azure CLI. A successful run must satisfy all of the following:

1. ACA execution status is `Succeeded`.
2. Each subscription's dated Blob prefix contains `report.json`, `report.csv`, `report.html`, and, with usage enabled, `report.usage.csv`. JSON includes both cost findings and resource usage/source evidence; the original CSV remains the cost findings export.
3. The Logic App run status is `Succeeded`.
4. The `send_email` and `confirm_sent` actions both succeed; email includes idle candidates and high-cost unknown resources.

The first validated production scan processed 204 resources above the threshold and identified 42 idle candidates with approximately USD 20,072.52 in trailing 30-day cost.

## Operations

- Application and platform logs are in `rai-devsub-monitor-law`.
- Reports are private and organized as `YYYY/MM/DD/<run-id>/<subscription-id>/report.{json,csv,html}` plus `report.usage.csv`. Report IDs, subjects, bodies, recipients and artifact prefixes are subscription-specific.
- Transient ARM failures and connection/time-out errors get at most 12 attempts per request, with a 20-minute budget for each cost page and a three-minute budget for each metric request. Backoff honors `Retry-After` (seconds or HTTP date) and Cost Management rate-limit retry headers, plus jitter. A server delay outside the remaining budget fails the request rather than retrying early.
- Cost Management requests also share adaptive pacing across pages and subscriptions within a run. The first request starts immediately; subsequent successful requests initially have a five-second pause. A `429` doubles the interval, to at least 30 seconds and at most five minutes. Every three consecutive successful cost requests shorten the interval by 10%, down to a one-second minimum; another `429` slows it down again. Errors reset the success streak. Retries wait for the longer of the adaptive interval and applicable server retry headers (or fallback backoff when no valid retry header exists), plus jitter. Server-directed cooldowns are never capped at five minutes and remain in effect for the next subscription even if the current request exhausts its budget or attempt limit. Pacing waits count against the existing per-request budget; ARM inventory/metrics calls are not delayed by Cost Management cooldowns. Tokens are obtained after waiting, so long cooldowns do not reuse an expired token. This follows [Azure Cost Management throttling guidance](https://learn.microsoft.com/azure/cost-management-billing/costs/manage-automation#data-latency-and-rate-limits).
- Cost Management query quotas are **per tenant** (12 QPU/10 s, 60 QPU/min, 600 QPU/hour; about one QPU per page of a 30-day query) and shared with every caller in the Microsoft tenant, so a `429` with a ~30-minute retry-after can occur even when this job made few requests. In the job, each cost query waits at most `COST_FIRST_PASS_BUDGET_SECONDS` (300 s); once one query is throttled, the shared pacing usually makes the next subscriptions' first queries give up immediately, and each gets one more try after its usage scan. `COST_RETRY_BUDGET_SECONDS` (90 minutes) is only the default for cost queries made outside the job's main flow.
- Successful cost query results are cached per subscription and 30-day window in the private `reports` container under `cost-cache/<subscription-id>/<start>-<end>.json`. Runs within `COST_CACHE_HOURS` (deployed as `4`; Cost Management refreshes about every four hours) reuse the cache and consume no quota. `0` or an unset value disables the cache. Cache read/write failures fall back to a live query and never fail the scan. Delete the cache blob to force a fresh query.
- **Cost data is not a blocker, and there is no follow-up email.** A run makes exactly one cost query per subscription (or none, with the cache), all up front, which also detects permission problems before any email is sent. A query throttled (`429`) beyond `COST_FIRST_PASS_BUDGET_SECONDS` (300 s) is retried once more after that subscription's usage scan, best effort. If cost is still unavailable, the subscription's single report is sent with every 30-day cost marked `HTTP 429`: idle candidates and needs-review items are classified from usage alone across all resources (the cost threshold cannot be applied, and the 90-day activity history is skipped), the subject ends `(costs unavailable: HTTP 429)`, one amber callout at the top of the summary explains it (the summary bullet only gives the counts, and the cost columns just show `HTTP 429`), and JSON has `costStatus: "unavailable"`. Repository references, which are selected by cost, are not searched. No updated email is sent for that run; the next scheduled report includes costs.
- Each subscription is emailed as soon as it is ready rather than after all subscriptions are scanned. "Not scanned" notices are sent after all reports.
- There is no Cost Management query that batches several subscriptions other than a parent scope (management group or billing account). For these subscriptions the shared parent (`NonProduction-CoreAI Team`) contains many other subscriptions, so it would consume more quota, and the job identity has no cost access there. Cost Management **exports** (a daily file written to storage) avoid query quotas entirely and are the longer-term option.
- A subscription-level cost, inventory, upload or send failure prevents a success report for that stage, but the job still attempts the remaining subscriptions. Any failed subscription makes the overall execution fail so the existing failure alert fires. ACA retries of the same execution do not re-email a subscription: each confirmed email is recorded under `deliveries/<execution name>/` in the reports container (keyed by `CONTAINER_APP_JOB_EXECUTION_NAME`), and a retry skips those subscriptions without rescanning them. A new manual or scheduled execution always sends.
- The Logic App's response decides whether a retry may resend. A 4xx, a connect timeout, or the Logic App's explicit `Failed` response means the email was not sent, so a retry sends it. A read timeout, 504 or other unconfirmed response means it may have been sent: it is recorded as unconfirmed, a retry does **not** resend it, and the execution still fails so the alert fires. Check Logic App run history and resend manually if needed. Ledger storage failures never block delivery (a possible duplicate is preferred over a lost report).
- Emails omit the per-resource usage table when a subscription has more than 500 inventoried resources, linking to the full `report.html` and `report.usage.csv` in storage instead. This keeps large subscriptions' emails around 1 MB instead of 7 MB or more, so they stay within Logic App and Outlook limits.
- A per-resource metric failure becomes `Unknown` (or `Not found` for HTTP 404) and appears in email above the threshold.
- An HTTP 202 response is not delivery confirmation. The job requires HTTP 200 with `status=Sent` and its own `runId`; failed or unconfirmed sends fail the job without logging the signed callback URL.
- The Azure Monitor action group notifies every `monitor_owners` address (else the top-level `email_to` list, else `-Recipient`) of failed executions independently of Outlook. `monitor_owners` is applied by `deploy.ps1`; the job only validates it. The first receiver keeps its original `monitor-owner` name so its existing subscription is preserved. The alert is not a missing-schedule watchdog. Do not unsubscribe its email receivers.
- A timeout can occur after an email is sent; such sends are recorded as unconfirmed and are not resent by ACA retries of that execution, but they can still be missing or (after a manual rerun) duplicated. Check Logic App run history before a manual retry. The job has no exactly-once delivery guarantee.
- The Office 365 delegated connection depends on the authorizing mailbox and may require reauthorization after account or Conditional Access changes.

## Tests

```powershell
python -m pip install -r requirements.txt pytest
python -m pytest -q tests
.\tests\test_deployment.ps1
```

Live metric tests are skipped unless `LIVE_REPORT_URL` points to an existing private JSON report. They use `az login` credentials and perform only Blob/ARM reads. Do not put a SAS token in that URL; use Entra authorization.

## Cost model

Expected recurring cost is approximately USD 6-10/month:

This is the original single-subscription estimate, not a measured multi-subscription estimate. Inventory-wide metrics and repository searches increase run duration and API traffic; monitor execution time against the six-hour timeout as the configured scope grows.

- Basic ACR: approximately USD 5/month;
- weekly ACA executions: typically less than USD 1/month;
- low-volume Logic App actions, Blob storage, Log Analytics ingestion and a metric alert: typically less than USD 5/month combined, subject to regional pricing and free allowances.

There is no always-on VM, dedicated compute, private endpoint, or Log Analytics commitment tier.