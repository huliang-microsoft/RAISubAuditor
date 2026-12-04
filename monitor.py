from __future__ import annotations

import csv
import html
import io
import json
import logging
import math
import os
import random
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import requests
from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from azure.storage.blob import BlobServiceClient, ContentSettings

from config import SubscriptionConfig, load_config
from repositories import RepositorySearcher


ARM = "https://management.azure.com"
LOG = logging.getLogger("rai-devsub-monitor")
# Failures anticipated from Azure APIs. Any other exception is a bug; it is still contained to one resource or
# subscription so the rest of the run completes, but it is logged with a traceback.
EXPECTED_ERRORS = (requests.RequestException, RuntimeError, ValueError, AzureError)
COST_MIN_INTERVAL = 1.0
COST_INITIAL_INTERVAL = 5.0
COST_MAX_INTERVAL = 300.0
COST_THROTTLE_INTERVAL = 30.0
COST_RECOVERY_SUCCESSES = 3
COST_RECOVERY_FACTOR = 0.9
# Cost Management query quotas are per tenant (600 QPU/hour) and shared with every caller in the tenant. This is the
# default wait for cost queries outside the job's main flow (for example local runs of collect_subscription).
COST_RETRY_BUDGET_SECONDS = 5400
# The job waits at most this long per cost query, then reports the subscription with its costs marked HTTP 429.
COST_FIRST_PASS_BUDGET_SECONDS = 300
COST_CACHE_PREFIX = "cost-cache"
# The Activity Log is read one UTC day per request chain, in parallel; it throttles (HTTP 429) beyond a few readers.
ACTIVITY_LOG_WORKERS = 3
ACTIVITY_LOG_SELECT = "operationName,resourceId,eventTimestamp,properties"
TREND_CHART_HEIGHT = 90


class CostDataUnavailable(RuntimeError):
    """Cost Management throttled the query (HTTP 429) beyond the allowed wait; usage reporting can proceed."""


# Repository search is expensive, so only costly resources with comparatively heavy usage are searched.
REPOSITORY_SEARCH_MIN_COST_USD = 250.0
REPOSITORY_SEARCH_USAGE_TOP_FRACTION = 0.25


@dataclass(frozen=True)
class MetricRule:
    label: str
    aliases: tuple[tuple[str, ...], ...]
    aggregations: tuple[str, ...] = ()
    interval: str = "P1D"
    activity_kind: str = "Data-plane activity"
    # Stronger signals queried alongside `aliases`. When every preferred metric reports data, they decide the
    # classification instead of `aliases`; otherwise the rule falls back to `aliases`. Both are reported.
    preferred: tuple[tuple[str, ...], ...] = ()
    preferred_aggregations: tuple[str, ...] = ()
    preferred_hint: str = ""


@dataclass(frozen=True)
class MetricEvidence:
    total: float
    covered_days: int
    expected_days: int
    aggregation: str
    interval: str = "P1D"
    last_nonzero_at: datetime | None = None
    unavailable_reason: str = ""
    observed_points: int = 0
    last_day_covered: bool = False


# Reader-facing labels for activity that could not be determined. None is a timestamp or starts with
# "Not observed", so idle_likelihood_from_activity treats them as "Not assessed".
ACTIVITY_NOT_TRACKED = "Not tracked (no usage metric for this resource type)"
ACTIVITY_INCOMPLETE = "Unknown: telemetry incomplete"
ACTIVITY_NOT_PUBLISHED = "Unknown: required metrics not published"
ACTIVITY_QUERY_FAILED = "Unknown: metrics query failed"
ACTIVITY_NOT_FOUND = "Not found"
NO_USAGE_SIGNAL = "No usage metric for this resource type"

NOT_FOUND = "Not found"
ZERO_USAGE_INCOMPLETE = "ZeroUsageButIncompleteData"
# Classifications that need a human decision; each is listed with its own label rather than as "Unknown".
REVIEW_CLASSIFICATIONS = ("Unknown", ZERO_USAGE_INCOMPLETE, NOT_FOUND)


@dataclass(frozen=True)
class ActivityObservation:
    last_observed_at: str = ACTIVITY_NOT_TRACKED
    signal: str = NO_USAGE_SIGNAL
    evidence: str = "No resource-specific usage rule"
    covered_days: int = 0
    expected_days: int = 0


@dataclass(frozen=True)
class Assessment:
    classification: str
    evidence: str
    idle_likelihood: str
    likelihood_basis: str
    activity: ActivityObservation | None = None
    metrics: tuple[str, ...] = ()


@dataclass
class Finding:
    resource_id: str
    resource_group: str
    resource_type: str
    resource_name: str
    cost: float
    currency: str
    classification: str
    evidence: str
    idle_likelihood: str = "Not assessed"
    likelihood_basis: str = ""
    last_observed_activity_at: str = ACTIVITY_NOT_TRACKED
    activity_signal: str = NO_USAGE_SIGNAL
    activity_observation: str = "No resource-specific usage rule"


RULES: dict[str, MetricRule] = {
    "microsoft.eventhub/namespaces": MetricRule(
        "Event Hubs traffic",
        (("IncomingMessages",), ("OutgoingMessages",), ("IncomingBytes",), ("OutgoingBytes",)),
    ),
    "microsoft.compute/virtualmachines": MetricRule(
        "VM compute/network",
        (("Percentage CPU", "PercentageCPU"), ("Network In Total", "NetworkInTotal"), ("Network Out Total", "NetworkOutTotal")),
        ("Average", "Total", "Total"),
        activity_kind="Workload activity proxy",
    ),
    "microsoft.containerregistry/registries": MetricRule(
        "ACR push/pull",
        (("SuccessfulPushCount", "PushCount"), ("SuccessfulPullCount", "PullCount")),
    ),
    "microsoft.search/searchservices": MetricRule(
        "Search query/indexing",
        (("SearchQueriesPerSecond", "SearchQueries"), ("DocumentsProcessedCount", "IndexingDocuments")),
        ("Average", "Total"),
    ),
    "microsoft.kusto/clusters": MetricRule(
        "ADX query/ingestion",
        (("QueryResult",), ("IngestionVolumeInMB", "IngestionResult", "IngestionCount")),
        ("Count", "Total"),
    ),
    "microsoft.containerinstance/containergroups": MetricRule(
        "ACI compute/network",
        (("CpuUsage",), ("NetworkBytesReceivedPerSecond",), ("NetworkBytesTransmittedPerSecond",)),
        ("Average", "Average", "Average"),
        "PT1H",
        "Workload activity proxy",
    ),
    "microsoft.network/applicationgateways": MetricRule(
        "Application Gateway requests/connections",
        # Include failures and L4/long-lived connections, not just successful HTTP requests.
        (("TotalRequests",), ("FailedRequests",), ("CurrentConnections",)),
        ("Total", "Total", "Total"),
        activity_kind="Traffic/connection activity proxy (connections may include health probes)",
    ),
    "microsoft.cache/redis": MetricRule(
        "Redis commands",
        (("alltotalcommandsprocessed", "totalcommandsprocessed"),),
        ("Total",),
    ),
    "microsoft.compute/disks": MetricRule(
        "Managed disk read/write operations",
        (("Composite Disk Read Operations/sec",), ("Composite Disk Write Operations/sec",)),
        ("Average", "Average"),
        activity_kind="Workload activity proxy",
    ),
    "microsoft.dbforpostgresql/flexibleservers": MetricRule(
        # Connections include Azure's own background connections, so they rarely reach zero and never falsely
        # prove idle. Transactions are a stronger signal but are only emitted with enhanced metrics
        # (server parameter metrics.collector_database_activity=on); when emitted they decide the outcome.
        "PostgreSQL transactions (preferred) / successful connections",
        (("connections_succeeded",),),
        ("Total",),
        preferred=(("xact_total",),),
        preferred_aggregations=("Total",),
        preferred_hint=(
            "Total transactions (xact_total) are only emitted when enhanced metrics are enabled "
            "(server parameter metrics.collector_database_activity=on)"
        ),
    ),
    "microsoft.documentdb/databaseaccounts": MetricRule(
        "Cosmos DB requests",
        (("TotalRequests", "TotalRequestsPreview"),),
        ("Count",),
    ),
    "microsoft.machinelearningservices/workspaces": MetricRule(
        "Azure Machine Learning runs/compute nodes",
        (("Runs", "Started Runs"), ("Active Nodes",)),
        ("Total", "Average"),
        activity_kind="Workspace workload activity",
    ),
    "microsoft.storage/storageaccounts": MetricRule(
        "Storage transactions",
        (("Transactions",),),
        ("Total",),
    ),
    "microsoft.web/serverfarms": MetricRule(
        "App Service plan network",
        (("BytesReceived",), ("BytesSent",)),
        ("Total", "Total"),
        activity_kind="Workload activity proxy",
    ),
}


ACTIVITY_RULES: dict[str, MetricRule] = {
    "microsoft.cdn/profiles": MetricRule(
        "CDN requests",
        (("RequestCount",),),
        ("Total",),
    ),
    "microsoft.cognitiveservices/accounts": MetricRule(
        "Cognitive Services calls",
        (("TotalCalls", "TotalTransactions", "SuccessfulCalls"),),
        ("Total",),
    ),
    "microsoft.compute/virtualmachinescalesets": MetricRule(
        "VMSS compute/network",
        (
            ("Percentage CPU", "PercentageCPU"),
            ("Network In Total", "Network In"),
            ("Network Out Total", "Network Out"),
        ),
        ("Average", "Total", "Total"),
        activity_kind="Workload activity proxy",
    ),
    "microsoft.dashboard/grafana": MetricRule(
        "Grafana HTTP requests",
        (("HttpRequestCount",),),
        ("Count",),
    ),
    "microsoft.datafactory/factories": MetricRule(
        "Data Factory pipeline runs",
        (("PipelineSucceededRuns",), ("PipelineFailedRuns",), ("PipelineCancelledRuns",)),
        ("Total", "Total", "Total"),
        activity_kind="Pipeline workload activity",
    ),
    "microsoft.keyvault/managedhsms": MetricRule(
        "Managed HSM API calls",
        (("ServiceApiHit",),),
        ("Count",),
    ),
    "microsoft.network/azurefirewalls": MetricRule(
        "Azure Firewall data processed",
        (("DataProcessed",),),
        ("Total",),
    ),
    "microsoft.servicebus/namespaces": MetricRule(
        "Service Bus messages",
        (("IncomingMessages",), ("OutgoingMessages",)),
        ("Total", "Total"),
    ),
}


def retry_delay(headers: Any, fallback: float, *, minimum: float = 0.0) -> float:
    delays: list[float] = []
    for name, value in headers.items():
        normalized = name.lower()
        if normalized != "retry-after" and not (
            normalized.startswith("x-ms-ratelimit-") and normalized.endswith("retry-after")
        ):
            continue
        try:
            delay = float(value)
        except (TypeError, ValueError):
            try:
                delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                continue
        if math.isfinite(delay) and delay >= 0:
            delays.append(delay)
    return max(minimum, max(delays, default=fallback)) + random.uniform(0, 5)


class ArmClient:
    def __init__(self, credential: DefaultAzureCredential) -> None:
        self.credential = credential
        self._token_provider = get_bearer_token_provider(credential, "https://management.azure.com/.default")
        self.session = requests.Session()
        self._cost_interval = COST_INITIAL_INTERVAL
        self._cost_next_request_at = 0.0
        self._cost_successes = 0

    def _wait_for_cost_slot(self, deadline: float) -> None:
        now = time.monotonic()
        wait = max(0.0, self._cost_next_request_at - now)
        remaining = deadline - now
        if wait >= remaining:
            raise RuntimeError(
                f"ARM retry time budget exhausted: Cost Management cooldown requires {wait:.1f}s; "
                f"remaining budget {remaining:.1f}s"
            )
        if wait:
            LOG.info("Cost Management pacing: waiting %.1fs before the next request", wait)
            time.sleep(wait)

    def _cost_succeeded(self) -> None:
        self._cost_successes += 1
        if self._cost_successes == COST_RECOVERY_SUCCESSES:
            previous = self._cost_interval
            self._cost_interval = max(COST_MIN_INTERVAL, previous * COST_RECOVERY_FACTOR)
            self._cost_successes = 0
            if self._cost_interval < previous:
                LOG.info(
                    "Cost Management pacing: %d successful requests; reducing interval from %.1fs to %.1fs",
                    COST_RECOVERY_SUCCESSES, previous, self._cost_interval,
                )
        self._cost_next_request_at = time.monotonic() + self._cost_interval

    def request(
        self, method: str, url: str, *, retry_budget: float = 180,
        cost_management: bool = False, **kwargs: Any,
    ) -> requests.Response:
        if url.startswith("/"):
            url = ARM + url
        deadline = time.monotonic() + retry_budget
        custom_headers = kwargs.pop("headers", {})
        cost_query = cost_management or "/microsoft.costmanagement/" in url.lower()
        for attempt in range(12):
            if cost_query:
                self._wait_for_cost_slot(deadline)
            token = self._token_provider()
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            headers.update(custom_headers)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("ARM retry time budget exhausted")
            try:
                response = self.session.request(method, url, headers=headers, timeout=min(120, remaining), **kwargs)
                if cost_query and response.status_code >= 400:
                    self._cost_successes = 0
                if response.status_code not in (429, 500, 502, 503, 504):
                    response.raise_for_status()
                    if cost_query:
                        self._cost_succeeded()
                    return response
                retry_headers = response.headers
                reason = f"HTTP {response.status_code}"
                if cost_query and response.status_code == 429:
                    self._cost_interval = min(
                        COST_MAX_INTERVAL, max(COST_THROTTLE_INTERVAL, self._cost_interval * 2),
                    )
                    LOG.warning(
                        "Cost Management HTTP 429: slowing request interval to %.1fs", self._cost_interval,
                    )
                response.close()
            except (requests.Timeout, requests.ConnectionError) as exc:
                if cost_query:
                    self._cost_successes = 0
                retry_headers = {}
                reason = type(exc).__name__
            fallback = min(30 * 2**attempt, 300) if cost_query else min(2**attempt, 60)
            wait = retry_delay(retry_headers, fallback, minimum=self._cost_interval if cost_query else 0.0)
            if cost_query:
                # Retain server cooldowns even if this request fails, so the next subscription cannot retry early.
                self._cost_next_request_at = max(self._cost_next_request_at, time.monotonic() + wait)
            if attempt == 11:
                raise RuntimeError(f"ARM request failed after 12 attempts: {reason}")
            if wait >= deadline - time.monotonic():
                raise RuntimeError(
                    f"ARM retry time budget exhausted: {reason}; required wait {wait:.1f}s"
                )
            LOG.warning("Transient ARM failure %s; retrying in %.1fs (attempt %d/12)", reason, wait, attempt + 1)
            if not cost_query:
                time.sleep(wait)
        raise RuntimeError("ARM retry attempts exhausted")


def env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Required environment variable {name} is missing")
    return value


def cost_rows(
    client: ArmClient, subscription_id: str, start: datetime, end: datetime,
    budget: float = COST_RETRY_BUDGET_SECONDS,
) -> list[dict[str, Any]]:
    return cost_query(client, subscription_id, start, end, budget, {
        "granularity": "None",
        "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
        "grouping": [
            {"type": "Dimension", "name": "ResourceId"},
            {"type": "Dimension", "name": "ResourceType"},
            {"type": "Dimension", "name": "ResourceGroupName"},
        ],
    })


def daily_cost_rows(
    client: ArmClient, subscription_id: str, start: datetime, end: datetime,
    budget: float = COST_RETRY_BUDGET_SECONDS,
) -> list[dict[str, Any]]:
    """Total subscription cost per UTC day, including charges not attributed to a resource."""
    return cost_query(client, subscription_id, start, end, budget, {
        "granularity": "Daily",
        "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
    })


def cost_query(
    client: ArmClient, subscription_id: str, start: datetime, end: datetime, budget: float,
    dataset: dict[str, Any],
) -> list[dict[str, Any]]:
    url = f"/subscriptions/{subscription_id}/providers/Microsoft.CostManagement/query?api-version=2023-03-01"
    body = {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {"from": start.isoformat(), "to": (end - timedelta(seconds=1)).isoformat()},
        "dataset": dataset,
    }
    rows: list[dict[str, Any]] = []
    visited: set[str] = set()
    while url:
        if url in visited:
            raise RuntimeError("Cost Management returned a repeated pagination URL")
        visited.add(url)
        try:
            response = client.request("POST", url, json=body, retry_budget=budget, cost_management=True)
        except RuntimeError as exc:
            if "429" in str(exc) or "Cost Management cooldown" in str(exc):
                raise CostDataUnavailable(f"Cost Management throttled (HTTP 429): {exc}") from None
            raise
        result = response.json()["properties"]
        columns = [column["name"] for column in result["columns"]]
        rows.extend(dict(zip(columns, row, strict=True)) for row in result.get("rows", []))
        url = result.get("nextLink")
        if url and not url.startswith(f"{ARM}/"):
            raise RuntimeError("Cost Management returned a non-ARM pagination URL")
    return rows


def cost_cache_hours() -> float:
    value = os.getenv("COST_CACHE_HOURS", "0").strip()
    try:
        hours = float(value)
    except ValueError:
        raise ValueError("COST_CACHE_HOURS must be a finite nonnegative number") from None
    if not math.isfinite(hours) or hours < 0:
        raise ValueError("COST_CACHE_HOURS must be a finite nonnegative number")
    return hours


def cached_cost_rows(
    client: ArmClient, subscription_id: str, start: datetime, end: datetime,
    budget: float = COST_RETRY_BUDGET_SECONDS, daily: bool = False,
) -> list[dict[str, Any]]:
    """Reuse a recent cost query for the same subscription and window, saving tenant-wide Cost Management quota.

    Cost data refreshes about every four hours, so reruns within COST_CACHE_HOURS gain nothing from re-querying.
    Cache failures never fail the scan; they fall back to a live query. ``daily`` selects the per-day subscription
    totals instead of the per-resource 30-day totals.
    """
    fetch = daily_cost_rows if daily else cost_rows
    hours = cost_cache_hours()
    account = os.getenv("STORAGE_ACCOUNT")
    if hours <= 0 or not account:
        return fetch(client, subscription_id, start, end, budget=budget)
    container = os.getenv("REPORT_CONTAINER", "reports")
    name = f"{COST_CACHE_PREFIX}/{subscription_id}/{start:%Y%m%d}-{end:%Y%m%d}{'-daily' if daily else ''}.json"
    url = f"https://{account}.blob.core.windows.net"
    try:
        with BlobServiceClient(url, credential=client.credential) as service:
            blob = service.get_blob_client(container, name)
            age = datetime.now(timezone.utc) - blob.get_blob_properties().last_modified
            if age <= timedelta(hours=hours):
                document = json.loads(blob.download_blob().readall())
                if document.get("subscriptionId") != subscription_id or not isinstance(document.get("rows"), list):
                    raise ValueError("Cost cache does not match this subscription")
                LOG.info(
                    "Using cached Cost Management data for %s (%.1f hours old, %d rows)",
                    subscription_id, age.total_seconds() / 3600, len(document["rows"]),
                )
                return document["rows"]
    except ResourceNotFoundError:
        pass
    except Exception as exc:
        LOG.warning("Cost cache read failed for %s (%s); querying Cost Management", subscription_id, type(exc).__name__)
    rows = fetch(client, subscription_id, start, end, budget=budget)
    try:
        with BlobServiceClient(url, credential=client.credential) as service:
            service.get_blob_client(container, name).upload_blob(
                json.dumps({
                    "subscriptionId": subscription_id,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "queriedAt": datetime.now(timezone.utc).isoformat(),
                    "rows": rows,
                }).encode("utf-8"),
                overwrite=True,
                content_settings=ContentSettings(content_type="application/json"),
            )
    except Exception as exc:
        LOG.warning("Cost cache write failed for %s (%s)", subscription_id, type(exc).__name__)
    return rows


def metric_definitions(client: ArmClient, resource_id: str) -> dict[str, str]:
    path = quote(resource_id, safe="/")
    url = f"{ARM}{path}/providers/microsoft.insights/metricDefinitions?api-version=2018-01-01"
    values = client.request("GET", url).json().get("value", [])
    definitions: dict[str, str] = {}
    for item in values:
        name = item.get("name", {})
        canonical = name.get("value")
        if canonical:
            definitions[canonical.casefold()] = canonical
            if name.get("localizedValue"):
                definitions[name["localizedValue"].casefold()] = canonical
    return definitions


def resolve_metrics(definitions: dict[str, str], rule: MetricRule) -> list[str] | None:
    selected: list[str] = []
    for alias_group in rule.aliases:
        match = next((definitions[a.casefold()] for a in alias_group if a.casefold() in definitions), None)
        if not match:
            return None
        selected.append(match)
    return list(dict.fromkeys(selected))


def resolve_preferred(definitions: dict[str, str], rule: MetricRule) -> dict[str, str]:
    """Preferred metric name -> aggregation, or {} unless every preferred group is published."""
    resolved: dict[str, str] = {}
    for index, alias_group in enumerate(rule.preferred):
        match = next((definitions[a.casefold()] for a in alias_group if a.casefold() in definitions), None)
        if not match:
            return {}
        resolved[match] = rule.preferred_aggregations[index] if rule.preferred_aggregations else "Total"
    return resolved


def has_reported_data(evidence: MetricEvidence | None) -> bool:
    return evidence is not None and not evidence.unavailable_reason and bool(
        evidence.observed_points or evidence.covered_days
    )


def decisive_metrics(
    required: list[str], preferred: list[str], totals: dict[str, MetricEvidence],
) -> tuple[list[str], bool]:
    """Use preferred metrics when all of them reported data in the window; otherwise the required ones."""
    if preferred and all(has_reported_data(totals.get(name)) for name in preferred):
        return preferred, True
    return required, False


def aggregations_for(rule: MetricRule, metrics: list[str] | tuple[str, ...]) -> dict[str, str]:
    preferred = {
        alias.casefold(): rule.preferred_aggregations[index] if rule.preferred_aggregations else "Total"
        for index, group in enumerate(rule.preferred) for alias in group
    }
    if metrics and all(name.casefold() in preferred for name in metrics):
        return {name: preferred[name.casefold()] for name in metrics}
    return dict(zip(metrics, rule.aggregations or ("Total",) * len(metrics), strict=True))


def preferred_note(rule: MetricRule, preferred: list[str], used: bool) -> str:
    if not rule.preferred:
        return ""
    fallback = ", ".join("/".join(group) for group in rule.aliases)
    if used:
        return f"Decided by {', '.join(preferred)}; {fallback} shown for context. "
    return f"{rule.preferred_hint or 'Preferred metrics were not reported'}; decided by {fallback} instead. "


def missing_metric_detail(definitions: dict[str, str], rule: MetricRule) -> str:
    missing = [
        "/".join(group) for group in rule.aliases
        if not any(alias.casefold() in definitions for alias in group)
    ]
    available = sorted(set(definitions.values()))
    return (
        f"Required metrics not exposed: {', '.join(missing)}. "
        f"Available metrics: {', '.join(available[:20]) or 'none'}"
        f"{' (first 20)' if len(available) > 20 else ''}. "
        "Check the resource kind/SKU and metric namespace in Azure Monitor; this is not zero usage."
    )


USAGE_UNAVAILABLE_REASONS: dict[str, tuple[str, str]] = {
    "not_tracked": (
        "Not tracked",
        "No usage metric is defined for this resource type (for example NICs, identities or child "
        "resources), so usage was not measured. This is not zero usage.",
    ),
    "metrics_not_published": (
        "Metrics not published",
        "This resource's SKU/kind does not publish the Azure Monitor metrics needed to measure usage.",
    ),
    "no_data": (
        "No data reported",
        "Azure Monitor returned no data points for this resource in the window; it may emit no telemetry.",
    ),
    "resource_not_found": (
        "Resource not found",
        "Azure Monitor returned 404: the resource was probably deleted or moved after it was inventoried.",
    ),
    "access_denied": (
        "No permission",
        "The job identity is not allowed to read this resource's metrics (HTTP 401/403).",
    ),
    "throttled": ("Throttled", "Azure Monitor throttled the metrics query (HTTP 429); a later run should succeed."),
    "query_failed": ("Query failed", "The metrics query failed; see the evidence for the error and next step."),
}


def usage_failure_reason(exc: Exception) -> str:
    response = exc.response if isinstance(exc, requests.RequestException) else None
    status = response.status_code if response is not None else None
    if status == 404:
        return "resource_not_found"
    if status in (401, 403):
        return "access_denied"
    if status == 429:
        return "throttled"
    return "query_failed"


def usage_status_label(item: dict[str, Any]) -> tuple[str, str]:
    """Reader-facing (label, explanation) for a usage row; explanation is empty when usage was measured."""
    if item["status"] != "Unavailable":
        return item["status"], ""
    return USAGE_UNAVAILABLE_REASONS.get(
        item.get("unavailable_reason") or "query_failed", USAGE_UNAVAILABLE_REASONS["query_failed"],
    )


def metric_failure_detail(exc: Exception) -> str:
    response = exc.response if isinstance(exc, requests.RequestException) else None
    status = response.status_code if response is not None else None
    message = request_error_message(exc)
    if isinstance(exc, requests.RequestException) and status is None:
        message = type(exc).__name__
    if status in (401, 403):
        action = "Check identity permissions for Microsoft.Insights/metricDefinitions/read and metrics/read."
    elif status == 404:
        action = (
            "The resource may have been deleted/moved, or its metric namespace may be unavailable. "
            "Historical charges do not prove that the resource still exists."
        )
    elif status == 429:
        action = "Azure Monitor throttled the query after retries; wait for its retry delay before rescanning."
    elif status == 400:
        action = "Check metric names, supported aggregations, time grain and namespace in Azure Monitor."
    else:
        action = "Check Azure Monitor metric availability, retention and service health; retry transient failures."
    return f"{message}. {action} Missing evidence is not zero usage."


def metric_coverage_detail(metrics: list[str] | tuple[str, ...], totals: dict[str, MetricEvidence], days: int) -> str:
    details = []
    for name in metrics:
        item = totals.get(name)
        if item is None:
            details.append(f"{name}: metric absent from response, coverage=0/{days} days")
        elif item.unavailable_reason:
            details.append(f"{name}: {item.unavailable_reason}; coverage={item.covered_days}/{days} days")
        elif item.covered_days < days:
            details.append(
                f"{name}: coverage={item.covered_days}/{days} days; missing/null {item.aggregation} buckets "
                f"at {item.interval} time grain or incomplete time series; "
                f"numeric bucket timestamps observed={item.observed_points}"
            )
    return (
        "; ".join(details)
        + ". Check Azure Monitor for numeric samples, supported aggregation/time grain and retention; "
        "missing/null data is not zero usage."
    ) if details else "All required metrics have complete daily coverage."


def metric_totals(
    client: ArmClient, resource_id: str, metrics: list[str], start: datetime, end: datetime,
    aggregations: dict[str, str] | None = None,
    interval: str = "P1D",
) -> dict[str, MetricEvidence]:
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    if end <= start or any(value.time() != datetime.min.time() for value in (start, end)):
        raise ValueError("Metrics require a nonempty window of complete UTC days")
    expected_days = {start + timedelta(days=offset) for offset in range((end - start).days)}
    step = {"P1D": timedelta(days=1), "PT1H": timedelta(hours=1)}[interval]
    points_per_day = timedelta(days=1) // step
    expected_points = {day + step * offset for day in expected_days for offset in range(points_per_day)}
    path = quote(resource_id, safe="/")
    start_utc = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_utc = end.strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {
        "api-version": "2018-01-01",
        "timespan": f"{start_utc}/{end_utc}",
        "interval": interval,
        "autoAdjustTimegrain": "false",
        "validateDimensions": "false",
    }
    grouped: dict[str, list[str]] = {}
    for name in metrics:
        aggregation = (aggregations or {}).get(name, "Total")
        grouped.setdefault(aggregation, []).append(name)
    totals: dict[str, MetricEvidence] = {}
    for aggregation, names in grouped.items():
        response = client.request(
            "GET", f"{ARM}{path}/providers/microsoft.insights/metrics",
            params={**params, "metricnames": ",".join(names), "aggregation": aggregation},
        ).json()
        if response.get("interval") != interval:
            raise ValueError("Metrics did not return the requested interval")
        for metric in response.get("value", []):
            name = metric.get("name", {}).get("value")
            if name not in names:
                continue
            if metric.get("errorCode", "Success") != "Success":
                totals[name] = MetricEvidence(
                    0, 0, len(expected_days), aggregation, interval,
                    unavailable_reason=(
                        f"Azure Monitor metric error: {metric['errorCode']}; "
                        f"{str(metric.get('errorMessage', 'No provider detail returned'))[:1000]}"
                    ),
                )
                continue
            observed = 0.0
            last_nonzero_at: datetime | None = None
            series_coverage: list[set[datetime]] = []
            for series in metric.get("timeseries", []):
                covered: set[datetime] = set()
                for point in series.get("data", []):
                    value = point.get(aggregation.lower())
                    if value is None:
                        continue
                    timestamp = datetime.fromisoformat(point["timeStamp"])
                    if timestamp.utcoffset() is None or timestamp not in expected_points:
                        continue
                    numeric = float(value)
                    if not math.isfinite(numeric):
                        raise ValueError(f"Non-finite metric value for {name}")
                    observed += abs(numeric)
                    if numeric != 0 and (last_nonzero_at is None or timestamp > last_nonzero_at):
                        last_nonzero_at = timestamp
                    covered.add(timestamp)
                series_coverage.append(covered)
            common_points = set.intersection(*series_coverage) if series_coverage else set()
            complete_days = {
                day for day in expected_days
                if all(day + step * offset in common_points for offset in range(points_per_day))
            }
            totals[name] = MetricEvidence(
                observed, len(complete_days), len(expected_days), aggregation, interval, last_nonzero_at,
                observed_points=len(set.union(*series_coverage)) if series_coverage else 0,
                last_day_covered=end - timedelta(days=1) in complete_days,
            )
    return totals


def summarize_activity(
    rule: MetricRule, metrics: tuple[str, ...], totals: dict[str, MetricEvidence], expected_days: int
) -> ActivityObservation:
    missing = [name for name in metrics if name not in totals]
    covered_days = min((totals[name].covered_days if name in totals else 0 for name in metrics), default=0)
    last_nonzero_at = max(
        (item.last_nonzero_at for item in totals.values() if item.last_nonzero_at is not None),
        default=None,
    )
    precision = "hour" if rule.interval == "PT1H" else "day"
    signal = f"{rule.activity_kind} via Azure Monitor metrics: {', '.join(metrics)}"
    coverage = f"minimum daily coverage={covered_days}/{expected_days} days"
    if last_nonzero_at is not None:
        timestamp = last_nonzero_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return ActivityObservation(
            timestamp,
            signal,
            f"Latest observed nonzero {precision} bucket in the {expected_days}-day window; {coverage}",
            covered_days,
            expected_days,
        )
    if not missing and covered_days == expected_days:
        return ActivityObservation(
            f"Not observed in last {expected_days} days",
            signal,
            f"No nonzero {precision} bucket observed in {expected_days} complete days; full daily coverage",
            covered_days,
            expected_days,
        )
    return ActivityObservation(
        ACTIVITY_INCOMPLETE,
        signal,
        f"No nonzero bucket observed, but {coverage}; missing evidence cannot prove inactivity. "
        + metric_coverage_detail(metrics, totals, expected_days),
        covered_days,
        expected_days,
    )


def http_status(exc: Exception) -> int | None:
    response = exc.response if isinstance(exc, requests.RequestException) else None
    return response.status_code if response is not None else None


def not_found_assessment(rule: MetricRule, detail: str, start: datetime, end: datetime) -> Assessment:
    return Assessment(
        NOT_FOUND,
        f"Azure Monitor returned HTTP 404 for {rule.label}: the resource no longer exists or was moved, "
        f"although it was billed in the window. {detail}",
        "Not assessed",
        "Resource not found; check whether its charges have stopped",
        ActivityObservation(ACTIVITY_NOT_FOUND, f"{rule.activity_kind}: {rule.label}", detail, 0, (end - start).days),
    )


def assess(
    client: ArmClient, resource_id: str, resource_type: str, start: datetime, end: datetime,
    usage: dict[str, Any] | None = None,
) -> Assessment:
    rule = RULES.get(resource_type.casefold())
    if not rule:
        return Assessment(
            "Unknown",
            f"No validated resource-specific idle rule for {resource_type}. "
            "Review service-specific metrics/diagnostic logs; unsupported does not mean idle.",
            "Not assessed",
            "The resource type lacks a validated idle rule; usage-only signals cannot prove idleness",
            ActivityObservation(
                signal=usage["signal"] if usage else NO_USAGE_SIGNAL,
                evidence=usage["evidence"] if usage else
                f"No validated activity evidence for {resource_type}; inspect service-specific metrics/logs.",
            ),
        )
    try:
        if usage is None:
            definitions = metric_definitions(client, resource_id)
            selected = resolve_metrics(definitions, rule)
            unavailable = missing_metric_detail(definitions, rule) if not selected else ""
        else:
            selected = usage.get("required_metrics")
            unavailable = usage["evidence"]
            if not selected and usage.get("error_status") == 404:
                return not_found_assessment(rule, unavailable, start, end)
        if not selected:
            return Assessment(
                "Unknown",
                f"{rule.label}: {unavailable}",
                "Not assessed",
                "Required usage evidence is unavailable",
                ActivityObservation(
                    ACTIVITY_NOT_PUBLISHED,
                    f"{rule.activity_kind}: {rule.label}",
                    unavailable,
                    0,
                    (end - start).days,
                ),
            )
        preferred_names: list[str] = []
        if usage is None:
            preferred = resolve_preferred(definitions, rule)
            preferred_names = list(preferred)
            aggregations = dict(zip(selected, rule.aggregations or ("Total",) * len(selected), strict=True))
            queried = list(dict.fromkeys([*selected, *preferred]))
            all_totals = metric_totals(
                client, resource_id, queried, start, end, {**preferred, **aggregations}, rule.interval,
            )
            selected, preferred_used = decisive_metrics(selected, preferred_names, all_totals)
            totals = {name: all_totals[name] for name in selected if name in all_totals}
        else:
            preferred_names = [
                name for name in usage["metrics"]
                if any(name.casefold() == alias.casefold() for group in rule.preferred for alias in group)
            ]
            preferred_used = bool(preferred_names) and set(selected) == set(preferred_names)
            totals = {
                name: MetricEvidence(
                    value["observed_sum"], value["covered_days"], value["expected_days"],
                    value["aggregation"], value["interval"],
                    datetime.fromisoformat(value["last_nonzero_at"]) if value["last_nonzero_at"] else None,
                    value.get("unavailable_reason", ""),
                    value.get("observed_points", 0),
                )
                for name, value in usage["metrics"].items() if name in selected
            }
        metrics = tuple(selected)
        activity = summarize_activity(rule, metrics, totals, (end - start).days)
        missing = [name for name in selected if name not in totals]
        evidence = preferred_note(rule, preferred_names, preferred_used) + "; ".join(
            f"{name}: sum({item.interval} {item.aggregation})={item.total:.3f}, coverage={item.covered_days}/{item.expected_days} days"
            for name, item in totals.items()
        )
        if usage is not None and usage["status"] == "Unavailable":
            evidence = usage["evidence"] + "; " + evidence
        if missing:
            evidence += "; Missing metrics: " + ", ".join(missing)
        if missing or any(item.covered_days != item.expected_days or item.unavailable_reason for item in totals.values()):
            evidence += "; " + metric_coverage_detail(selected, totals, (end - start).days)
        if any(item.total > 0 for item in totals.values()):
            return Assessment(
                "Active", evidence, "Low", "At least one required usage metric is nonzero", activity, metrics
            )
        if missing or any(item.covered_days != item.expected_days for item in totals.values()):
            coverage = min(
                (
                    totals[name].covered_days / totals[name].expected_days
                    if name in totals and totals[name].expected_days else 0
                )
                for name in selected
            )
            if coverage >= 0.9:
                likelihood = "High"
            elif coverage >= 0.5:
                likelihood = "Medium"
            elif coverage > 0:
                likelihood = "Low"
            else:
                likelihood = "Not assessed"
            observed_zero = any(item.covered_days or item.observed_points for item in totals.values()) and not any(
                item.unavailable_reason for item in totals.values()
            ) and (usage is None or usage["status"] != "Unavailable")
            return Assessment(
                ZERO_USAGE_INCOMPLETE if observed_zero else "Unknown",
                "Incomplete daily coverage. " + evidence,
                likelihood,
                f"Observed usage is zero with {coverage:.0%} minimum required-metric coverage; 100% is required for idle",
                activity,
                metrics,
            )
        return Assessment(
            "Idle candidate",
            evidence,
            "High",
            "All required usage metrics are zero with full coverage",
            activity,
            metrics,
        )
    except Exception as exc:
        LOG.warning(
            "Metric classification failed for %s: %s", resource_id, exc,
            exc_info=not isinstance(exc, EXPECTED_ERRORS),
        )
        if http_status(exc) == 404:
            return not_found_assessment(rule, metric_failure_detail(exc), start, end)
        return Assessment(
            "Unknown",
            f"Metric query failed for {rule.label}, window {start.isoformat()} to {end.isoformat()} "
            f"(exclusive): {metric_failure_detail(exc)}",
            "Not assessed",
            "Usage evidence could not be queried",
            ActivityObservation(
                ACTIVITY_QUERY_FAILED, f"{rule.activity_kind}: {rule.label}", metric_failure_detail(exc),
                0, (end - start).days,
            ),
        )


def classify(client: ArmClient, resource_id: str, resource_type: str, start: datetime, end: datetime) -> tuple[str, str]:
    result = assess(client, resource_id, resource_type, start, end)
    return result.classification, result.evidence


def observe_activity_history(
    client: ArmClient,
    resource_id: str,
    resource_type: str,
    metrics: tuple[str, ...] | None,
    end: datetime,
    days: int = 90,
) -> ActivityObservation:
    rule = RULES.get(resource_type.casefold()) or ACTIVITY_RULES.get(resource_type.casefold())
    if not rule:
        return ActivityObservation()
    start = end - timedelta(days=days)
    try:
        if metrics is None:
            definitions = metric_definitions(client, resource_id)
            selected = resolve_metrics(definitions, rule)
            if not selected:
                return ActivityObservation(
                    ACTIVITY_NOT_PUBLISHED,
                    f"{rule.activity_kind}: {rule.label}",
                    missing_metric_detail(definitions, rule),
                    0,
                    days,
                )
            metrics = tuple(selected)
        if not metrics:
            return ActivityObservation()
        aggregations = aggregations_for(rule, metrics)
        totals: dict[str, MetricEvidence] = {}
        chunk_start = start
        while chunk_start < end:
            chunk_end = min(chunk_start + timedelta(days=30), end)
            chunk = metric_totals(
                client, resource_id, list(metrics), chunk_start, chunk_end, aggregations, rule.interval
            )
            for name, item in chunk.items():
                previous = totals.get(name)
                if previous is None:
                    totals[name] = item
                    continue
                last_nonzero_at = max(
                    (
                        timestamp for timestamp in (previous.last_nonzero_at, item.last_nonzero_at)
                        if timestamp is not None
                    ),
                    default=None,
                )
                totals[name] = MetricEvidence(
                    previous.total + item.total,
                    previous.covered_days + item.covered_days,
                    previous.expected_days + item.expected_days,
                    item.aggregation,
                    item.interval,
                    last_nonzero_at,
                    "; ".join(filter(None, (previous.unavailable_reason, item.unavailable_reason))),
                    previous.observed_points + item.observed_points,
                    item.last_day_covered,
                )
            chunk_start = chunk_end
        return summarize_activity(rule, metrics, totals, days)
    except Exception as exc:
        LOG.warning(
            "Historical activity query failed for %s: %s", resource_id, exc,
            exc_info=not isinstance(exc, EXPECTED_ERRORS),
        )
        signal = (
            f"{rule.activity_kind} via Azure Monitor metrics: {', '.join(metrics)}"
            if metrics else f"{rule.activity_kind}: {rule.label}"
        )
        return ActivityObservation(
            ACTIVITY_QUERY_FAILED,
            signal,
            f"{days}-day activity history could not be queried ({type(exc).__name__}); "
            f"window {start.isoformat()} to {end.isoformat()} (exclusive). {metric_failure_detail(exc)}",
            0,
            days,
        )


def idle_likelihood_from_activity(activity: ActivityObservation, end: datetime) -> tuple[str, str]:
    if (
        activity.last_observed_at.startswith("Not observed")
        and activity.expected_days > 0
        and activity.covered_days == activity.expected_days
    ):
        return "High", f"No nonzero usage observed with complete {activity.expected_days}-day coverage"
    try:
        last_observed_at = datetime.fromisoformat(activity.last_observed_at.replace("Z", "+00:00"))
    except ValueError:
        return "Not assessed", "No complete resource-specific activity evidence is available"
    age_days = max(0, (end.astimezone(timezone.utc).date() - last_observed_at.date()).days)
    if age_days <= 30:
        return "Low", f"Nonzero usage was observed {age_days} days ago"
    if activity.covered_days != activity.expected_days:
        return "Medium", f"Last observed usage was {age_days} days ago, but history coverage is incomplete"
    if age_days <= 60:
        return "Medium", f"Last observed nonzero usage was {age_days} days ago"
    return "High", f"Last observed nonzero usage was {age_days} days ago with complete history coverage"


def enrich_activity_history(
    client: ArmClient,
    targets: list[tuple[Finding, tuple[str, ...] | None]],
    end: datetime,
    days: int = 90,
) -> None:
    if not targets:
        return
    LOG.info("Enriching %d non-active resources with %d-day usage history", len(targets), days)
    for completed, (finding, metrics) in enumerate(targets, start=1):
        activity = observe_activity_history(
            client, finding.resource_id, finding.resource_type, metrics, end, days
        )
        finding.last_observed_activity_at = activity.last_observed_at
        finding.activity_signal = activity.signal
        finding.activity_observation = activity.evidence
        if finding.classification in ("Unknown", ZERO_USAGE_INCOMPLETE):
            finding.idle_likelihood, finding.likelihood_basis = idle_likelihood_from_activity(activity, end)
        if completed % 10 == 0 or completed == len(targets):
            LOG.info("Usage-history progress: %d/%d resources", completed, len(targets))


def resource_name(resource_id: str) -> str:
    return resource_id.rstrip("/").split("/")[-1]


def subscription_resources(client: ArmClient, subscription_id: str) -> list[dict[str, Any]]:
    path = f"/subscriptions/{subscription_id}/resources"
    url = f"{ARM}{path}?api-version=2021-04-01&$expand=createdTime"
    resources: list[dict[str, Any]] = []
    visited: set[str] = set()
    while url:
        if url in visited:
            raise RuntimeError("Resource inventory returned a repeated pagination URL")
        visited.add(url)
        result = client.request("GET", url).json()
        if not isinstance(result, dict) or not isinstance(result.get("value"), list):
            raise ValueError("Resource inventory returned an invalid response")
        for resource in result["value"]:
            if not isinstance(resource, dict) or not all(
                isinstance(resource.get(field), str) and resource[field] for field in ("id", "type")
            ):
                raise ValueError("Resource inventory returned an invalid resource")
            if not resource["id"].casefold().startswith(f"/subscriptions/{subscription_id}/".casefold()):
                raise ValueError("Resource inventory returned a resource from another subscription")
            resources.append(resource)
        url = result.get("nextLink")
        if url and not url.startswith(f"{ARM}{path}?"):
            raise RuntimeError("Resource inventory returned an unexpected pagination URL")
    return resources


def resource_costs(rows: list[dict[str, Any]]) -> dict[str, float]:
    costs: dict[str, float] = {}
    for row in rows:
        key = str(row.get("ResourceId", "") or "").casefold()
        if key:
            costs[key] = costs.get(key, 0.0) + float(row.get("Cost", 0) or 0)
    return costs


def high_usage_resources(usage: list[dict[str, Any]]) -> set[str]:
    """Resource IDs whose nonzero usage is in the top quarter of any metric for their type in this subscription."""
    groups: dict[tuple[str, str], list[tuple[float, str]]] = {}
    for item in usage:
        for metric, evidence in item["metrics"].items():
            groups.setdefault((item["resource_type"].casefold(), metric.casefold()), []).append(
                (float(evidence["observed_sum"]), item["resource_id"].casefold())
            )
    high: set[str] = set()
    for values in groups.values():
        ranked = sorted((value for value, _ in values), reverse=True)
        cutoff = ranked[math.ceil(len(ranked) * REPOSITORY_SEARCH_USAGE_TOP_FRACTION) - 1]
        high.update(resource_id for value, resource_id in values if value > 0 and value >= cutoff)
    return high


def list_usage(
    client: ArmClient,
    subscription_id: str,
    start: datetime,
    end: datetime,
    searcher: RepositorySearcher,
    costs: dict[str, float] | None = None,
    search_repositories: bool = True,
) -> list[dict[str, Any]]:
    """List resource-specific usage for every resource; search repositories for costly, heavily used ones.

    With ``costs`` (30-day cost by case-folded resource ID), repository search is limited to resources costing more
    than REPOSITORY_SEARCH_MIN_COST_USD whose usage is in the top quarter for their type; otherwise every resource
    is searched.
    """
    usage: list[dict[str, Any]] = []
    resources = subscription_resources(client, subscription_id)
    LOG.info("Listing usage for %d resources in %s", len(resources), subscription_id)
    for completed, resource in enumerate(resources, start=1):
        resource_id = resource["id"]
        resource_type = resource["type"]
        name = resource.get("name") or resource_name(resource_id)
        item: dict[str, Any] = {
            "subscription_id": subscription_id,
            "resource_id": resource_id,
            "resource_name": name,
            "resource_type": resource_type,
            "created_time": resource.get("createdTime"),
            "status": "Unavailable",
            "unavailable_reason": "not_tracked",
            "signal": "No resource-specific usage rule",
            "metrics": {},
            "required_metrics": [],
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "evidence": (
                f"Unsupported usage metrics for {resource_type}: no resource-specific usage rule. "
                "Inspect service-specific metrics/diagnostic logs or the parent resource for child/supporting "
                "resources. This does not mean zero transactions; not every resource exposes a request counter."
            ),
        }
        rule = RULES.get(resource_type.casefold()) or ACTIVITY_RULES.get(resource_type.casefold())
        if rule:
            item["signal"] = f"{rule.activity_kind}: {rule.label}"
            try:
                definitions = metric_definitions(client, resource_id)
                selected = resolve_metrics(definitions, rule)
                if not selected:
                    item["unavailable_reason"] = "metrics_not_published"
                    item["evidence"] = missing_metric_detail(definitions, rule)
                else:
                    aggregations = dict(zip(selected, rule.aggregations or ("Total",) * len(selected), strict=True))
                    preferred = resolve_preferred(definitions, rule)
                    queried = list(dict.fromkeys([*selected, *preferred]))
                    totals = metric_totals(
                        client, resource_id, queried, start, end, {**preferred, **aggregations}, rule.interval,
                    )
                    for metric, evidence in totals.items():
                        item["metrics"][metric] = {
                            "observed_sum": evidence.total,
                            "aggregation": evidence.aggregation,
                            "interval": evidence.interval,
                            "covered_days": evidence.covered_days,
                            "expected_days": evidence.expected_days,
                            "last_nonzero_at": (
                                evidence.last_nonzero_at.isoformat()
                                if evidence.last_nonzero_at else None
                            ),
                            "unavailable_reason": evidence.unavailable_reason,
                            "observed_points": evidence.observed_points,
                            "last_day_covered": evidence.last_day_covered,
                        }
                    selected, preferred_used = decisive_metrics(selected, list(preferred), totals)
                    item["required_metrics"] = selected
                    decisive = {name: totals[name] for name in selected if name in totals}
                    complete = len(decisive) == len(selected) and all(
                        evidence.covered_days == evidence.expected_days for evidence in decisive.values()
                    )
                    usable = any(
                        evidence.observed_points or evidence.covered_days or evidence.total
                        for evidence in decisive.values()
                    )
                    item["status"] = "Complete" if complete else ("Partial" if usable else "Unavailable")
                    item["unavailable_reason"] = "no_data" if item["status"] == "Unavailable" else ""
                    item["evidence"] = preferred_note(rule, list(preferred), preferred_used) + (
                        "Observed sums per metric, not a subscription-wide transaction total. "
                        "Sums of Average buckets are workload/rate proxies, not transaction counts. "
                        "Missing buckets are unknown, not zero."
                    )
                    if not complete:
                        item["evidence"] += " " + metric_coverage_detail(selected, decisive, (end - start).days)
            except Exception as exc:
                LOG.warning(
                    "Usage query failed for %s (%s)", resource_id, type(exc).__name__,
                    exc_info=not isinstance(exc, EXPECTED_ERRORS),
                )
                item["unavailable_reason"] = usage_failure_reason(exc)
                item["error_status"] = http_status(exc)
                required = ", ".join("/".join(group) for group in rule.aliases)
                item["evidence"] = (
                    f"Usage query failed for {rule.label} (required: {required}; interval={rule.interval}): "
                    f"{metric_failure_detail(exc)}"
                )
            item["evidence"] += f" Window: {start.isoformat()} to {end.isoformat()} (exclusive), UTC."
        usage.append(item)
        if completed % 50 == 0 or completed == len(resources):
            LOG.info("Usage progress for %s: %d/%d resources", subscription_id, completed, len(resources))
    if search_repositories:
        attach_repository_references(usage, searcher, costs, subscription_id)
    else:
        for item in usage:
            item["sources"] = {
                "status": "Not searched",
                "evidence": "Repository search waits for cost data, which selects the resources to search.",
                "matches": [], "errors": [], "truncated": False,
            }
    return usage


def attach_repository_references(
    usage: list[dict[str, Any]], searcher: RepositorySearcher, costs: dict[str, float] | None, subscription_id: str,
) -> None:
    if costs is None:
        targets = {item["resource_id"].casefold() for item in usage}
    else:
        targets = {
            key for key in high_usage_resources(usage) if costs.get(key, 0.0) > REPOSITORY_SEARCH_MIN_COST_USD
        }
    LOG.info(
        "Searching repository references for %d/%d resources in %s", len(targets), len(usage), subscription_id,
    )
    searched = 0
    for item in usage:
        if item["resource_id"].casefold() not in targets:
            item["sources"] = {
                "status": "Not searched",
                "evidence": (
                    f"Repository search runs only for resources costing more than USD "
                    f"{REPOSITORY_SEARCH_MIN_COST_USD:,.0f} in the window whose usage is in the top "
                    f"{REPOSITORY_SEARCH_USAGE_TOP_FRACTION:.0%} of a metric for their resource type in this "
                    "subscription. Not searching does not mean there are no consumers."
                ),
                "matches": [], "errors": [], "truncated": False,
            }
            continue
        try:
            item["sources"] = searcher.references(item["resource_id"], resource_name(item["resource_id"]))
        except Exception as exc:
            LOG.warning("Repository search failed for %s (%s)", item["resource_id"], type(exc).__name__, exc_info=True)
            item["sources"] = {
                "status": "Unavailable",
                "evidence": "Repository search failed unexpectedly; no match does not mean there are no consumers.",
                "matches": [], "errors": [{"repository": "*", "error": type(exc).__name__}], "truncated": False,
            }
        searched += 1
        if searched % 10 == 0 or searched == len(targets):
            LOG.info("Repository reference progress for %s: %d/%d resources", subscription_id, searched, len(targets))


def render_usage_csv(usage: list[dict[str, Any]]) -> str:
    output = io.StringIO()
    fields = [
        "subscription_id", "resource_id", "resource_name", "resource_type", "status", "signal",
        "metric", "observed_sum", "aggregation", "interval", "covered_days", "expected_days",
        "last_nonzero_at", "unavailable_reason", "observed_points", "last_day_covered", "window_start", "window_end",
        "evidence", "repository_evidence",
    ]
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for item in usage:
        base = {key: item[key] for key in fields if key in item}
        base["repository_evidence"] = json.dumps(item["sources"])
        for metric, evidence in (item["metrics"] or {"": {}}).items():
            writer.writerow({**base, "metric": metric, **evidence})
    return output.getvalue()


FONT_STACK = "'Segoe UI',Arial,Helvetica,sans-serif"
BORDER = "#e1e4e8"
ACCENT = "#0f3d6e"
TEXT = "#24292f"
MUTED = "#57606a"
TH_STYLE = (
    f"background:#f3f5f8;border:1px solid {BORDER};padding:8px 10px;text-align:left;font-weight:600;"
    f"color:{TEXT};font-size:12px"
)
TD_STYLE = (
    f"border:1px solid {BORDER};padding:8px 10px;vertical-align:top;font-size:12px;color:{TEXT};"
    "word-break:break-word;overflow-wrap:anywhere"
)
NOTE_STYLE = f"color:{MUTED};font-size:11px;line-height:1.4"
TONES = {
    "amber": ("#fff4ce", "#7a4b00", "#d29200"),
    "green": ("#dff6dd", "#0e5c0b", "#107c10"),
    "gray": ("#eef0f3", "#3d4650", "#8a8886"),
    "red": ("#fde7e9", "#a4262c", "#d13438"),
    "blue": ("#e8f1fb", ACCENT, "#0f6cbd"),
    "orange": ("#fde5d2", "#8a3700", "#ca5010"),
    "purple": ("#efe6fb", "#5c2e91", "#8764b8"),
}
CLASSIFICATION_TONES = {
    "Active": "green", "Idle candidate": "amber", ZERO_USAGE_INCOMPLETE: "orange", NOT_FOUND: "red", "Unknown": "gray",
}


def activity_tone(last_observed: str) -> str:
    if last_observed == ACTIVITY_NOT_FOUND:
        return "red"
    if last_observed.startswith("Not observed"):
        return "amber"
    if last_observed == ACTIVITY_INCOMPLETE:
        return "orange"
    if last_observed.startswith("Unknown"):
        return "purple"
    if last_observed.startswith("Not tracked"):
        return "gray"
    return "green"


def badge(text: str, tone: str) -> str:
    background, color, _ = TONES[tone]
    return (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:10px;background:{background};'
        f'color:{color};font-size:11px;font-weight:600;white-space:nowrap">{html.escape(text)}</span>'
    )


def note(text: str) -> str:
    return f'<span style="{NOTE_STYLE}">{html.escape(text)}</span>'


def money(value: float, currency: str = "USD") -> str:
    return f"{html.escape(currency)} {value:,.2f}"


def heading(text: str, level: int = 3) -> str:
    size, margin = {2: ("18px", "32px 0 6px"), 3: ("15px", "24px 0 8px")}[level]
    return f'<h{level} style="margin:{margin};font-size:{size};color:{ACCENT}">{text}</h{level}>'


def paragraph(text: str, muted: bool = False) -> str:
    style = NOTE_STYLE + ";font-size:12px" if muted else f"font-size:13px;color:{TEXT}"
    return f'<p style="margin:0 0 10px;{style}">{text}</p>'


def portal_link(resource_id: str, label: str) -> str:
    return (
        f'<a href="https://portal.azure.com/#resource{quote(resource_id, safe="/")}" '
        f'style="color:#0f6cbd;text-decoration:none">{html.escape(label)}</a>'
    )


def subscription_link(subscription_id: str, color: str = "#0f6cbd") -> str:
    """Azure portal link to a subscription's overview page, labelled with its ID."""
    return (
        f'<a href="https://portal.azure.com/#resource/subscriptions/{quote(subscription_id, safe="")}/overview" '
        f'style="color:{color};text-decoration:underline">{html.escape(subscription_id)}</a>'
    )


def resource_cell(resource_id: str, name: str, resource_type: str) -> str:
    return f'{portal_link(resource_id, name)}<br>{note(resource_type)}'


def html_table(headers: list[str], rows: list[list[str]], empty: str, right: tuple[int, ...] = ()) -> str:
    head = "".join(
        f'<th style="{TH_STYLE}{";text-align:right" if index in right else ""}">{header}</th>'
        for index, header in enumerate(headers)
    )
    body = "".join(
        "<tr>" + "".join(
            f'<td style="{TD_STYLE}{";text-align:right;white-space:nowrap" if index in right else ""}">{cell}</td>'
            for index, cell in enumerate(row)
        ) + "</tr>"
        for row in rows
    ) or f'<tr><td colspan="{len(headers)}" style="{TD_STYLE};color:{MUTED}">{html.escape(empty)}</td></tr>'
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-collapse:collapse;margin:0 0 8px"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'
    )


def email_page(title: str, subtitle_lines: list[str], body: str) -> str:
    subtitle = "<br>".join(subtitle_lines)
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"></head>
<body style="margin:0;padding:0;background:#f3f5f8">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f5f8"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:1200px;background:#ffffff;border:1px solid {BORDER};font-family:{FONT_STACK};color:{TEXT};font-size:14px;line-height:1.5">
<tr><td style="background:{ACCENT};padding:20px 28px;color:#ffffff;font-family:{FONT_STACK}">
<div style="font-size:11px;letter-spacing:1px;text-transform:uppercase;color:#c7d7ea">RAI subscription monitor</div>
<div style="font-size:22px;font-weight:600;margin-top:4px">{title}</div>
<div style="font-size:13px;margin-top:8px;color:#dfe8f3">{subtitle}</div>
</td></tr>
<tr><td style="padding:8px 28px 28px;font-family:{FONT_STACK}">{body}</td></tr>
<tr><td style="padding:14px 28px;background:#f6f8fa;border-top:1px solid {BORDER};{NOTE_STYLE};font-family:{FONT_STACK}">
Read-only advisory report: no resources were changed. Full JSON/CSV data for this run is in the private <code>reports</code> storage container.
</td></tr>
</table></td></tr></table></body></html>"""


def kpi_tiles(tiles: list[tuple[str, str, str, str]]) -> str:
    """Render (value, label, detail, tone) tiles as an email-safe table row."""
    width = 100 // len(tiles)
    cells = "".join(
        f'<td width="{width}%" valign="top" style="padding:0 6px">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border:1px solid {BORDER};border-top:4px solid {TONES[tone][2]};background:#ffffff">'
        f'<tr><td style="padding:12px 14px">'
        f'<div style="font-size:28px;font-weight:700;line-height:1.1;color:{TEXT}">{value}</div>'
        f'<div style="font-size:13px;font-weight:600;color:{TEXT};margin-top:4px">{label}</div>'
        f'<div style="{NOTE_STYLE};margin-top:2px">{detail}</div></td></tr></table></td>'
        for value, label, detail, tone in tiles
    )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:16px 0 8px">'
        f"<tr>{cells}</tr></table>"
    )


def bar_chart(
    days: list[str], values: list[float], tone: str, label: Callable[[float], str], zero_baseline: bool,
) -> str:
    """Email-safe daily bar chart built from table cells (no images or scripts, so Outlook renders it).

    Counts change little relative to their size, so without ``zero_baseline`` the bars span the observed range;
    the caption states that range so the scale is not misread."""
    low = 0.0 if zero_baseline else min(values, default=0.0)
    high = max(values, default=0.0)
    color = TONES[tone][2]

    def height(value: float) -> int:
        if high <= low:
            return TREND_CHART_HEIGHT // 2 if high > 0 else 0
        scaled = round((value - low) / (high - low) * TREND_CHART_HEIGHT)
        floor = 2 if zero_baseline and value > 0 else (6 if not zero_baseline else 0)
        return max(floor, scaled)

    width = f"{100 / max(1, len(values)):.2f}%"
    cells = "".join(
        f'<td width="{width}" valign="bottom" title="{html.escape(day)}: {html.escape(label(value))}" '
        f'style="padding:0 1px;height:{TREND_CHART_HEIGHT}px;vertical-align:bottom">'
        + (
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td height="{bar}" '
            f'bgcolor="{color}" style="height:{bar}px;background:{color};font-size:0;line-height:0">&nbsp;</td>'
            "</tr></table>" if (bar := height(value)) else ""
        )
        + "</td>"
        for day, value in zip(days, values, strict=True)
    )
    axis = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        + "".join(
            f'<td align="{align}" style="{NOTE_STYLE};padding-top:2px">{html.escape(day[5:])}</td>'
            for align, day in (("left", days[0]), ("center", days[len(days) // 2]), ("right", days[-1]))
        )
        + "</tr></table>"
    ) if days else ""
    scale = f"0 to {label(high)}" if zero_baseline else f"axis {label(low)} to {label(high)}"
    return (
        f'<div style="{NOTE_STYLE};text-align:right">{html.escape(scale)}</div>'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-bottom:1px solid {BORDER};table-layout:fixed"><tr>{cells}</tr></table>{axis}'
    )


def chart_box(title: str, value: str, detail: str, chart: str, tone: str) -> str:
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border:1px solid {BORDER};border-top:4px solid {TONES[tone][2]};background:#ffffff">'
        f'<tr><td style="padding:12px 14px">'
        f'<div style="font-size:13px;font-weight:600;color:{TEXT}">{html.escape(title)}</div>'
        f'<div style="font-size:22px;font-weight:700;line-height:1.2;color:{TEXT};margin-top:2px">{value}</div>'
        f'<div style="{NOTE_STYLE};margin:2px 0 8px">{detail}</div>{chart}</td></tr></table>'
    )


def percent_change(values: list[float], window: int = 7) -> str:
    recent, previous = sum(values[-window:]), sum(values[-2 * window:-window])
    if len(values) < 2 * window or previous <= 0:
        return ""
    return f"{(recent - previous) / previous:+.0%} last {window} days vs the {window} before"


def render_trends_html(trends: dict[str, Any] | None) -> str:
    """Three 30-day charts: daily subscription cost, resource-group count and resource count."""
    if not trends or not trends.get("days"):
        return ""
    days = trends["days"]
    span = f"{days[0]} to {days[-1]} UTC"
    boxes: list[str] = []
    cost = trends.get("cost") or {}
    if "daily" in cost:
        series, currency = cost["daily"], cost["currency"]
        change = percent_change(series)
        boxes.append(chart_box(
            "Daily cost (whole subscription)", f"{html.escape(currency)} {cost['total']:,.0f}",
            html.escape(
                f"Total over {len(days)} days, all charges; average {money(cost['total'] / len(days), currency)}/day"
                + (f"; {change}" if change else "") + "."
            ),
            bar_chart(days, series, "blue", lambda value: money(value, currency), zero_baseline=True), "blue",
        ))
    else:
        boxes.append(chart_box(
            "Daily cost (whole subscription)", "n/a",
            html.escape(f"Cost trend unavailable: {cost.get('error', 'not collected')}."), "", "gray",
        ))
    inventory = trends.get("inventory") or {}
    for key, title, tone, created_key, deleted_key in (
        ("resourceGroups", "Resource groups", "purple", "createdResourceGroups", "deletedResourceGroups"),
        ("resources", "Resources", "green", "createdResources", "deletedResources"),
    ):
        series = inventory.get(key)
        if not series:
            boxes.append(chart_box(
                title, "n/a", html.escape(f"Count trend unavailable: {inventory.get('error', 'not collected')}."),
                "", "gray",
            ))
            continue
        detail = (
            f"{series[0]:,} on {days[0]}, {series[-1]:,} on {days[-1]}; "
            f"{inventory[created_key]:,} created and {inventory[deleted_key]:,} deleted in the window."
        )
        if inventory.get("incompleteReason"):
            detail += f" Approximate: {inventory['incompleteReason']}."
        boxes.append(chart_box(
            title, f"{series[-1]:,}", html.escape(detail),
            bar_chart(days, [float(value) for value in series], tone, lambda value: f"{value:,.0f}", zero_baseline=False),
            tone,
        ))
    row = "".join(f'<td width="33%" valign="top" style="padding:0 6px">{box}</td>' for box in boxes)
    return (
        heading(f"30-day trends ({span})")
        + '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:4px 0 6px">'
        + f"<tr>{row}</tr></table>"
        + paragraph(
            "Daily cost is the subscription's actual cost per UTC day from Cost Management, including charges not "
            "tied to a resource; the most recent days can still be incomplete. Resource and resource-group counts "
            "are taken at the end of each UTC day: current resources are dated by their creation time and resources "
            "deleted in the window are added back from the Activity Log. Resources removed only as part of a "
            "resource-group deletion may be missing from earlier days. Hover over a bar for its date and value.",
            muted=True,
        )
    )


def callout(body: str, tone: str) -> str:
    background, _, edge = TONES[tone]
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:12px 0">'
        f'<tr><td style="background:{background};border-left:4px solid {edge};padding:12px 16px;font-size:13px;color:{TEXT}">'
        f"{body}</td></tr></table>"
    )


def bullet_list(items: list[str]) -> str:
    return (
        '<ul style="margin:4px 0 8px;padding-left:20px">'
        + "".join(f'<li style="margin:0 0 6px;font-size:13px;color:{TEXT}">{item}</li>' for item in items)
        + "</ul>"
    )


def linked_name_list(links: list[str], limit: int = 10) -> str:
    """Comma-separated, already-rendered link HTML, truncated with a count of the rest."""
    return ", ".join(links[:limit]) + (f" and {len(links) - limit} more" if len(links) > limit else "")


USAGE_TONES = {"Complete": "green", "Partial": "orange", "Unavailable": "gray"}
USAGE_REASON_TONES = {
    "resource_not_found": "red", "access_denied": "purple", "throttled": "purple", "query_failed": "purple",
}


def usage_tone(item: dict[str, Any]) -> str:
    if item["status"] == "Unavailable":
        return USAGE_REASON_TONES.get(item.get("unavailable_reason") or "query_failed", "gray")
    return USAGE_TONES.get(item["status"], "gray")


def status_legend() -> str:
    entries = (
        ("Active / activity seen", "green"), ("Idle candidate / not observed", "amber"),
        (ZERO_USAGE_INCOMPLETE, "orange"), (NOT_FOUND, "red"),
        ("Metrics unavailable / query failed", "purple"), ("Unknown / not tracked", "gray"),
    )
    return paragraph("Colour key: " + " ".join(badge(text, tone) for text, tone in entries), muted=True)


EMAIL_USAGE_MAX_ROWS = 500


def render_usage_html(
    usage: list[dict[str, Any]], title_prefix: str = "", max_rows: int | None = None,
    full_report_url: str | None = None,
    costs: dict[str, float] | None = None, cost_pending: bool = False,
) -> str:
    # Repository evidence is only useful in email when it found something; full search status and errors
    # remain in the JSON/CSV artifacts. Usage and transaction metrics are always shown.
    show_consumers = any(item["sources"]["matches"] for item in usage)
    show_cost = cost_pending or costs is not None
    rows: list[list[str]] = []
    for item in usage:
        label, explanation = usage_status_label(item)
        metrics = "<br>".join(
            html.escape(
                f"{name}: sum({value['interval']} {value['aggregation']})={value['observed_sum']:,.3f}; "
                f"coverage={value['covered_days']}/{value['expected_days']} days"
            )
            for name, value in item["metrics"].items()
        ) or f"<strong>{html.escape(label)}</strong>: {html.escape(explanation)}"
        row = [
            resource_cell(item["resource_id"], item["resource_name"], item["resource_type"]),
            badge(label, usage_tone(item)),
            html.escape(item["signal"]),
            f'{metrics}<br>{note(item["evidence"])}',
        ]
        if show_cost:
            row.append(
                badge(COST_UNAVAILABLE_LABEL, "gray") if cost_pending
                else money((costs or {}).get(item["resource_id"].casefold(), 0.0))
            )
        if show_consumers:
            sources = item["sources"]
            references = "<br>".join(
                f'<a href="{html.escape(match["url"], quote=True)}" style="color:#0f6cbd;text-decoration:none">'
                f'{html.escape(match["repository"] + ": " + match["path"])}</a>'
                for match in sources["matches"]
            )
            if references and sources["truncated"]:
                references += "<br>Repository results truncated."
            row.append(references)
        rows.append(row)
    consumer_note = (
        "Repository references identify <strong>likely consumers only, not verified request origins</strong>. "
        "No match does not prove that a resource is unused. Actual callers require data-plane diagnostic logs."
        if show_consumers else
        "No likely consumers were found in the configured repositories, so that column is omitted; "
        "search details are in the JSON/CSV report."
    ) + (
        f" Repositories are searched only for resources costing more than USD {REPOSITORY_SEARCH_MIN_COST_USD:,.0f} "
        f"whose usage is in the top {REPOSITORY_SEARCH_USAGE_TOP_FRACTION:.0%} for their resource type."
    )
    headers = ["Resource", "Coverage status", "Signal", "Observed usage"]
    if show_cost:
        headers.append("30d cost")
    if show_consumers:
        headers.append("Likely consumers (repository references)")
    title = "Usage / transactions and likely consumers" if show_consumers else "Usage / transactions"
    coverage_counts = "; ".join(
        f"{status}: {sum(item['status'] == status for item in usage)}"
        for status in ("Complete", "Partial")
    )
    not_measured: dict[str, int] = {}
    for item in usage:
        if item["status"] == "Unavailable":
            label = usage_status_label(item)[0]
            not_measured[label] = not_measured.get(label, 0) + 1
    if not_measured:
        coverage_counts += (
            f"; Not measured: {sum(not_measured.values())} ("
            + ", ".join(f"{label.lower()}: {count}" for label, count in not_measured.items()) + ")"
        )
    zero_count = sum(
        item["status"] == "Complete" and bool(item["metrics"])
        and all(value["observed_sum"] == 0 for value in item["metrics"].values())
        for item in usage
    )
    if max_rows is not None and len(usage) > max_rows:
        location = (
            f'<a href="{html.escape(full_report_url, quote=True)}" style="color:#0f6cbd">full HTML report</a>'
            if full_report_url else "full HTML report"
        )
        table = callout(
            f"The per-resource table ({len(usage):,} rows) is omitted from this email to keep it small and "
            f"deliverable. It is in the {location} and <code>report.usage.csv</code> for this run in the private "
            "reports storage container (storage access required).",
            "blue",
        )
    else:
        table = html_table(headers, rows, "No inventoried resources.", right=(4,) if show_cost else ())
    cost_note = (
        "" if cost_pending else
        " 30d cost is the resource-attributed actual cost in the window; USD 0 can mean no cost row."
        if costs is not None else ""
    )
    return (
        heading(f"{title_prefix}{title}: {len(usage)} resources")
        + paragraph(
            f"{coverage_counts}. Complete zero observed usage: {zero_count}. "
            "Zero usage observations are not automatically idle candidates: a validated idle rule is also required."
        )
        + paragraph(
            "All inventoried resources, including active and low-cost resources. Metrics are separate signals: "
            "do not add requests, messages, bytes or CPU together. Average buckets are not transaction counts. "
            + consumer_note + cost_note,
            muted=True,
        )
        + table
    )


def render_csv(findings: list[Finding]) -> str:
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=list(asdict(findings[0]).keys()) if findings else list(Finding.__annotations__))
    writer.writeheader()
    writer.writerows(asdict(finding) for finding in findings)
    return output.getvalue()


def render_scan_issues_html(scan_issues: list[dict[str, str]] | None) -> str:
    if not scan_issues:
        return ""
    rows = [
        [
            f"{html.escape(issue['subscription_name'])}<br>"
            f'<span style="{NOTE_STYLE}">{subscription_link(issue["subscription_id"])}</span>',
            badge(issue["status"], "red"),
            html.escape(issue["error"]),
            html.escape(issue["action"]),
        ]
        for issue in scan_issues
    ]
    return callout(
        f'<div style="font-size:15px;font-weight:600;color:{TONES["red"][1]};margin-bottom:6px">'
        "This subscription could not be scanned in this run</div>"
        "No report was produced for it, so its resources are <strong>not</strong> covered this time. "
        "The error and the action needed are below."
        '<div style="margin-top:10px">'
        + html_table(["Subscription", "Status", "Error message", "Action needed"], rows, "None.")
        + "</div>",
        "red",
    )


RG_IDLE = "Idle: 0 calls"
RG_ACTIVE = "Active"
RG_NO_EVIDENCE = "No usage evidence"


def resource_group_of(resource_id: str) -> str:
    parts = resource_id.split("/")
    return parts[4] if len(parts) > 4 and parts[3].casefold() == "resourcegroups" else ""


def past_day_activity(item: dict[str, Any], end: datetime) -> str:
    """Classify one inventoried resource for the last complete UTC day: Active, Zero or No evidence."""
    metrics: dict[str, dict[str, Any]] = item.get("metrics") or {}
    day_start = end - timedelta(days=1)
    for value in metrics.values():
        if value.get("last_nonzero_at") and datetime.fromisoformat(value["last_nonzero_at"]) >= day_start:
            return "Active"
    required = item.get("required_metrics") or []
    if required and all(
        name in metrics and not metrics[name].get("unavailable_reason") and metrics[name].get("last_day_covered")
        for name in required
    ):
        return "Zero"
    return "No evidence"


def summarize_resource_groups(usage: list[dict[str, Any]], end: datetime) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for item in usage:
        name = resource_group_of(item["resource_id"]) or "(no resource group)"
        group = groups.setdefault(name.casefold(), {
            "subscription_id": item["subscription_id"], "resource_group": name, "status": RG_NO_EVIDENCE,
            "resources": 0, "zero_calls": 0, "with_calls": 0, "no_evidence": 0,
            "zero_call_resources": [], "active_resources": [],
        })
        group["resources"] += 1
        activity = past_day_activity(item, end)
        if activity == "Active":
            group["with_calls"] += 1
            group["active_resources"].append(item["resource_name"])
        elif activity == "Zero":
            group["zero_calls"] += 1
            group["zero_call_resources"].append(item["resource_name"])
        else:
            group["no_evidence"] += 1
    for group in groups.values():
        if group["with_calls"]:
            group["status"] = RG_ACTIVE
        elif group["zero_calls"]:
            group["status"] = RG_IDLE
    order = {RG_IDLE: 0, RG_NO_EVIDENCE: 1, RG_ACTIVE: 2}
    return sorted(groups.values(), key=lambda group: (order[group["status"]], group["resource_group"].casefold()))


RG_EMPTY = "Empty"


def subscription_resource_groups(client: ArmClient, subscription_id: str) -> list[str]:
    """Names of every resource group in the subscription, including empty ones."""
    return [group["name"] for group in resource_group_inventory(client, subscription_id)]


def resource_group_inventory(client: ArmClient, subscription_id: str) -> list[dict[str, Any]]:
    """Every resource group as {"name", "createdTime"}; createdTime is an ISO string or None."""
    path = f"/subscriptions/{subscription_id}/resourcegroups"
    url = f"{ARM}{path}?api-version=2021-04-01&$expand=createdTime"
    groups: list[dict[str, Any]] = []
    visited: set[str] = set()
    while url:
        if url in visited:
            raise RuntimeError("Resource group listing returned a repeated pagination URL")
        visited.add(url)
        result = client.request("GET", url).json()
        if not isinstance(result, dict) or not isinstance(result.get("value"), list):
            raise ValueError("Resource group listing returned an invalid response")
        for group in result["value"]:
            if not isinstance(group, dict) or not isinstance(group.get("name"), str) or not group["name"]:
                raise ValueError("Resource group listing returned an invalid resource group")
            groups.append({"name": group["name"], "createdTime": group.get("createdTime")})
        url = result.get("nextLink")
        if url and not url.startswith(f"{ARM}{path}?"):
            raise RuntimeError("Resource group listing returned an unexpected pagination URL")
    return groups


def with_empty_groups(
    groups: list[dict[str, Any]], resource_groups: list[str] | None, subscription_id: str,
) -> list[dict[str, Any]]:
    """Append resource groups that contain no inventoried resources, with status Empty."""
    if not resource_groups:
        return groups
    present = {group["resource_group"].casefold() for group in groups}
    empty = [
        {
            "subscription_id": subscription_id, "resource_group": name, "status": RG_EMPTY,
            "resources": 0, "zero_calls": 0, "with_calls": 0, "no_evidence": 0,
            "zero_call_resources": [], "active_resources": [],
        }
        for name in sorted(resource_groups, key=str.casefold) if name.casefold() not in present
    ]
    return groups + empty


def parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def resource_type_of(resource_id: str) -> str:
    """ARM resource type of an ID, e.g. Microsoft.Compute/virtualMachines/extensions; empty when it has none."""
    parts = resource_id.strip("/").split("/")
    lowered = [part.casefold() for part in parts]
    if "providers" not in lowered:
        return ""
    tail = parts[len(lowered) - lowered[::-1].index("providers"):]
    if len(tail) < 3:
        return ""
    return "/".join([tail[0], *tail[1::2][: (len(tail) - 1) // 2]])


def activity_log_events(
    client: ArmClient, subscription_id: str, start: datetime, end: datetime,
) -> list[dict[str, Any]]:
    """Every successful Activity Log (administrative) event in [start, end], across all pages."""
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    path = f"/subscriptions/{subscription_id}/providers/Microsoft.Insights/eventtypes/management/values"
    params: dict[str, str] | None = {
        "api-version": "2015-04-01",
        "$filter": f"eventTimestamp ge '{start:{stamp}}' and eventTimestamp le '{end:{stamp}}' and status eq 'Succeeded'",
        "$select": ACTIVITY_LOG_SELECT,
    }
    url: str | None = f"{ARM}{path}"
    events: list[dict[str, Any]] = []
    visited: set[str] = set()
    while url:
        if url in visited:
            raise RuntimeError("Activity Log returned a repeated pagination URL")
        visited.add(url)
        result = client.request("GET", url, params=params).json()
        params = None
        if not isinstance(result, dict) or not isinstance(result.get("value"), list):
            raise ValueError("Activity Log returned an invalid response")
        events.extend(event for event in result["value"] if isinstance(event, dict))
        url = result.get("nextLink")
        if url and not url.casefold().startswith(f"{ARM}{path}?".casefold()):
            raise RuntimeError("Activity Log returned an unexpected pagination URL")
    return events


def resource_lifecycle(
    client: ArmClient, subscription_id: str, start: datetime, end: datetime,
) -> tuple[dict[str, datetime], dict[str, tuple[str, datetime]], str]:
    """From the Activity Log, the earliest successful create (``statusCode`` Created) and the latest successful delete
    per case-folded resource ID in [start, end], plus a reason when some days could not be read."""
    days: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        days.append((cursor, min(cursor + timedelta(days=1), end)))
        cursor += timedelta(days=1)
    created: dict[str, datetime] = {}
    deleted: dict[str, tuple[str, datetime]] = {}
    failed: list[str] = []
    began = time.monotonic()
    with ThreadPoolExecutor(max_workers=ACTIVITY_LOG_WORKERS) as pool:
        futures = {pool.submit(activity_log_events, client, subscription_id, a, b): a for a, b in days}
        for future in as_completed(futures):
            try:
                events = future.result()
            except Exception as exc:
                LOG.warning(
                    "Activity Log read failed for %s on %s: %s", subscription_id, futures[future].date(),
                    type(exc).__name__, exc_info=not isinstance(exc, EXPECTED_ERRORS),
                )
                failed.append(futures[future].date().isoformat())
                continue
            for event in events:
                operation = event.get("operationName")
                operation = str((operation.get("value") if isinstance(operation, dict) else operation) or "").casefold()
                resource_id = event.get("resourceId")
                timestamp = parse_timestamp(event.get("eventTimestamp"))
                if not isinstance(resource_id, str) or not resource_id or timestamp is None:
                    continue
                key = resource_id.rstrip("/").casefold()
                if operation.endswith("/delete"):
                    if key not in deleted or timestamp > deleted[key][1]:
                        deleted[key] = (resource_id.rstrip("/"), timestamp)
                elif operation.endswith("/write"):
                    properties = event.get("properties")
                    if isinstance(properties, dict) and properties.get("statusCode") == "Created":
                        created[key] = min(created.get(key, timestamp), timestamp)
    LOG.info(
        "Activity Log for %s: %d creates, %d deletes over %d days in %.0fs",
        subscription_id, len(created), len(deleted), len(days), time.monotonic() - began,
    )
    reason = f"Activity Log unreadable for {len(failed)} day(s): {', '.join(sorted(failed)[:5])}" if failed else ""
    return created, deleted, reason


def daily_existence_counts(
    spans: list[tuple[datetime | None, datetime | None]], start: datetime, end: datetime,
) -> list[int]:
    """Items existing at the end of each UTC day; a span is (created or None if unknown, deleted or None)."""
    counts: list[int] = []
    for offset in range((end - start).days):
        day_end = start + timedelta(days=offset + 1)
        counts.append(sum(
            1 for created, removed in spans
            if (created is None or created < day_end) and (removed is None or removed >= day_end)
        ))
    return counts


def inventory_trends(
    subscription_id: str,
    resources: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    created: dict[str, datetime],
    deleted: dict[str, tuple[str, datetime]],
    known_types: set[str],
    start: datetime,
    end: datetime,
    reason: str = "",
) -> dict[str, Any]:
    """Daily resource and resource-group counts: today's inventory dated by createdTime, plus items deleted since the
    window started (dated by their Activity Log create event, or assumed to predate the window). An ID that was
    deleted and later recreated keeps its earlier lifetime. Deleted IDs count only when their type is a known
    inventory or billed type, which excludes role assignments, deployments and similar. The deleted totals cover
    only deletions inside the window, although later deletions still count as existing on every day of it."""
    group_prefix = f"/subscriptions/{subscription_id}/resourcegroups/".casefold()
    current_resources = {item["id"].rstrip("/").casefold(): parse_timestamp(item.get("createdTime")) for item in resources}
    current_groups = {
        group_prefix + group["name"].casefold(): parse_timestamp(group.get("createdTime")) for group in groups
    }
    resource_spans: list[tuple[datetime | None, datetime | None]] = [
        (created_at, None) for created_at in current_resources.values()
    ]
    group_spans: list[tuple[datetime | None, datetime | None]] = [
        (created_at, None) for created_at in current_groups.values()
    ]

    def earlier_lifetime(
        key: str, removed: datetime, current: dict[str, datetime | None],
    ) -> tuple[datetime | None, datetime] | None:
        # For an ID that exists again today, only the lifetime that ended before its recreation is added; without a
        # known recreation time the current item already covers every day.
        if key in current and (current[key] is None or removed >= current[key]):
            return None
        began = created.get(key)
        return (began if began is not None and began < removed else None, removed)

    deleted_resources = deleted_groups = 0
    for key, (resource_id, removed) in deleted.items():
        is_group = key.startswith(group_prefix) and "/" not in key[len(group_prefix):]
        if not is_group and resource_type_of(resource_id).casefold() not in known_types:
            continue
        span = earlier_lifetime(key, removed, current_groups if is_group else current_resources)
        if span is None:
            continue
        (group_spans if is_group else resource_spans).append(span)
        if start <= removed < end:
            if is_group:
                deleted_groups += 1
            else:
                deleted_resources += 1

    def created_in_window(spans: list[tuple[datetime | None, datetime | None]]) -> int:
        return sum(1 for created_at, _ in spans if created_at is not None and start <= created_at < end)

    return {
        "resources": daily_existence_counts(resource_spans, start, end),
        "resourceGroups": daily_existence_counts(group_spans, start, end),
        "createdResources": created_in_window(resource_spans),
        "createdResourceGroups": created_in_window(group_spans),
        "deletedResources": deleted_resources,
        "deletedResourceGroups": deleted_groups,
        "incompleteReason": reason,
    }


def daily_cost_series(rows: list[dict[str, Any]], start: datetime, end: datetime) -> tuple[list[float], str]:
    """Cost per UTC day of the window (days without a cost row are zero) and the currency."""
    totals: dict[str, float] = {}
    currency = "USD"
    for row in rows:
        value = str(row.get("UsageDate", "") or "")
        day = f"{value[:4]}-{value[4:6]}-{value[6:8]}" if value[:8].isdigit() else value[:10]
        totals[day] = totals.get(day, 0.0) + float(row.get("Cost", 0) or 0)
        currency = str(row.get("Currency") or currency)
    days = [(start + timedelta(days=offset)).date().isoformat() for offset in range((end - start).days)]
    return [round(totals.get(day, 0.0), 2) for day in days], currency


def trend_error(exc: Exception) -> str:
    """Reader-facing reason a trend is unavailable; unexpected errors stay in the job log, not the email."""
    if isinstance(exc, CostDataUnavailable):
        return f"{COST_UNAVAILABLE_LABEL} (Cost Management throttled)"
    if http_status(exc) is not None:
        return request_error_message(exc)
    return "could not be retrieved; see the job logs"


def collect_trends(
    client: ArmClient,
    subscription_id: str,
    start: datetime,
    end: datetime,
    usage: list[dict[str, Any]] | None,
    rows: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """30-day daily cost, resource-count and resource-group-count series. Best effort: a failed part is reported as
    unavailable with its reason and never blocks the report."""
    trends: dict[str, Any] = {
        "days": [(start + timedelta(days=offset)).date().isoformat() for offset in range((end - start).days)],
    }
    try:
        daily = cached_cost_rows(client, subscription_id, start, end, budget=COST_FIRST_PASS_BUDGET_SECONDS, daily=True)
        series, currency = daily_cost_series(daily, start, end)
        trends["cost"] = {"daily": series, "currency": currency, "total": round(sum(series), 2)}
    except Exception as exc:
        LOG.warning(
            "Daily cost trend for %s is unavailable: %s", subscription_id, exc,
            exc_info=not isinstance(exc, EXPECTED_ERRORS),
        )
        trends["cost"] = {"error": trend_error(exc)}
    try:
        resources = subscription_resources(client, subscription_id) if usage is None else [
            {"id": item["resource_id"], "type": item["resource_type"], "createdTime": item.get("created_time")}
            for item in usage
        ]
        groups = resource_group_inventory(client, subscription_id)
        known_types = {item["type"].casefold() for item in resources} | {
            str(row.get("ResourceType") or "").casefold() for row in rows or []
        }
        known_types.discard("")
        # Read deletions up to now, not just the window end: a resource deleted since midnight is missing from the
        # current inventory but still existed on every day of the window.
        created, deleted, reason = resource_lifecycle(
            client, subscription_id, start, max(end, datetime.now(timezone.utc)),
        )
        trends["inventory"] = inventory_trends(
            subscription_id, resources, groups, created, deleted, known_types, start, end, reason,
        )
    except Exception as exc:
        LOG.warning(
            "Resource count trend for %s is unavailable: %s", subscription_id, exc,
            exc_info=not isinstance(exc, EXPECTED_ERRORS),
        )
        trends["inventory"] = {"error": trend_error(exc)}
    return trends


def resource_group_link(group: dict[str, Any]) -> str:
    return rg_link(group["subscription_id"], group["resource_group"])


def rg_link(subscription_id: str, resource_group: str, bold: bool = False) -> str:
    """Azure portal link to a resource group; plain text when the group is unknown."""
    if not subscription_id or not resource_group:
        return html.escape(resource_group)
    label = f"<strong>{html.escape(resource_group)}</strong>" if bold else html.escape(resource_group)
    return (
        f'<a href="https://portal.azure.com/#resource/subscriptions/{quote(subscription_id, safe="")}'
        f'/resourceGroups/{quote(resource_group, safe="")}" style="color:#0f6cbd;text-decoration:none">{label}</a>'
    )


def subscription_of(resource_id: str) -> str:
    parts = resource_id.split("/")
    return parts[2] if len(parts) > 2 and parts[1].casefold() == "subscriptions" else ""


def render_idle_resource_groups_html(groups: list[dict[str, Any]], end: datetime) -> str:
    day = (end - timedelta(days=1)).date()
    idle = [group for group in groups if group["status"] == RG_IDLE]
    rows = [
        [
            resource_group_link(group), str(group["resources"]), str(group["zero_calls"]), str(group["no_evidence"]),
            html.escape(", ".join(group["zero_call_resources"])),
        ]
        for group in idle
    ]
    return (
        heading(f"Idle resource groups on {day} (UTC): {len(idle)} of {len(groups)}")
        + paragraph(
            "Every resource with a usage metric observed <strong>0 calls</strong> that day with complete telemetry, "
            "and none observed activity. Resources without a usage metric (for example NICs, disks, IPs) do not "
            "block idle status; they are counted under <em>No usage evidence</em>.",
            muted=True,
        )
        + html_table(
            ["Resource group", "Resources", "0 calls", "No usage evidence", "Resources with 0 calls"],
            rows, "No resource group was idle on this day.", right=(1, 2, 3),
        )
    )


IDLE_CANDIDATE_REMINDER = (
    "<strong>Reminder: be careful before deleting anything.</strong> No usage in the last 30 days does not mean "
    "a resource is unneeded. It may back a preview feature, a seasonal or on-demand workload, disaster recovery, "
    "or another useful feature that simply was not exercised in this window. Confirm with the owner and check "
    "dependencies and retained data before any deletion."
)


FINDING_HEADERS = [
    "Status", "Idle likelihood", "30d cost", "Resource", "Resource group",
    "Last observed activity (UTC) / 90d activity observation", "30d usage evidence",
]


COST_UNAVAILABLE_LABEL = "HTTP 429"


def cost_cell(cost: float, currency: str, cost_pending: bool) -> str:
    """30-day cost, or an HTTP 429 marker when Cost Management throttled this run."""
    return badge(COST_UNAVAILABLE_LABEL, "gray") if cost_pending else money(cost, currency)


def finding_rows(items: list[Finding], cost_pending: bool = False) -> list[list[str]]:
    return [
        [
            badge(item.classification, CLASSIFICATION_TONES.get(item.classification, "gray")),
            f"<strong>{html.escape(item.idle_likelihood)}</strong><br>{note(item.likelihood_basis)}",
            cost_cell(item.cost, item.currency, cost_pending),
            resource_cell(item.resource_id, item.resource_name, item.resource_type),
            rg_link(subscription_of(item.resource_id), item.resource_group),
            f"{badge(item.last_observed_activity_at, activity_tone(item.last_observed_activity_at))}"
            f"<br>{note(item.activity_signal)}<br>{note(item.activity_observation)}",
            note(item.evidence),
        ]
        for item in items
    ]


def render_html(
    findings: list[Finding], start: datetime, end: datetime, threshold: float,
    subscription: SubscriptionConfig | None = None,
    usage: list[dict[str, Any]] | None = None,
    usage_max_rows: int | None = None,
    full_report_url: str | None = None,
    costs: dict[str, float] | None = None,
    cost_pending: str = "",
    resource_groups: list[str] | None = None,
    trends: dict[str, Any] | None = None,
) -> str:
    """Render the report. ``cost_pending`` (a reason) renders a report classified from usage alone, with costs
    shown as HTTP 429 and every resource in scope (the cost threshold cannot be applied). No follow-up is sent."""
    def in_scope(item: Finding) -> bool:
        return bool(cost_pending) or meets_cost_threshold(item.cost, threshold)

    idle_findings = [item for item in findings if item.classification == "Idle candidate" and in_scope(item)]
    unknown_findings = [
        item for item in findings
        if item.classification in REVIEW_CLASSIFICATIONS and in_scope(item)
    ]
    idle_findings.sort(key=lambda item: item.cost, reverse=True)
    unknown_findings.sort(key=lambda item: item.cost, reverse=True)
    groups = summarize_resource_groups(usage, end) if usage is not None else None
    if groups is not None:
        groups = with_empty_groups(groups, resource_groups, subscription.id if subscription else "")
    idle_groups = [group for group in groups or [] if group["status"] == RG_IDLE]
    day = (end - timedelta(days=1)).date()
    currency = next((item.currency for item in findings), "USD")
    idle_cost = sum(item.cost for item in idle_findings)
    unknown_cost = sum(item.cost for item in unknown_findings)
    review_breakdown = ", ".join(
        f"{count} {name}" for name in REVIEW_CLASSIFICATIONS
        if (count := sum(item.classification == name for item in unknown_findings))
    )
    threshold_text = "No minimum cost" if threshold == 0 else f"Cost threshold: &gt; USD {threshold:,.2f}"

    tiles = [
        (
            str(len(idle_groups)) if groups is not None else "n/a", "Idle resource groups",
            f"0 calls on {day} UTC, of {len(groups)} groups" if groups is not None else "Usage collection is disabled",
            "amber",
        ),
        (str(len(idle_findings)), "Idle candidates", f"{money(idle_cost, currency)} over 30 days", "amber"),
        (
            str(len(unknown_findings)), "Needs review",
            f"{money(unknown_cost, currency)} over 30 days" + (f"; {review_breakdown}" if review_breakdown else ""),
            "gray",
        ),
    ]
    if cost_pending:
        tiles[1:3] = [
            (str(len(idle_findings)), "Idle candidates", "Usage only", "amber"),
            (
                str(len(unknown_findings)), "Needs review",
                f"{review_breakdown}; usage only" if review_breakdown else "Usage only",
                "gray",
            ),
        ]
    group_counts = {
        status: sum(group["status"] == status for group in groups or [])
        for status in (RG_ACTIVE, RG_IDLE, RG_NO_EVIDENCE, RG_EMPTY)
    }
    group_breakdown = (
        f"{group_counts[RG_ACTIVE]} active, {group_counts[RG_IDLE]} idle, "
        f"{group_counts[RG_NO_EVIDENCE]} no usage evidence"
        + (f", {group_counts[RG_EMPTY]} empty" if resource_groups is not None else "")
    )
    if groups is not None:
        tiles.insert(0, (str(len(groups)), "Resource groups", f"Current: {group_breakdown}", "blue"))
    elif resource_groups is not None:
        tiles.insert(0, (str(len(resource_groups)), "Resource groups", "Current count", "blue"))
    if usage is not None:
        active = sum(past_day_activity(item, end) == "Active" for item in usage)
        tiles.append((str(len(usage)), "Resources inventoried", f"{active} with calls on {day} UTC", "blue"))
    else:
        tiles.append((str(len(findings)), "Resources over threshold", threshold_text, "blue"))
    trend_cost = (trends or {}).get("cost") or {}
    if "total" in trend_cost:
        tiles.insert(0, (
            f"{html.escape(trend_cost['currency'])} {trend_cost['total']:,.0f}", "Subscription cost",
            f"All charges, last {len(trend_cost['daily'])} days", "blue",
        ))

    takeaways: list[str] = []
    if groups is not None:
        empty_groups = [group for group in groups if group["status"] == RG_EMPTY]
        takeaways.append(
            f"<strong>{len(groups)} resource group(s) currently in this subscription</strong>: {group_breakdown}."
            + (
                " Empty groups contain no resources: "
                + linked_name_list([rg_link(g["subscription_id"], g["resource_group"]) for g in empty_groups]) + "."
                if empty_groups else ""
            )
        )
    elif resource_groups is not None:
        takeaways.append(f"<strong>{len(resource_groups)} resource group(s) currently in this subscription.</strong>")
    if groups is not None:
        takeaways.append(
            f"<strong>{len(idle_groups)} resource group(s) had 0 calls on {day} UTC</strong>: "
            f"{linked_name_list([rg_link(g['subscription_id'], g['resource_group'], bold=True) for g in idle_groups])}."
            if idle_groups else f"No resource group was fully idle on {day} UTC."
        )
    if cost_pending:
        takeaways.append(
            f"<strong>{len(idle_findings)} idle candidate(s)</strong> and <strong>{len(unknown_findings)} "
            "resource(s) needing review</strong>, based on usage only."
        )
    elif idle_findings:
        largest = ", ".join(
            f"{portal_link(item.resource_id, item.resource_name)} ({money(item.cost, item.currency)})"
            for item in idle_findings[:3]
        )
        takeaways.append(
            f"<strong>{len(idle_findings)} idle candidate(s)</strong> cost {money(idle_cost, currency)} over the "
            f"last 30 days. Largest: {largest}."
        )
    else:
        takeaways.append("No idle candidates met the cost threshold.")
    if unknown_findings:
        takeaways.append(
            f"<strong>{len(unknown_findings)} resource(s)</strong>"
            + ("" if cost_pending else f" ({money(unknown_cost, currency)})")
            + f" need a manual review: {html.escape(review_breakdown)}. {NOT_FOUND} means the billed resource no "
            f"longer exists; {ZERO_USAGE_INCOMPLETE} means usage read zero but some days had no data; Unknown means "
            "usage could not be measured."
        )

    summary = (
        heading("Summary", 2)
        + (
            callout(
                f"<strong>Costs unavailable ({COST_UNAVAILABLE_LABEL}).</strong> Cost Management throttled this run "
                "(tenant-wide query quota), so this report has no costs. Idle candidates and needs-review items are "
                "based on usage only, across all resources. Costs return in the next scheduled report.",
                "amber",
            ) if cost_pending else ""
        )
        + kpi_tiles(tiles)
        + render_trends_html(trends)
        + bullet_list(takeaways)
        + (render_idle_resource_groups_html(groups, end) if groups is not None else "")
        + heading(
            f"Idle candidates: {len(idle_findings)} (usage only)"
            if cost_pending else f"Idle candidates by 30-day cost: {len(idle_findings)}"
        )
        + callout(IDLE_CANDIDATE_REMINDER, "amber")
        + status_legend()
        + html_table(
            ["Resource", "Resource group", "30d cost", "Idle likelihood", "Last observed activity (UTC)"],
            [
                [
                    resource_cell(item.resource_id, item.resource_name, item.resource_type),
                    rg_link(subscription_of(item.resource_id), item.resource_group),
                    cost_cell(item.cost, item.currency, bool(cost_pending)),
                    html.escape(item.idle_likelihood),
                    badge(item.last_observed_activity_at, activity_tone(item.last_observed_activity_at)),
                ]
                for item in idle_findings
            ],
            "None.", right=(2,),
        )
        + callout(
            "<strong>Next steps:</strong> confirm owners for the idle groups and candidates above, and check "
            "dependencies and retained data before any action. Unknown means insufficient evidence, not idle or "
            "safe to delete. Details for every row are in the appendix below.",
            "blue",
        )
    )

    def notes(prefix: str) -> str:
        return heading(f"{prefix}How to read this report") + "".join(
            paragraph(text, muted=True) for text in (
                f"Window: {start.date()} (inclusive) to {end.date()} (exclusive), UTC. "
                + (
                    "No minimum cost (USD 0); includes inventoried resources without a resource-attributed cost "
                    "row, shown as USD 0 (not proof that they are free)." if threshold == 0 else
                    f"Threshold: &gt; USD {threshold:,.2f} of 30-day cost per resource."
                ),
                "<strong>Read-only advisory:</strong> review dependencies, retained data and ownership before any "
                "action. Unknown means insufficient evidence, not idle or safe to delete. Active resources are "
                "omitted from the cost sections.",
                "<strong>Resource group status</strong> (previous complete UTC day): <strong>active</strong> means "
                "any resource observed activity; <strong>idle</strong> means at least one resource has a usage "
                "metric with complete telemetry, every such resource observed zero, and none observed activity; "
                "<strong>no usage evidence</strong> means no resource has complete telemetry for the day; "
                "<strong>empty</strong> means the group contains no resources. Missing telemetry is never treated "
                "as zero. Per-group details are in the JSON report.",
                "Idle likelihood summarizes available usage evidence; <strong>Not assessed</strong> means there is "
                "no usable resource-specific evidence. Last observed activity is the latest nonzero Azure Monitor "
                "metric bucket in the stated window. Event Hubs, ACR, Search and ADX use data-plane signals; VM and "
                "ACI use workload proxies. \"Not observed\" is bounded by the 90-day window and requires full metric "
                "coverage.",
                "<strong>When usage is not measured, it is not zero.</strong> Instead of a number, each resource "
                "shows why: <strong>Not tracked</strong> (no usage metric is defined for that resource type, "
                "for example NICs or identities), <strong>Metrics not published</strong> (the resource's "
                "SKU/kind does not emit the needed metrics), <strong>No data reported</strong> (Azure Monitor "
                "returned no data points in the window), <strong>Resource not found</strong> (deleted or moved "
                "since inventory), <strong>No permission</strong>, <strong>Throttled</strong> or <strong>Query "
                "failed</strong>. In the cost tables, \"Unknown: …\" in Last observed activity names the same "
                "cause. The evidence gives affected metrics, coverage/window and next steps. Usage-only signals "
                "do not automatically qualify a resource for idle classification.",
            )
        )

    appendices: list[tuple[str, Callable[[str], str]]] = []

    def review_table() -> str:
        shown = unknown_findings
        note_html = ""
        if usage_max_rows is not None and len(unknown_findings) > usage_max_rows:
            shown = unknown_findings[:usage_max_rows]
            location = (
                f'<a href="{html.escape(full_report_url, quote=True)}" style="color:#0f6cbd">full HTML report</a>'
                if full_report_url else "full HTML report"
            )
            note_html = paragraph(
                f"Showing the first {usage_max_rows:,} of {len(unknown_findings):,} resources to keep this email "
                f"deliverable; all of them are in the {location} and <code>report.csv</code> for this run.",
                muted=True,
            )
        return note_html + html_table(
            FINDING_HEADERS, finding_rows(shown, bool(cost_pending)), "None.", right=(2,),
        )

    appendices.append(("Idle candidates", lambda prefix: heading(
        f"{prefix}Idle candidates: {len(idle_findings)}"
    ) + callout(IDLE_CANDIDATE_REMINDER, "amber") + status_legend()
        + html_table(FINDING_HEADERS, finding_rows(idle_findings, bool(cost_pending)), "None.", right=(2,))))
    appendices.append(("Needs review", lambda prefix: heading(
        f"{prefix}Needs review: {len(unknown_findings)}"
    ) + paragraph(
        f"<strong>{NOT_FOUND}</strong>: Azure Monitor returned HTTP 404, so the billed resource was deleted or "
        f"moved. <strong>{ZERO_USAGE_INCOMPLETE}</strong>: every reading was zero but some days had no data, "
        "which is not proof of zero use. <strong>Unknown</strong>: no idle rule exists for the type, or the "
        "metrics were not published or could not be queried.", muted=True,
    ) + status_legend() + review_table()))
    if usage is not None:
        appendices.append(("Usage / transactions", lambda prefix: render_usage_html(
            usage, prefix, usage_max_rows, full_report_url, costs, bool(cost_pending),
        )))
    appendices.append(("How to read this report", notes))
    letters = "ABCDEFGH"
    appendix = (
        f'<div style="margin-top:36px;border-top:2px solid {BORDER}"></div>'
        + heading("Appendix: details", 2)
        + paragraph(" &middot; ".join(
            f"{letters[index]}. {html.escape(title)}" for index, (title, _) in enumerate(appendices)
        ), muted=True)
        + "".join(render(f"{letters[index]}. ") for index, (_, render) in enumerate(appendices))
    )
    subtitle = [
        (
            f"{html.escape(subscription.name)} ({subscription_link(subscription.id, '#ffffff')})"
            if subscription else ""
        ),
        f"{start.date()} to {(end - timedelta(days=1)).date()} UTC ({(end - start).days} days) &middot; {threshold_text}",
    ]
    return email_page(
        "Cost and idle-resource report", [line for line in subtitle if line], summary + appendix,
    )


class EmailNotSent(RuntimeError):
    """The Logic App definitely did not send the email; a retry may send it."""


class EmailUnconfirmed(RuntimeError):
    """The email may or may not have been sent; resending risks a duplicate."""


def send_report(trigger: str, payload: dict[str, Any]) -> None:
    try:
        response = requests.post(trigger, json=payload, timeout=180)
    except requests.ConnectTimeout:
        raise EmailNotSent("Could not connect to the Logic App; the email was not sent") from None
    except requests.RequestException:
        raise EmailUnconfirmed("Email confirmation unavailable; check the Logic App run before retrying") from None
    if response.status_code != 200:
        try:
            body = response.json()
        except ValueError:
            body = None
        explicit_failure = response.status_code == 502 and isinstance(body, dict) and body.get("status") == "Failed"
        if explicit_failure or 400 <= response.status_code < 500:
            raise EmailNotSent(f"Email was not sent by the Logic App (HTTP {response.status_code})")
        raise EmailUnconfirmed(f"Email was not confirmed by the Logic App (HTTP {response.status_code})")
    try:
        acknowledgement = response.json()
    except ValueError:
        raise EmailUnconfirmed("Logic App returned an invalid email acknowledgement") from None
    if not isinstance(acknowledgement, dict) or acknowledgement.get("status") != "Sent" or acknowledgement.get("runId") != payload["runId"]:
        raise EmailUnconfirmed("Logic App did not acknowledge this report's email")


DELIVERY_PREFIX = "deliveries"
DELIVERY_SENT = "sent"
DELIVERY_UNCONFIRMED = "unconfirmed"


class DeliveryLedger:
    """Per-execution record of sent emails, so ACA retries of one execution never email a recipient twice.

    Retries of a job execution share CONTAINER_APP_JOB_EXECUTION_NAME; a new manual or scheduled execution starts
    a fresh ledger. Without an execution name (local runs) or storage, the ledger is disabled. Ledger storage
    failures never block delivery: a possible duplicate is preferable to a lost report.
    """

    def __init__(self, credential: Any, account: str | None, container: str, execution: str | None) -> None:
        self.enabled = bool(account and execution)
        self._credential = credential
        self._url = f"https://{account}.blob.core.windows.net"
        self._container = container
        self._execution = execution

    def _name(self, key: str) -> str:
        return f"{DELIVERY_PREFIX}/{self._execution}/{key}.json"

    def state(self, key: str) -> str | None:
        if not self.enabled:
            return None
        try:
            with BlobServiceClient(self._url, credential=self._credential) as service:
                document = json.loads(service.get_blob_client(self._container, self._name(key)).download_blob().readall())
            state = document.get("state") if isinstance(document, dict) else None
            return state if state in (DELIVERY_SENT, DELIVERY_UNCONFIRMED) else None
        except ResourceNotFoundError:
            return None
        except Exception as exc:
            LOG.warning("Delivery ledger read failed for %s (%s); treating as not sent", key, type(exc).__name__)
            return None

    def mark(self, key: str, state: str, detail: str = "") -> None:
        if not self.enabled:
            return
        try:
            with BlobServiceClient(self._url, credential=self._credential) as service:
                service.get_blob_client(self._container, self._name(key)).upload_blob(
                    json.dumps({
                        "state": state, "detail": detail, "execution": self._execution,
                        "recordedAt": datetime.now(timezone.utc).isoformat(),
                    }).encode("utf-8"),
                    overwrite=True,
                    content_settings=ContentSettings(content_type="application/json"),
                )
        except Exception as exc:
            LOG.warning("Delivery ledger write failed for %s (%s)", key, type(exc).__name__)

    def next_attempt(self) -> int:
        """Count this attempt of the execution (1 = first). Returns 0 when unknown (ledger disabled or failing)."""
        if not self.enabled:
            return 0
        name = f"{DELIVERY_PREFIX}/{self._execution}/attempts.json"
        try:
            with BlobServiceClient(self._url, credential=self._credential) as service:
                blob = service.get_blob_client(self._container, name)
                try:
                    document = json.loads(blob.download_blob().readall())
                    previous = int(document.get("count", 0)) if isinstance(document, dict) else 0
                except ResourceNotFoundError:
                    previous = 0
                attempt = previous + 1
                blob.upload_blob(
                    json.dumps({"count": attempt, "recordedAt": datetime.now(timezone.utc).isoformat()}).encode("utf-8"),
                    overwrite=True,
                    content_settings=ContentSettings(content_type="application/json"),
                )
            return attempt
        except Exception as exc:
            LOG.warning("Attempt counter unavailable (%s); treating this attempt as the last", type(exc).__name__)
            return 0


def deliver_email(ledger: DeliveryLedger, key: str, trigger: str, payload: dict[str, Any]) -> None:
    try:
        send_report(trigger, payload)
    except EmailUnconfirmed as exc:
        ledger.mark(key, DELIVERY_UNCONFIRMED, str(exc))
        raise
    ledger.mark(key, DELIVERY_SENT, payload["runId"])


def upload_reports(
    credential: DefaultAzureCredential, account: str, container: str, prefix: str, payloads: dict[str, tuple[str, str]]
) -> dict[str, str]:
    urls: dict[str, str] = {}
    with BlobServiceClient(f"https://{account}.blob.core.windows.net", credential=credential) as service:
        for extension, (content, content_type) in payloads.items():
            name = f"{prefix}/report.{extension}"
            blob = service.get_blob_client(container, name)
            blob.upload_blob(content.encode("utf-8"), overwrite=True, content_settings=ContentSettings(content_type=content_type))
            urls[extension] = blob.url
    return urls


def meets_cost_threshold(cost: float, threshold: float) -> bool:
    return threshold == 0 or cost > threshold


def scan_subscription(
    client: ArmClient, subscription_id: str, start: datetime, end: datetime, threshold: float,
    usage: list[dict[str, Any]] | None = None,
    rows: list[dict[str, Any]] | None = None,
    enrich: bool = True,
) -> list[Finding]:
    rows = list(rows if rows is not None else cost_rows(client, subscription_id, start, end))
    cost_row_count = len(rows)
    findings: list[Finding] = []
    history_targets: list[tuple[Finding, tuple[str, ...] | None]] = []
    for row in rows:
        resource_id = str(row.get("ResourceId", "") or "")
        if resource_id.casefold().startswith("/subscriptions/") and not resource_id.casefold().startswith(
            f"/subscriptions/{subscription_id}/".casefold()
        ):
            raise ValueError("Cost query returned a resource from another subscription")
    usage_by_id = {item["resource_id"].casefold(): item for item in usage or []}
    if threshold == 0:
        cost_ids = {str(row.get("ResourceId", "")).casefold() for row in rows}
        inventory = usage if usage is not None else [
            {"resource_id": item["id"], "resource_type": item["type"]}
            for item in subscription_resources(client, subscription_id)
        ]
        for item in inventory:
            key = item["resource_id"].casefold()
            if not key.startswith(f"/subscriptions/{subscription_id}/".casefold()):
                raise ValueError("Usage inventory returned a resource from another subscription")
            if key not in cost_ids:
                parts = item["resource_id"].split("/")
                rows.append({
                    "ResourceId": item["resource_id"],
                    "ResourceType": item["resource_type"],
                    "ResourceGroupName": parts[4] if len(parts) > 4 and parts[3].casefold() == "resourcegroups" else "",
                    "Cost": 0, "Currency": "USD",
                })
                cost_ids.add(key)
    candidates = [
        row for row in rows
        if meets_cost_threshold(float(row.get("Cost", 0) or 0), threshold)
        and str(row.get("ResourceId", "") or "").casefold().startswith(f"/subscriptions/{subscription_id}/".casefold())
    ]
    LOG.info(
        "Cost query returned %d rows; classifying %d resources with cost threshold USD %.2f",
        cost_row_count, len(candidates), threshold,
    )
    for row in candidates:
        cost = float(row.get("Cost", 0) or 0)
        resource_id = str(row.get("ResourceId", "") or "")
        resource_type = str(row.get("ResourceType", "") or "")
        assessment = assess(client, resource_id, resource_type, start, end, usage_by_id.get(resource_id.casefold()))
        activity = assessment.activity or ActivityObservation()
        finding = Finding(
            resource_id=resource_id,
            resource_group=str(row.get("ResourceGroupName", "") or ""),
            resource_type=resource_type,
            resource_name=resource_name(resource_id),
            cost=cost,
            currency=str(row.get("Currency", "USD") or "USD"),
            classification=assessment.classification,
            evidence=assessment.evidence,
            idle_likelihood=assessment.idle_likelihood,
            likelihood_basis=assessment.likelihood_basis,
            last_observed_activity_at=activity.last_observed_at,
            activity_signal=activity.signal,
            activity_observation=activity.evidence,
        )
        findings.append(finding)
        activity_rule = ACTIVITY_RULES.get(resource_type.casefold())
        if assessment.classification not in ("Active", NOT_FOUND) and (assessment.metrics or activity_rule):
            history_targets.append((finding, assessment.metrics or None))
    if enrich:
        enrich_activity_history(client, history_targets, end)
    findings.sort(key=lambda item: item.cost, reverse=True)
    return findings


def collect_subscription(
    client: ArmClient,
    subscription: SubscriptionConfig,
    start: datetime,
    end: datetime,
    threshold: float,
    searcher: RepositorySearcher,
    usage_enabled: bool,
    rows: list[dict[str, Any]] | None = None,
) -> tuple[list[Finding], list[dict[str, Any]] | None]:
    LOG.info("Scanning subscription %s (%s)", subscription.name, subscription.id)
    if rows is None:
        rows = cached_cost_rows(client, subscription.id, start, end)
    costs = resource_costs(rows) if usage_enabled else None
    usage = (
        list_usage(client, subscription.id, start, end, searcher, costs)
        if usage_enabled and threshold == 0 else None
    )
    findings = scan_subscription(client, subscription.id, start, end, threshold, usage, rows)
    if usage_enabled and usage is None:
        usage = list_usage(client, subscription.id, start, end, searcher, costs)
    if not usage_enabled:
        usage = None
    return findings, usage


def complete_with_cost(
    client: ArmClient,
    subscription: SubscriptionConfig,
    start: datetime,
    end: datetime,
    threshold: float,
    searcher: RepositorySearcher,
    usage: list[dict[str, Any]] | None,
    rows: list[dict[str, Any]],
) -> list[Finding]:
    """Add cost-based findings and repository references to usage collected before cost data was available."""
    if usage is not None:
        attach_repository_references(usage, searcher, resource_costs(rows), subscription.id)
    return scan_subscription(client, subscription.id, start, end, threshold, usage, rows)


def deliver_subscription_report(
    credential: DefaultAzureCredential,
    subscription: SubscriptionConfig,
    findings: list[Finding],
    usage: list[dict[str, Any]] | None,
    start: datetime,
    end: datetime,
    threshold: float,
    run_id: str,
    ledger: DeliveryLedger | None = None,
    costs: dict[str, float] | None = None,
    cost_pending: str = "",
    resource_groups: list[str] | None = None,
    trends: dict[str, Any] | None = None,
) -> None:
    report_html = render_html(
        findings, start, end, threshold, subscription, usage, costs=costs, cost_pending=cost_pending,
        resource_groups=resource_groups, trends=trends,
    )
    report_json = json.dumps(
        {
            "runId": run_id,
            "subscriptionId": subscription.id,
            "subscriptionName": subscription.name,
            "costThresholdUsd": threshold,
            "costStatus": "unavailable" if cost_pending else "complete",
            "costPendingReason": cost_pending,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "findings": [asdict(x) for x in findings],
            "resourceGroups": (
                with_empty_groups(summarize_resource_groups(usage, end), resource_groups, subscription.id)
                if usage is not None else None
            ),
            "resourceGroupCount": (
                len(resource_groups) if resource_groups is not None
                else len(summarize_resource_groups(usage, end)) if usage is not None else None
            ),
            "usage": usage,
            "trends": trends,
        },
        indent=2,
    )
    payloads = {
        "json": (report_json, "application/json"),
        "csv": (render_csv(findings), "text/csv"),
        "html": (report_html, "text/html"),
    }
    if usage is not None:
        payloads["usage.csv"] = (render_usage_csv(usage), "text/csv")
    urls = upload_reports(
        credential,
        env("STORAGE_ACCOUNT"),
        os.getenv("REPORT_CONTAINER", "reports"),
        run_id,
        payloads,
    )
    trigger = env("LOGIC_APP_TRIGGER_URL")
    email_html = report_html if usage is None or len(usage) <= EMAIL_USAGE_MAX_ROWS else render_html(
        findings, start, end, threshold, subscription, usage,
        usage_max_rows=EMAIL_USAGE_MAX_ROWS, full_report_url=urls.get("html"),
        costs=costs, cost_pending=cost_pending, resource_groups=resource_groups, trends=trends,
    )
    idle_count = sum(item.classification == "Idle candidate" for item in findings)
    review_count = sum(item.classification in REVIEW_CLASSIFICATIONS for item in findings)
    if cost_pending:
        outcome = f"{idle_count} idle candidates, {review_count} need review (costs unavailable: {COST_UNAVAILABLE_LABEL})"
    else:
        outcome = f"{idle_count} idle candidates, {review_count} need review"
    deliver_email(
        ledger or DeliveryLedger(None, None, "", None),
        subscription.id,
        trigger,
        {
            "to": subscription.email_to,
            "subject": f"RAI cost monitor [{subscription.name} / {subscription.id}]: {outcome}",
            "html": email_html,
            "runId": run_id,
            "reportUrls": urls,
        },
    )
    LOG.info("Completed run %s: %d resources meeting the cost threshold; reports=%s", run_id, len(findings), urls)


PERMISSION_DENIED = "Skipped: no permission"
SUBSCRIPTION_UNAVAILABLE = "Skipped: subscription unavailable"
COST_NOT_SUPPORTED = "Skipped: Cost Management not supported"
# Configuration gaps, not transient failures: they are reported but do not fail the execution, so ACA does not
# retry the whole job (and re-send reports for subscriptions that succeeded) every week.
SKIP_STATUSES = (PERMISSION_DENIED, SUBSCRIPTION_UNAVAILABLE, COST_NOT_SUPPORTED)
UNAVAILABLE_SUBSCRIPTION_CODES = {
    "subscriptionnotfound", "invalidsubscriptionid", "readonlydisabledsubscription",
    "subscriptiondisabled", "disabledsubscription",
}
MAX_ISSUE_MESSAGE = 1000


def arm_error_detail(exc: Exception) -> tuple[str, str]:
    """Return the ARM error (code, message) from an HTTP error response, or empty strings."""
    response = exc.response if isinstance(exc, requests.RequestException) else None
    if response is None:
        return "", ""
    try:
        body = response.json()
    except (ValueError, AttributeError, TypeError):
        return "", ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return "", ""
    return str(error.get("code") or ""), str(error.get("message") or "")


def request_error_message(exc: Exception) -> str:
    status = http_status(exc)
    code, detail = arm_error_detail(exc)
    detail = ": ".join(value for value in (code, detail) if value)
    message = f"HTTP {status}" + (f" {detail}" if detail else "") if status else f"{type(exc).__name__}: {exc}"
    if len(message) > MAX_ISSUE_MESSAGE:
        message = message[: MAX_ISSUE_MESSAGE - 3] + "..."
    return message


def scan_issue(subscription: SubscriptionConfig, exc: Exception) -> dict[str, str]:
    """Describe why a subscription was not scanned, using ARM's own error code and message when available."""
    response = exc.response if isinstance(exc, requests.RequestException) else None
    status = response.status_code if response is not None else None
    url = (response.url or "").lower() if response is not None else ""
    code, detail = arm_error_detail(exc)
    issue = {
        "subscription_id": subscription.id,
        "subscription_name": subscription.name,
        "status": "Failed",
        "error": request_error_message(exc),
        "action": "Check the job execution logs; the scheduled run will retry.",
    }
    if status in (401, 403):
        role = "Cost Management Reader" if "/microsoft.costmanagement/" in url else "Reader"
        issue["status"] = PERMISSION_DENIED
        issue["action"] = (
            f"Grant the job managed identity Reader and Cost Management Reader on "
            f"/subscriptions/{subscription.id} (the denied call needed {role})."
        )
    elif status in (400, 404, 409) and code.casefold() in UNAVAILABLE_SUBSCRIPTION_CODES:
        issue["status"] = SUBSCRIPTION_UNAVAILABLE
        issue["action"] = (
            "The subscription is deleted, disabled or not in the job identity's tenant. Re-enable it or remove it "
            "from monitor-config.json; it is skipped until then."
        )
    elif status in (400, 422) and "/microsoft.costmanagement/" in url and "offer" in detail.casefold():
        issue["status"] = COST_NOT_SUPPORTED
        issue["action"] = (
            "Cost Management does not support this subscription's offer type, so its costs cannot be scanned. "
            "Remove it from monitor-config.json."
        )
    elif not isinstance(exc, EXPECTED_ERRORS):
        issue["action"] = (
            "Unexpected internal error, likely a monitor bug: see the traceback in the job execution logs. "
            "Other subscriptions were still scanned."
        )
    return issue


def scan_issue_delivery_key(subscription_id: str) -> str:
    return f"{subscription_id}-not-scanned"


def job_retry_limit() -> int:
    value = os.getenv("JOB_RETRY_LIMIT", "0").strip()
    if not value.isdigit():
        raise ValueError("JOB_RETRY_LIMIT must be a nonnegative integer")
    return int(value)


def send_scan_issue_reports(
    subscriptions: tuple[SubscriptionConfig, ...],
    scan_issues: list[dict[str, str]],
    start: datetime,
    end: datetime,
    prefix: str,
    ledger: DeliveryLedger | None = None,
    final_attempt: bool = True,
) -> None:
    """Email each subscription that could not be scanned its own notice, sent only to that subscription's recipients.

    Configuration gaps (SKIP_STATUSES) never cause a retry, so they are always sent. A Failed subscription makes ACA
    retry the execution, so its notice waits for the final attempt: a retry that succeeds sends the report instead.
    """
    ledger = ledger or DeliveryLedger(None, None, "", None)
    by_id = {subscription.id: subscription for subscription in subscriptions}
    trigger = env("LOGIC_APP_TRIGGER_URL")
    unconfirmed: list[str] = []
    for issue in scan_issues:
        subscription = by_id[issue["subscription_id"]]
        if issue["status"] not in SKIP_STATUSES and not final_attempt:
            LOG.info(
                "Not-scanned notice for %s deferred: the job will retry, and it is sent only if the last attempt "
                "also fails", subscription.id,
            )
            continue
        key = scan_issue_delivery_key(subscription.id)
        state = ledger.state(key)
        if state == DELIVERY_SENT:
            LOG.info("Not-scanned notice for %s was already sent in this execution; not resending", subscription.id)
            continue
        if state == DELIVERY_UNCONFIRMED:
            unconfirmed.append(subscription.id)
            continue
        body = email_page(
            "Subscription not scanned",
            [
                f"{html.escape(subscription.name)} ({subscription_link(subscription.id, '#ffffff')})",
                f"{start.date()} to {(end - timedelta(days=1)).date()} UTC",
            ],
            heading("Summary", 2) + render_scan_issues_html([issue]),
        )
        deliver_email(ledger, key, trigger, {
            "to": subscription.email_to,
            "subject": (
                f"RAI cost monitor [{subscription.name} / {subscription.id}]: not scanned "
                f"({issue['status'].removeprefix('Skipped: ')})"
            ),
            "html": body,
            "runId": f"{prefix}/{subscription.id}/not-scanned",
        })
    if unconfirmed:
        raise EmailUnconfirmed(
            "An earlier attempt could not confirm the not-scanned notice for "
            f"{', '.join(unconfirmed)}; not resending to avoid a duplicate. Check the Logic App run history."
        )


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    config = load_config()
    env("STORAGE_ACCOUNT")
    env("LOGIC_APP_TRIGGER_URL")
    threshold = float(os.getenv("COST_THRESHOLD_USD", "100"))
    if not math.isfinite(threshold) or threshold < 0:
        raise ValueError("COST_THRESHOLD_USD must be a finite nonnegative number")
    cost_cache_hours()
    retry_limit = job_retry_limit()
    now = datetime.now(timezone.utc)
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=30)
    prefix = now.strftime("%Y/%m/%d/%Y%m%dT%H%M%S%fZ")
    credential = DefaultAzureCredential(managed_identity_client_id=os.getenv("AZURE_CLIENT_ID"))
    client = ArmClient(credential)
    searcher = RepositorySearcher(credential, config.repositories)
    ledger = DeliveryLedger(
        credential, os.getenv("STORAGE_ACCOUNT"), os.getenv("REPORT_CONTAINER", "reports"),
        os.getenv("CONTAINER_APP_JOB_EXECUTION_NAME"),
    )
    failures: list[str] = []
    scan_issues: list[dict[str, str]] = []

    def record_issue(subscription: SubscriptionConfig, exc: Exception) -> None:
        issue = scan_issue(subscription, exc)
        scan_issues.append(issue)
        if issue["status"] in SKIP_STATUSES:
            LOG.warning(
                "Subscription %s (%s) skipped: %s. %s Error: %s",
                subscription.name, subscription.id, issue["status"].removeprefix("Skipped: "),
                issue["action"], issue["error"],
            )
        else:
            LOG.error(
                "Subscription %s failed: %s", subscription.id, issue["error"],
                exc_info=not isinstance(exc, EXPECTED_ERRORS),
            )
            failures.append(subscription.id)

    def subscription_threshold(subscription: SubscriptionConfig) -> float:
        return subscription.cost_threshold_usd if subscription.cost_threshold_usd is not None else threshold

    attempt = ledger.next_attempt()
    # Unknown attempt numbers (local runs, ledger unavailable) count as final, so a notice is never lost.
    final_attempt = attempt == 0 or attempt > retry_limit
    if attempt:
        LOG.info("Execution attempt %d of %d", attempt, retry_limit + 1)

    try:
        # Phase 1: one cost query per subscription up front (cached for COST_CACHE_HOURS), which also finds
        # permission problems before scanning. Throttling (HTTP 429) is not a blocker: after
        # COST_FIRST_PASS_BUDGET_SECONDS the subscription is reported with its costs marked HTTP 429.
        cost_data: dict[str, list[dict[str, Any]] | None] = {}
        active: list[SubscriptionConfig] = []
        for subscription in config.subscriptions:
            state = ledger.state(subscription.id)
            if state == DELIVERY_SENT:
                LOG.info(
                    "Subscription %s was already emailed by an earlier attempt of this execution; skipping",
                    subscription.id,
                )
                continue
            if state == DELIVERY_UNCONFIRMED:
                LOG.error(
                    "Subscription %s: an earlier attempt of this execution could not confirm its email; not "
                    "resending to avoid a duplicate. Check the Logic App run history and resend manually if needed.",
                    subscription.id,
                )
                failures.append(subscription.id)
                continue
            try:
                cost_data[subscription.id] = cached_cost_rows(
                    client, subscription.id, start, end, budget=COST_FIRST_PASS_BUDGET_SECONDS,
                )
            except CostDataUnavailable as exc:
                LOG.warning(
                    "Cost data for %s is unavailable (HTTP 429); it will be reported with costs marked HTTP 429: %s",
                    subscription.id, exc,
                )
                cost_data[subscription.id] = None
            except Exception as exc:
                record_issue(subscription, exc)
                continue
            active.append(subscription)

        # Phase 2: scan and email each subscription as soon as it is ready, with or without cost.
        for subscription in active:
            scan_threshold = subscription_threshold(subscription)
            rows = cost_data[subscription.id]
            try:
                if rows is not None:
                    findings, usage = collect_subscription(
                        client, subscription, start, end, scan_threshold, searcher, config.usage_enabled, rows,
                    )
                else:
                    LOG.info("Scanning subscription %s (%s) without cost data", subscription.name, subscription.id)
                    usage = (
                        list_usage(client, subscription.id, start, end, searcher, search_repositories=False)
                        if config.usage_enabled else None
                    )
                    try:
                        # The usage scan may have outlasted the cooldown; try once more before sending. This is
                        # best effort: any failure keeps the costs marked HTTP 429 rather than failing the subscription.
                        rows = cached_cost_rows(client, subscription.id, start, end, budget=COST_FIRST_PASS_BUDGET_SECONDS)
                    except Exception as exc:
                        LOG.warning(
                            "Cost data for %s is still unavailable after its scan (%s); sending it with costs marked "
                            "HTTP 429", subscription.id, exc, exc_info=not isinstance(exc, EXPECTED_ERRORS),
                        )
                        rows = None
                    if rows is not None:
                        findings = complete_with_cost(
                            client, subscription, start, end, scan_threshold, searcher, usage, rows,
                        )
                    elif usage is not None:
                        # No cost: classify every inventoried resource from the usage already collected (threshold
                        # 0, no cost rows), without the slower 90-day history; costs show as HTTP 429.
                        findings = scan_subscription(client, subscription.id, start, end, 0, usage, [], enrich=False)
                    else:
                        findings = []
            except Exception as exc:
                record_issue(subscription, exc)
                continue
            try:
                resource_groups: list[str] | None = subscription_resource_groups(client, subscription.id)
            except Exception as exc:
                # Only the resource-group count and empty groups depend on this; never block the report.
                LOG.warning("Resource group listing failed for %s (%s)", subscription.id, type(exc).__name__)
                resource_groups = None
            # Charts only; collect_trends reports its own failures as unavailable and never raises.
            trends = collect_trends(client, subscription.id, start, end, usage, rows)
            try:
                deliver_subscription_report(
                    credential, subscription, findings, usage, start, end, scan_threshold,
                    f"{prefix}/{subscription.id}", ledger,
                    costs=resource_costs(rows) if rows is not None else None,
                    cost_pending="" if rows is not None else "HTTP 429, tenant-wide query quota",
                    resource_groups=resource_groups,
                    trends=trends,
                )
            except Exception as exc:
                LOG.error(
                    "Subscription %s failed: %s", subscription.id, exc,
                    exc_info=not isinstance(exc, EXPECTED_ERRORS),
                )
                failures.append(subscription.id)

        # Each subscription's report covers only that subscription. A subscription that could not be scanned gets its
        # own notice, sent to its own recipients, instead of appearing in other subscriptions' reports.
        if scan_issues:
            try:
                send_scan_issue_reports(
                    config.subscriptions, scan_issues, start, end, prefix, ledger, final_attempt=final_attempt,
                )
            except Exception as exc:
                LOG.error(
                    "Scan-issue notification failed: %s", exc, exc_info=not isinstance(exc, EXPECTED_ERRORS),
                )
                failures.append("scan-issue notification")
    finally:
        searcher.close()
        client.session.close()
        credential.close()
    skipped = [issue["subscription_id"] for issue in scan_issues if issue["status"] in SKIP_STATUSES]
    if skipped:
        LOG.warning("Skipped subscriptions (configuration gaps, not retried): %s", ", ".join(skipped))
    if failures:
        raise RuntimeError(f"Failed subscriptions: {', '.join(failures)}; see logs for details")


if __name__ == "__main__":
    main()