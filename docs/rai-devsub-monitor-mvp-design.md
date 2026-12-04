# RAI Dev Subscription Monitor MVP

## Goal

Run a weekly, read-only scan of configurable subscriptions, initially `c920e969-c175-44e3-a64b-d3009bafe279`, `f92fab0a-38b9-44ed-b800-2ed55fa1b9d9`, `c830bb7a-83f5-45e3-81fc-3c2053e7d16f`, and `c09db252-0fb9-4669-bada-906e110ddd9b`. Report resources whose trailing 30-day cost exceeds USD 100 and classify supported resource types as active, idle candidates, or unknown. Send a separate report per subscription to the configurable `email_to` recipient list (default `coreairaifte@microsoft.com`), with optional per-subscription recipient lists. Hosting remains in the original subscription.

`monitor-config.json` also configures the Azure DevOps repositories used to identify likely consumers. The defaults are Service-ContentModerator-vnext, Service-RAI-ContentFiltering, and RAI-Service-Ops-Platform in msazure / Cognitive Services. See the [configuration and permissions guide](../README.md#subscription-and-repository-configuration).

## Architecture

- Resource group: `rai-devsub-monitor-rg`
- Azure Container Apps scheduled job running Python once per week
- Existing user-assigned identity `raiglobaldev/raiuai` (`clientId` `309f79d6-3efe-447f-823e-eaf5ad13431c`)
- Basic Azure Container Registry, built with ACR Tasks so no local Docker daemon is required
- Storage account/private Blob container for JSON, CSV, and HTML reports
- Log Analytics workspace for ACA execution logs, with 30-day retention
- Consumption Logic App with an HTTP trigger and Office 365 Outlook `SendEmailV2` action

The Office 365 connection uses delegated authorization. Its sender is the mailbox used to authorize the connection. The first deployment requires `huliang@microsoft.com` to authorize that connection in Azure Portal.

## Data flow

1. The job follows all Cost Management pages for the previous 30 complete UTC days, grouped by resource ID. The current partial day is excluded.
2. Rows at or below USD 100 are discarded.
3. For supported resource types, Azure Monitor metrics are queried for the same period.
4. A resource is an idle candidate only when every required usage metric has valid daily data on all 30 days in every returned time series, and all observed values are zero. Missing or invalid evidence never proves idle; explicit nonzero evidence proves activity. Each metric has an explicit aggregation, including ADX `QueryResult` with `Count`.
5. Supported idle and unknown resources are enriched with the latest nonzero Azure Monitor usage metric bucket over the previous 90 complete UTC days. A complete zero window is reported as `Not observed`, while missing evidence remains `Unavailable`.
6. With usage enabled, a separate ARM inventory pass lists 30-day usage for all inventoried resources, independent of cost/classification. It preserves per-metric quantities and coverage; unsupported or failed evidence remains unavailable, never zero. Repository searches are scoped to the configured project/repositories and run only for resources costing more than USD 250 whose usage is in the top 25% for their type in the subscription; matches are labeled likely consumers, not proven request origins.
7. JSON, cost CSV, usage CSV and HTML artifacts are written to subscription-specific Blob prefixes.
8. The HTML summary starts with a resource group summary for the last complete UTC day, listing idle groups (every resource with a usage metric observed zero with complete telemetry; resources without metrics do not block), then lists idle candidates and unknown resources over USD 100 in separate sections, omitting active resources from those sections only. All inventoried resources appear in the usage section. The Logic App emails the configured subscription recipient and acknowledges the subscription/run ID only after its Outlook action succeeds.

## Safety

- The Python process only issues GET/POST query operations, Blob report writes, and the Logic App notification POST.
- It has no cleanup/remediation code.
- Existing Owner rights on `raiuai` are not required by the application; a dedicated read-only identity should replace it after MVP validation.
- The report labels recommendations as review candidates, not deletion decisions.

## Idle-safe rules

These rules can classify a resource as an idle candidate only when every required metric has complete 30-day coverage and every observed value is zero.

| Resource type | Required 30-day evidence | Signal type |
|---|---|---|
| Event Hubs namespace | Incoming/outgoing messages and bytes | Data plane |
| Virtual machine | CPU and inbound/outbound network | Workload proxy |
| Container registry | Successful push and pull counts | Data plane |
| Azure AI Search | Query and indexing activity | Data plane |
| Azure Data Explorer | Query results and ingestion volume/results | Data plane |
| Container Instance group | Hourly CPU and inbound/outbound network | Workload proxy |
| Azure Cache for Redis | Commands processed | Data plane |
| Managed disk | Read/write operations | Workload proxy |
| PostgreSQL flexible server | Total transactions when reported (requires enhanced metrics), otherwise successful connections (includes Azure background connections); both reported | Data plane |
| Cosmos DB account | Request count | Data plane |
| Azure Machine Learning workspace | Runs and active compute-cluster nodes | Workload activity |
| Storage account | Transactions | Data plane |
| App Service plan | Bytes received and sent | Workload proxy |

Zero readings with missing days are classified `ZeroUsageButIncompleteData`; an HTTP 404 from Azure Monitor is classified `Not found`. Neither is idle.

## Activity-only rules for Unknown resources

These rules never convert a resource to an idle candidate. They add a 90-day last-observed activity signal and likelihood to prioritize manual review while the classification remains `Unknown`.

| Resource type | Activity signal | Signal type |
|---|---|---|
| CDN profile | Request count | Data plane |
| Cognitive Services account | Calls or transactions | Data plane |
| Virtual machine scale set | CPU and network | Workload proxy |
| Managed Grafana | HTTP request count | Data plane |
| Data Factory | Pipeline run outcomes | Workload activity |
| Managed HSM | Service API calls | Data plane |
| Azure Firewall | Data processed | Data plane |
| Service Bus namespace | Incoming and outgoing messages | Data plane |

Unknown likelihood is derived only from usable activity evidence:

- `Low`: nonzero usage observed in the last 30 days.
- `Medium`: last observed usage was 31-60 days ago, or older positive evidence has incomplete history coverage.
- `High`: last observed usage was 61-90 days ago with complete coverage, or no nonzero usage was observed with complete 90-day coverage.
- `Not assessed`: activity metrics are unavailable or coverage is insufficient.

AKS, Singularity, and other types without either rule remain `Unknown / Not assessed`. A likelihood is review priority, not deletion approval.

## Operations and failure handling

- Schedule: Mondays at 15:00 UTC.
- Cost, inventory, upload or notification failure for one subscription is recorded while remaining subscriptions are still attempted; unexpected internal errors are contained the same way and logged with a traceback. Any subscription failure fails the overall execution. ACA retries of the same execution skip subscriptions whose email was already confirmed (ledger in `deliveries/<execution>/`), so they are not re-emailed. Deleted, disabled or offer-unsupported subscriptions are skipped like missing permissions and do not fail the execution.
- Repository access/search failures are explicit attribution errors, not evidence that there are no consumers. Entra identities need Azure DevOps onboarding/read access separately from Azure RBAC. Actual caller tracing requires data-plane logs and is outside this repository-reference implementation.
- Per-resource metric failures are captured in the report and classified `Unknown`, or `Not found` for HTTP 404.
- Logic App or Blob failure fails the job so ACA records an unsuccessful execution. HTTP 202 is not confirmation; HTTP 200 must acknowledge the same run ID after sending.
- ARM calls retry throttling and transient transport/service failures with jitter and service-provided retry delays. Each cost page has a 20-minute retry budget; metric requests have three minutes, with at most 12 attempts per request.
- ACA allows up to two replica retries and a six-hour replica timeout. A failed-execution metric alert emails the owner through an independent Azure Monitor action group. This does not detect a job that never starts.
- Ambiguous notification timeouts are recorded as unconfirmed and not resent by ACA retries; they fail the execution for manual review. Exactly-once delivery is not guaranteed.

## Estimated cost

Expected recurring cost is approximately USD 6-10/month: Basic ACR about USD 5/month, with low-volume ACA Jobs, Logic Apps, Blob Storage, and Log Analytics generally totaling less than USD 5/month. There is no always-on compute or commitment tier.

## Acceptance criteria

- Infrastructure deploys into `rai-devsub-monitor-rg`.
- A manual execution completes successfully.
- Reports are present in Blob Storage.
- An email from the authorized Outlook mailbox arrives at `coreairaifte@microsoft.com`.
- JSON/CSV contain all resource-attributed Cost Management rows above each subscription's `cost_threshold_usd` (default: `COST_THRESHOLD_USD`, USD 100) across all pages. HTML/email use the same effective threshold and state it explicitly. Zero disables the cost filter and includes inventoried resources with no resource-attributed cost row, displayed as USD 0. Kensho, Cognitive Services Anomaly Finder API and RAI AI Integrity Dev configure zero; the original subscription retains the default.
- Usage coverage and unavailability explanations include metric/window details and actionable provider errors where available. Missing/null telemetry, unsupported rules and deleted-resource errors are never interpreted as confirmed zero usage.
- Idle requires full 30/30 daily coverage; unavailable evidence is never interpreted as zero usage.
- The Logic App returns a matching successful acknowledgement only after Outlook succeeds, and the failed-execution alert is enabled.