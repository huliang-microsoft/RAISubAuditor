from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
import requests
import monitor
from azure.core.credentials import AccessToken, TokenCredential

from monitor import (
    ACTIVITY_RULES, NOT_FOUND, ZERO_USAGE_INCOMPLETE, ActivityObservation, ArmClient, RULES, Finding, MetricRule,
    assess, classify,
    cost_rows, enrich_activity_history, idle_likelihood_from_activity, metric_totals,
    observe_activity_history, render_html, resolve_metrics, retry_delay, send_report,
)


def test_cost_rows_reads_all_pages_with_each_pages_columns() -> None:
    next_url = "https://management.azure.com/next?skiptoken=page2"
    client = Mock()
    client.request.side_effect = [
        Mock(json=lambda: {"properties": {
            "columns": [{"name": "Cost"}, {"name": "ResourceId"}],
            "rows": [[101, "/first"]], "nextLink": next_url,
        }}),
        Mock(json=lambda: {"properties": {
            "columns": [{"name": "ResourceId"}, {"name": "Cost"}],
            "rows": [["/second", 202]], "nextLink": None,
        }}),
    ]
    window_end = datetime(2026, 9, 7, tzinfo=timezone.utc)
    assert cost_rows(client, "subscription", window_end - timedelta(days=30), window_end) == [
        {"Cost": 101, "ResourceId": "/first"}, {"Cost": 202, "ResourceId": "/second"},
    ]
    first_call, second_call = client.request.call_args_list
    assert second_call.args == ("POST", next_url)
    assert first_call.kwargs["json"] == second_call.kwargs["json"]
    assert second_call.kwargs["retry_budget"] == monitor.COST_RETRY_BUDGET_SECONDS == 5400
    assert first_call.kwargs["cost_management"] is True
    assert second_call.kwargs["cost_management"] is True
    assert second_call.kwargs["json"]["timePeriod"]["to"] == "2026-09-06T23:59:59+00:00"


@pytest.mark.parametrize("next_url", ["https://example.com/next", "//example.com/next"])
def test_cost_rows_rejects_untrusted_next_link(next_url) -> None:
    client = Mock()
    client.request.return_value.json.return_value = {
        "properties": {"columns": [], "rows": [], "nextLink": next_url},
    }
    now = datetime.now(timezone.utc)
    with pytest.raises(RuntimeError, match="non-ARM"):
        cost_rows(client, "subscription", now, now)
    assert client.request.call_count == 1


def test_cost_rows_rejects_pagination_loop() -> None:
    client = Mock()
    client.request.return_value.json.return_value = {"properties": {
        "columns": [], "rows": [], "nextLink": "https://management.azure.com/repeated",
    }}
    now = datetime.now(timezone.utc)
    with pytest.raises(RuntimeError, match="repeated"):
        cost_rows(client, "subscription", now, now)
    assert client.request.call_count == 2


def test_resolve_metrics_accepts_aliases() -> None:
    rule = MetricRule("test", (("IncomingMessages",), ("Network In Total", "NetworkInTotal")))
    definitions = {"incomingmessages": "IncomingMessages", "networkintotal": "NetworkInTotal"}
    assert resolve_metrics(definitions, rule) == ["IncomingMessages", "NetworkInTotal"]


def test_resolve_metrics_rejects_incomplete_evidence() -> None:
    rule = MetricRule("test", (("IncomingMessages",), ("OutgoingMessages",)))
    assert resolve_metrics({"incomingmessages": "IncomingMessages"}, rule) is None


def test_html_escapes_resource_values() -> None:
    finding = Finding("/x", "rg", "type", "<unsafe>", 123.0, "USD", "Idle candidate", "missing & unknown")
    value = render_html([finding], datetime.now(timezone.utc), datetime.now(timezone.utc), 100)
    assert "&lt;unsafe&gt;" in value
    assert "missing &amp; unknown" in value
    assert "<unsafe>" not in value


def test_html_includes_likelihood_and_metric_activity_context() -> None:
    finding = Finding(
        "/idle", "rg", "type", "resource", 123.0, "USD", "Idle candidate", "usage=0",
        idle_likelihood="High", likelihood_basis="full coverage",
        last_observed_activity_at="2026-09-01T00:00:00Z",
        activity_signal="Data-plane activity via Azure Monitor metrics: Requests",
        activity_observation="Latest observed nonzero day bucket in the 90-day window",
    )
    value = render_html([finding], START, END, 100)
    assert "Idle likelihood" in value
    assert "Last observed activity" in value
    assert "2026-09-01T00:00:00Z" in value
    assert "Data-plane activity" in value
    assert "Creator alias" not in value
    assert "control-plane" not in value


def test_html_lists_idle_and_unknown_above_threshold() -> None:
    findings = [
        Finding("/idle", "rg", "type", "idle-resource", 200.0, "USD", "Idle candidate", "usage=0"),
        Finding("/active", "rg", "type", "active-resource", 300.0, "USD", "Active", "usage=1"),
        Finding("/unknown", "rg", "type", "unknown-resource", 400.0, "USD", "Unknown", "unsupported"),
        Finding("/cheap", "rg", "type", "cheap-unknown", 99.0, "USD", "Unknown", "unsupported"),
        Finding("/boundary", "rg", "type", "boundary-unknown", 100.0, "USD", "Unknown", "unsupported"),
    ]
    value = render_html(findings, datetime.now(timezone.utc), datetime.now(timezone.utc), 100)
    assert "idle-resource" in value
    assert "active-resource" not in value
    assert "unknown-resource" in value
    assert "cheap-unknown" not in value
    assert "boundary-unknown" not in value
    assert "Idle candidates: 1" in value
    assert "Needs review: 1" in value
    assert "not idle or safe to delete" in value


def test_metric_timespan_uses_z_not_numeric_offset() -> None:
    class FakeClient:
        def request(self, method, url, **kwargs):
            assert kwargs["params"]["timespan"].endswith("Z/2026-08-29T00:00:00Z")
            assert "+" not in kwargs["params"]["timespan"]

            class Response:
                @staticmethod
                def json():
                    return {"value": [], "interval": "P1D"}

            return Response()

    metric_totals(
        FakeClient(),
        "/subscriptions/s/resourceGroups/r/providers/Microsoft.EventHub/namespaces/e",
        ["IncomingMessages"],
        datetime(2026, 7, 30, tzinfo=timezone.utc),
        datetime(2026, 8, 29, tzinfo=timezone.utc),
    )


START = datetime(2026, 8, 8, tzinfo=timezone.utc)
END = START + timedelta(days=30)
EVENTHUB = "microsoft.eventhub/namespaces"
APPLICATION_GATEWAY = "microsoft.network/applicationgateways"


def daily_metrics(resource_type=EVENTHUB, days=30, value=0):
    rule = RULES[resource_type]
    aggregations = rule.aggregations or ("Total",) * len(rule.aliases)
    return [{
        "name": {"value": aliases[0]},
        "timeseries": [{"data": [
            {"timeStamp": (START + timedelta(days=offset)).isoformat(), aggregation.lower(): value}
            for offset in range(days)
        ]}],
    } for aliases, aggregation in zip(rule.aliases, aggregations, strict=True)]


def classification_client(metrics, resource_type=EVENTHUB, interval="P1D"):
    definitions = [{"name": {"value": group[0]}} for group in RULES[resource_type].aliases]
    client = Mock()

    def request(method, url, **kwargs):
        if "metricDefinitions?" in url:
            return Mock(json=lambda: {"value": definitions})
        assert kwargs["params"]["autoAdjustTimegrain"] == "false"
        names = kwargs["params"]["metricnames"].split(",")
        return Mock(json=lambda: {"interval": interval, "value": [
            metric for metric in metrics if metric["name"]["value"] in names
        ]})

    client.request.side_effect = request
    return client


def test_full_zero_coverage_is_idle() -> None:
    result, evidence = classify(classification_client(daily_metrics()), "/resource", EVENTHUB, START, END)
    assert result == "Idle candidate"
    assert "coverage=30/30 days" in evidence


@pytest.mark.parametrize("active_metric", [None, "TotalRequests", "FailedRequests", "CurrentConnections"])
def test_application_gateway_counts_failed_requests_and_existing_connections(active_metric) -> None:
    metrics = daily_metrics(APPLICATION_GATEWAY)
    if active_metric:
        series = next(metric for metric in metrics if metric["name"]["value"] == active_metric)["timeseries"][0]
        series["data"][10]["total"] = 2
    client = classification_client(metrics, APPLICATION_GATEWAY)
    result = assess(client, "/resource", "Microsoft.Network/applicationGateways", START, END)
    assert result.classification == ("Active" if active_metric else "Idle candidate")
    assert result.metrics == ("TotalRequests", "FailedRequests", "CurrentConnections")
    assert result.activity is not None
    assert "health probes" in result.activity.signal
    assert result.activity.last_observed_at == (
        (START + timedelta(days=10)).isoformat().replace("+00:00", "Z")
        if active_metric else "Not observed in last 30 days"
    )
    assert client.request.call_args.kwargs["params"]["aggregation"] == "Total"
    assert client.request.call_args.kwargs["params"]["metricnames"] == "TotalRequests,FailedRequests,CurrentConnections"


@pytest.mark.parametrize("gap", ["partial", "null", "absent", "error"])
def test_application_gateway_missing_telemetry_never_proves_idle(gap) -> None:
    metrics = daily_metrics(APPLICATION_GATEWAY, days=29 if gap == "partial" else 30)
    if gap == "null":
        metrics[1]["timeseries"][0]["data"][5]["total"] = None
    elif gap == "absent":
        metrics.pop()
    elif gap == "error":
        metrics[1]["errorCode"] = "InvalidSamplingType"
    result = assess(classification_client(metrics, APPLICATION_GATEWAY), "/resource", APPLICATION_GATEWAY, START, END)
    assert result.classification == ("Unknown" if gap == "error" else ZERO_USAGE_INCOMPLETE)
    assert result.activity is not None
    assert result.activity.covered_days < result.activity.expected_days
    assert not result.activity.last_observed_at.startswith("Not observed")


@pytest.mark.parametrize("status", [403, 429])
def test_application_gateway_query_failures_remain_unknown(status) -> None:
    response = Mock(status_code=status)
    response.json.return_value = {"error": {"code": "GatewayMetricQueryFailed", "message": "Metrics unavailable"}}
    client = Mock()
    client.request.side_effect = requests.HTTPError(response=response)
    result = assess(client, "/resource", APPLICATION_GATEWAY, START, END)
    assert result.classification == "Unknown"
    assert f"HTTP {status}" in result.evidence
    assert "GatewayMetricQueryFailed" in result.evidence
    assert result.activity is not None
    assert not result.activity.last_observed_at.startswith("Not observed")


def test_application_gateway_requires_all_metric_definitions() -> None:
    client = Mock()
    client.request.return_value.json.return_value = {"value": [
        {"name": {"value": "TotalRequests"}}, {"name": {"value": "CurrentConnections"}},
    ]}
    result = assess(client, "/resource", APPLICATION_GATEWAY, START, END)
    assert result.classification == "Unknown"
    assert "FailedRequests" in result.evidence
    client.request.assert_called_once()


@pytest.mark.parametrize("active_day", [None, 10])
def test_application_gateway_last_activity_uses_all_90_days(active_day) -> None:
    history_start = END - timedelta(days=90)
    metrics = [{
        "name": {"value": name},
        "timeseries": [{"data": [
            {
                "timeStamp": (history_start + timedelta(days=day)).isoformat(),
                "total": 1 if name == "FailedRequests" and day == active_day else 0,
            }
            for day in range(90)
        ]}],
    } for name in ("TotalRequests", "FailedRequests", "CurrentConnections")]
    client = classification_client(metrics, APPLICATION_GATEWAY)
    activity = observe_activity_history(client, "/resource", APPLICATION_GATEWAY, None, END)
    assert activity.last_observed_at == (
        (history_start + timedelta(days=active_day)).isoformat().replace("+00:00", "Z")
        if active_day is not None else "Not observed in last 90 days"
    )
    assert activity.covered_days == activity.expected_days == 90
    assert "FailedRequests" in activity.signal and "CurrentConnections" in activity.signal
    assert client.request.call_count == 4


@pytest.mark.parametrize("days,expected", [(27, "High"), (15, "Medium"), (1, "Low"), (0, "Not assessed")])
def test_incomplete_zero_coverage_sets_evidence_based_likelihood(days, expected) -> None:
    result = assess(classification_client(daily_metrics(days=days)), "/resource", EVENTHUB, START, END)
    assert result.classification == ("Unknown" if days == 0 else ZERO_USAGE_INCOMPLETE)
    assert result.idle_likelihood == expected
    assert f"{days / 30:.0%} minimum required-metric coverage" in result.likelihood_basis


def test_unsupported_resource_likelihood_is_not_assessed() -> None:
    result = assess(Mock(), "/resource", "unsupported/type", START, END)
    assert result.classification == "Unknown"
    assert result.idle_likelihood == "Not assessed"


def test_high_volume_unknown_types_have_idle_rules() -> None:
    assert {
        "microsoft.cache/redis",
        "microsoft.compute/disks",
        "microsoft.compute/virtualmachines",
        "microsoft.dbforpostgresql/flexibleservers",
        "microsoft.documentdb/databaseaccounts",
        "microsoft.machinelearningservices/workspaces",
        "microsoft.storage/storageaccounts",
        "microsoft.web/serverfarms",
    } <= RULES.keys()
    assert not RULES.keys() & ACTIVITY_RULES.keys()
    assert {"microsoft.cognitiveservices/accounts", "microsoft.servicebus/namespaces"} <= ACTIVITY_RULES.keys()
    assert RULES["microsoft.machinelearningservices/workspaces"].aliases == (("Runs", "Started Runs"), ("Active Nodes",))


@pytest.mark.parametrize("days", [0, 1, 29])
def test_partial_zero_coverage_is_unknown(days) -> None:
    result, evidence = classify(classification_client(daily_metrics(days=days)), "/resource", EVENTHUB, START, END)
    assert result == ("Unknown" if days == 0 else ZERO_USAGE_INCOMPLETE)
    assert f"coverage={days}/30 days" in evidence


def test_duplicate_days_do_not_fill_gaps() -> None:
    metrics = daily_metrics(days=1)
    for metric in metrics:
        metric["timeseries"][0]["data"] *= 30
    assert classify(classification_client(metrics), "/resource", EVENTHUB, START, END)[0] == ZERO_USAGE_INCOMPLETE


def test_missing_series_is_not_ignored() -> None:
    metrics = daily_metrics()
    metrics[0]["timeseries"].append({"data": []})
    assert classify(classification_client(metrics), "/resource", EVENTHUB, START, END)[0] == ZERO_USAGE_INCOMPLETE


@pytest.mark.parametrize("value", [None, float("nan"), float("inf")])
def test_invalid_values_never_prove_idle(value) -> None:
    metrics = daily_metrics()
    metrics[0]["timeseries"][0]["data"][5]["total"] = value
    expected = ZERO_USAGE_INCOMPLETE if value is None else "Unknown"
    assert classify(classification_client(metrics), "/resource", EVENTHUB, START, END)[0] == expected


def test_nonzero_partial_evidence_is_active() -> None:
    metrics = daily_metrics(days=1, value=2)
    assert classify(classification_client(metrics), "/resource", EVENTHUB, START, END)[0] == "Active"


def test_count_is_not_used_as_fallback_for_total() -> None:
    metrics = daily_metrics()
    for metric in metrics:
        for point in metric["timeseries"][0]["data"]:
            point["count"] = 0
            del point["total"]
    assert classify(classification_client(metrics), "/resource", EVENTHUB, START, END)[0] == "Unknown"


def test_wrong_interval_is_unknown() -> None:
    client = classification_client(daily_metrics(), interval="PT1H")
    assert classify(client, "/resource", EVENTHUB, START, END)[0] == "Unknown"


def test_adx_uses_query_result_count_and_ingestion_total() -> None:
    resource_type = "microsoft.kusto/clusters"
    client = classification_client(daily_metrics(resource_type), resource_type)
    assert classify(client, "/resource", resource_type, START, END)[0] == "Idle candidate"
    query_call, ingestion_call = client.request.call_args_list[1:]
    assert query_call.kwargs["params"]["metricnames"] == "QueryResult"
    assert query_call.kwargs["params"]["aggregation"] == "Count"
    assert ingestion_call.kwargs["params"]["aggregation"] == "Total"


@pytest.mark.parametrize("missing_hour", [False, True])
def test_aci_requires_all_hours_for_daily_coverage(missing_hour) -> None:
    resource_type = "microsoft.containerinstance/containergroups"
    metrics = [{
        "name": {"value": aliases[0]},
        "timeseries": [{"data": [
            {"timeStamp": (START + timedelta(hours=offset)).isoformat(), "average": 0}
            for offset in range(30 * 24) if not (missing_hour and offset == 5)
        ]}],
    } for aliases in RULES[resource_type].aliases]
    client = classification_client(metrics, resource_type, interval="PT1H")
    classification, evidence = classify(client, "/resource", resource_type, START, END)
    assert classification == (ZERO_USAGE_INCOMPLETE if missing_hour else "Idle candidate")
    assert f"coverage={29 if missing_hour else 30}/30 days" in evidence
    assert client.request.call_args.kwargs["params"]["interval"] == "PT1H"


def test_failed_metric_is_unknown() -> None:
    metrics = daily_metrics()
    metrics[0]["errorCode"] = "InvalidSamplingType"
    result, evidence = classify(classification_client(metrics), "/resource", EVENTHUB, START, END)
    assert result == "Unknown"
    assert "InvalidSamplingType" in evidence


def test_metric_totals_retains_numeric_zero_samples_without_a_complete_day() -> None:
    resource_type = "microsoft.containerinstance/containergroups"
    metrics = [{
        "name": {"value": "CpuUsage"},
        "timeseries": [{"data": [
            {"timeStamp": (START + timedelta(hours=offset)).isoformat(), "average": 0}
            for offset in range(23)
        ]}],
    }]
    result = metric_totals(
        classification_client(metrics, resource_type, interval="PT1H"),
        "/resource", ["CpuUsage"], START, END, {"CpuUsage": "Average"}, "PT1H",
    )["CpuUsage"]
    assert result.covered_days == 0 and result.observed_points == 23
    assert result.total == 0


def test_metric_totals_tracks_latest_nonzero_bucket() -> None:
    metrics = daily_metrics()
    metrics[0]["timeseries"][0]["data"][5]["total"] = 2
    metrics[0]["timeseries"][0]["data"][20]["total"] = 3
    totals = metric_totals(
        classification_client(metrics), "/resource", ["IncomingMessages"], START, END
    )
    assert totals["IncomingMessages"].last_nonzero_at == START + timedelta(days=20)


def history_metrics(days=90, active_day=None):
    history_start = END - timedelta(days=days)
    metrics = daily_metrics(days=0)
    for metric in metrics:
        aggregation = next(
            aggregation for aliases, aggregation in zip(
                RULES[EVENTHUB].aliases,
                RULES[EVENTHUB].aggregations or ("Total",) * len(RULES[EVENTHUB].aliases),
                strict=True,
            ) if aliases[0] == metric["name"]["value"]
        )
        metric["timeseries"][0]["data"] = [
            {
                "timeStamp": (history_start + timedelta(days=offset)).isoformat(),
                aggregation.lower(): 1 if active_day == offset else 0,
            }
            for offset in range(days)
        ]
    return metrics


def test_historical_activity_finds_usage_before_idle_window() -> None:
    metrics = history_metrics(active_day=10)
    selected = tuple(group[0] for group in RULES[EVENTHUB].aliases)
    client = classification_client(metrics)
    result = observe_activity_history(client, "/resource", EVENTHUB, selected, END)
    expected = END - timedelta(days=80)
    assert result.last_observed_at == expected.isoformat().replace("+00:00", "Z")
    assert "90-day window" in result.evidence
    assert "Data-plane activity" in result.signal
    assert client.request.call_count == 3


def test_historical_activity_reports_complete_zero_window() -> None:
    selected = tuple(group[0] for group in RULES[EVENTHUB].aliases)
    client = classification_client(history_metrics())
    result = observe_activity_history(client, "/resource", EVENTHUB, selected, END)
    assert result.last_observed_at == "Not observed in last 90 days"
    assert "full daily coverage" in result.evidence
    assert client.request.call_count == 3


@pytest.mark.parametrize("resolve_definitions", [True, False])
@pytest.mark.parametrize("days", [60, 90])
def test_historical_activity_query_failure_preserves_uncertainty(resolve_definitions, days, caplog) -> None:
    selected = None if resolve_definitions else tuple(group[0] for group in RULES[EVENTHUB].aliases)
    client = Mock()
    client.request.side_effect = requests.HTTPError("Resource not found")
    result = observe_activity_history(client, "/resource", EVENTHUB, selected, END, days)
    assert result.last_observed_at == "Unknown: metrics query failed"
    assert result.covered_days == 0
    assert result.expected_days == days
    assert "Data-plane activity" in result.signal
    assert (RULES[EVENTHUB].label if selected is None else ", ".join(selected)) in result.signal
    assert result.evidence.startswith(f"{days}-day activity history could not be queried (HTTPError)")
    assert "Missing evidence is not zero usage" in result.evidence
    assert (END - timedelta(days=days)).isoformat() in result.evidence
    assert "Historical activity query failed for /resource: Resource not found" in caplog.text
    assert client.request.call_count == 1


@pytest.mark.parametrize(
    "activity,expected",
    [
        (ActivityObservation("Not observed in last 90 days", "signal", "evidence", 90, 90), "High"),
        (ActivityObservation((END - timedelta(days=10)).isoformat(), "signal", "evidence", 90, 90), "Low"),
        (ActivityObservation((END - timedelta(days=45)).isoformat(), "signal", "evidence", 90, 90), "Medium"),
        (ActivityObservation((END - timedelta(days=70)).isoformat(), "signal", "evidence", 90, 90), "High"),
        (ActivityObservation("Unavailable", "signal", "evidence", 0, 90), "Not assessed"),
    ],
)
def test_unknown_likelihood_uses_activity_age_and_coverage(activity, expected) -> None:
    assert idle_likelihood_from_activity(activity, END)[0] == expected


def test_history_enrichment_sets_unknown_likelihood(monkeypatch) -> None:
    finding = Finding("/unknown", "rg", "type", "unknown", 200, "USD", "Unknown", "unsupported")
    activity = ActivityObservation("Not observed in last 90 days", "signal", "evidence", 90, 90)
    monkeypatch.setattr("monitor.observe_activity_history", Mock(return_value=activity))
    enrich_activity_history(Mock(), [(finding, None)], END)
    assert finding.idle_likelihood == "High"
    assert "complete 90-day coverage" in finding.likelihood_basis


def test_retry_delay_honors_largest_cost_management_header(monkeypatch) -> None:
    monkeypatch.setattr("monitor.random.uniform", lambda lower, upper: 0)
    assert retry_delay({
        "Retry-After": "5",
        "x-ms-ratelimit-microsoft.consumption-retry-after": "120",
        "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after": "180",
        "x-ms-ratelimit-microsoft.costmanagement-entity-retry-after": "60",
    }, 30) == 180


@pytest.mark.parametrize("value", ["invalid", "-5", "nan", "inf"])
def test_invalid_retry_header_uses_backoff(monkeypatch, value) -> None:
    monkeypatch.setattr("monitor.random.uniform", lambda lower, upper: 0)
    assert retry_delay({"Retry-After": value}, 60) == 60


def test_retry_after_http_date(monkeypatch) -> None:
    from email.utils import format_datetime

    monkeypatch.setattr("monitor.random.uniform", lambda lower, upper: 0)
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)
    assert 118 <= retry_delay({"Retry-After": future}, 5) <= 120


def arm_response(status, headers=None):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response._content = b"{}"
    response._content_consumed = True
    return response


def arm_credential():
    credential = Mock(spec=TokenCredential)
    credential.get_token.return_value = AccessToken("test-token", 9999999999)
    return credential


class RetryClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def retry_clock(monkeypatch):
    clock = RetryClock()
    monkeypatch.setattr("monitor.time.monotonic", clock.monotonic)
    monkeypatch.setattr("monitor.time.sleep", clock.sleep)
    monkeypatch.setattr("monitor.random.uniform", lambda lower, upper: 0)
    return clock


def test_arm_retries_cost_throttling_with_server_delay(retry_clock) -> None:
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.side_effect = [
        arm_response(429, {"x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after": "180"}),
        arm_response(200),
    ]
    assert client.request("POST", "/providers/Microsoft.CostManagement/query", retry_budget=1200,
                          headers={"Custom": "preserved"}).status_code == 200
    assert retry_clock.sleeps == [180]
    assert client.session.request.call_args.kwargs["headers"]["Custom"] == "preserved"


def test_cost_pacing_gradually_speeds_up_without_throttling(retry_clock):
    client = ArmClient(arm_credential())
    client.session = Mock()
    starts = []

    def request(*args, **kwargs):
        starts.append(retry_clock.now)
        return arm_response(200)

    client.session.request.side_effect = request
    for subscription in range(100):
        client.request("POST", f"/subscriptions/{subscription}/providers/Microsoft.CostManagement/query")
    assert starts[:7] == pytest.approx([0, 5, 10, 14.5, 19, 23.5, 27.55])
    assert retry_clock.sleeps[-1] == pytest.approx(1)
    assert min(retry_clock.sleeps) >= 1


def test_cost_429_slows_down_again_after_gradual_recovery(retry_clock):
    client = ArmClient(arm_credential())
    client.session = Mock()
    starts = []
    responses = iter([
        arm_response(429, {"Retry-After": "0"}), arm_response(200),
        arm_response(200), arm_response(200),
        arm_response(429, {"Retry-After": "0"}), arm_response(200),
    ])

    def request(*args, **kwargs):
        starts.append(retry_clock.now)
        return next(responses)

    client.session.request.side_effect = request
    for _ in range(4):
        client.request("POST", "/providers/Microsoft.CostManagement/query", retry_budget=1200)
    assert starts == pytest.approx([0, 30, 60, 90, 117, 171])
    assert retry_clock.sleeps == pytest.approx([30, 30, 30, 27, 54])


@pytest.mark.parametrize("failure", [requests.Timeout("transient"), arm_response(503)])
def test_cost_recovery_requires_consecutive_successes(retry_clock, failure):
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.side_effect = [
        arm_response(200), arm_response(200), failure,
        arm_response(200), arm_response(200), arm_response(200), arm_response(200),
    ]
    for _ in range(6):
        client.request("POST", "/providers/Microsoft.CostManagement/query", retry_budget=1200)
    assert retry_clock.sleeps == pytest.approx([5, 5, 30, 5, 5, 4.5])


def test_cost_cooldown_survives_failure_and_does_not_delay_other_arm_calls(retry_clock):
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.side_effect = [
        arm_response(429, {"Retry-After": "180"}), arm_response(200), arm_response(200),
    ]
    with pytest.raises(RuntimeError, match="required wait 180"):
        client.request("POST", "/subscriptions/first/providers/Microsoft.CostManagement/query", retry_budget=60)
    assert retry_clock.sleeps == []
    client.request("GET", "/subscriptions/second/resources")
    assert retry_clock.sleeps == []
    client.request("POST", "/subscriptions/second/providers/Microsoft.CostManagement/query", retry_budget=240)
    assert retry_clock.sleeps == [180]
    assert client.session.request.call_count == 3


def test_cost_pacing_stays_bounded_and_preserves_cooldown_after_last_attempt(retry_clock):
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.side_effect = [
        *(arm_response(429, {"Retry-After": "0"}) for _ in range(12)), arm_response(200),
    ]
    with pytest.raises(RuntimeError, match="12 attempts"):
        client.request("POST", "/providers/Microsoft.CostManagement/query", retry_budget=10000)
    assert retry_clock.sleeps[:5] == [30, 60, 120, 240, 300]
    assert max(retry_clock.sleeps) == 300
    assert len(retry_clock.sleeps) == 11
    client.request("POST", "/providers/Microsoft.CostManagement/query", retry_budget=1200)
    assert retry_clock.sleeps[-1] == 300


def test_cost_pacing_honors_success_slot_and_retry_budget(retry_clock):
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.return_value = arm_response(200)
    client.request("POST", "/providers/Microsoft.CostManagement/query")
    with pytest.raises(RuntimeError, match="cooldown requires 5.0s"):
        client.request("POST", "/providers/Microsoft.CostManagement/query", retry_budget=4)
    assert client.session.request.call_count == 1
    assert retry_clock.sleeps == []


def test_cost_pagination_without_provider_path_still_uses_pacing(retry_clock):
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.return_value = arm_response(200)
    client.request("POST", "/next?page=1", cost_management=True)
    client.request("POST", "/next?page=2", cost_management=True)
    assert retry_clock.sleeps == [5]
    assert "cost_management" not in client.session.request.call_args.kwargs


def test_cost_token_is_acquired_after_cooldown(retry_clock):
    client = ArmClient(arm_credential())
    token_times = []

    def token():
        token_times.append(retry_clock.now)
        return "test-token"

    client._token_provider = token
    client.session = Mock()
    client.session.request.side_effect = [arm_response(429, {"Retry-After": "180"}), arm_response(200)]
    client.request("POST", "/providers/Microsoft.CostManagement/query", retry_budget=1200)
    assert token_times == [0, 180]


@pytest.mark.parametrize("server_delay,expected_wait", [("0", 33), ("900", 903)])
def test_cost_server_cooldown_respects_adaptive_floor_and_has_no_local_cap(
    retry_clock, monkeypatch, server_delay, expected_wait,
):
    monkeypatch.setattr("monitor.random.uniform", lambda lower, upper: 3)
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.side_effect = [
        arm_response(429, {
            "Retry-After": "1",
            "x-ms-ratelimit-microsoft.consumption-retry-after": server_delay,
            "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after": server_delay,
        }),
        arm_response(200),
    ]
    client.request("POST", "/providers/Microsoft.CostManagement/query", retry_budget=1200)
    assert retry_clock.sleeps == [expected_wait]


@pytest.mark.parametrize("failure", [requests.Timeout, requests.ConnectionError])
def test_arm_retries_transport_failures(monkeypatch, failure) -> None:
    monkeypatch.setattr("monitor.time.sleep", Mock())
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.side_effect = [failure("transient"), arm_response(200)]
    assert client.request("GET", "/resource").status_code == 200
    assert client.session.request.call_count == 2


def test_arm_does_not_retry_auth_failure(monkeypatch) -> None:
    sleep = Mock()
    monkeypatch.setattr("monitor.time.sleep", sleep)
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.return_value = arm_response(403)
    with pytest.raises(requests.HTTPError):
        client.request("GET", "/resource")
    sleep.assert_not_called()


def test_arm_does_not_sleep_past_budget(monkeypatch) -> None:
    sleep = Mock()
    monkeypatch.setattr("monitor.time.sleep", sleep)
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.return_value = arm_response(429, {"Retry-After": "3600"})
    with pytest.raises(RuntimeError, match="budget exhausted"):
        client.request("POST", "/resource", retry_budget=1200)
    sleep.assert_not_called()


def test_arm_attempts_are_bounded(monkeypatch) -> None:
    sleep = Mock()
    monkeypatch.setattr("monitor.time.sleep", sleep)
    client = ArmClient(arm_credential())
    client.session = Mock()
    client.session.request.return_value = arm_response(503)
    with pytest.raises(RuntimeError, match="12 attempts"):
        client.request("GET", "/resource")
    assert client.session.request.call_count == 12
    assert sleep.call_count == 11


def test_arm_reuses_tokens_and_refreshes_before_expiry():
    credential = arm_credential()
    credential.get_token.side_effect = [
        AccessToken("expiring", 0), AccessToken("refreshed", 9999999999),
    ]
    client = ArmClient(credential)
    client.session = Mock()
    client.session.request.return_value = arm_response(200)
    for _ in range(3):
        client.request("GET", "/resource")
    assert credential.get_token.call_count == 2
    assert [
        call.kwargs["headers"]["Authorization"] for call in client.session.request.call_args_list
    ] == ["Bearer expiring", "Bearer refreshed", "Bearer refreshed"]


def test_send_report_requires_matching_confirmation(monkeypatch) -> None:
    post = Mock(return_value=Mock(status_code=200, json=lambda: {"status": "Sent", "runId": "run1"}))
    monkeypatch.setattr("monitor.requests.post", post)
    send_report("https://example.com/trigger", {"runId": "run1"})
    assert post.call_count == 1


@pytest.mark.parametrize("status,body", [
    (202, {}), (502, {"status": "Failed"}),
    (200, {"status": "Sent", "runId": "different"}),
    (200, {"status": "Failed", "runId": "run1"}), (200, []),
])
def test_send_report_rejects_unconfirmed_delivery(monkeypatch, status, body) -> None:
    post = Mock(return_value=Mock(status_code=status, json=lambda: body))
    monkeypatch.setattr("monitor.requests.post", post)
    with pytest.raises(RuntimeError, match="Email|acknowledge"):
        send_report("https://example.com/trigger?sig=secret", {"runId": "run1"})
    assert post.call_count == 1


def test_send_report_does_not_log_secret_or_retry_ambiguous_timeout(monkeypatch) -> None:
    post = Mock(side_effect=requests.Timeout("https://example.com/trigger?sig=secret"))
    monkeypatch.setattr("monitor.requests.post", post)
    with pytest.raises(RuntimeError) as error:
        send_report("https://example.com/trigger?sig=secret", {"runId": "run1"})
    assert "secret" not in str(error.value)
    assert error.value.__suppress_context__
    assert post.call_count == 1


def configure_main(monkeypatch):
    for name, value in {
        "SUBSCRIPTION_ID": "test-subscription", "EMAIL_TO": "owner@example.com",
        "STORAGE_ACCOUNT": "reportsaccount", "REPORT_CONTAINER": "reports",
        "LOGIC_APP_TRIGGER_URL": "https://example.com/trigger", "COST_THRESHOLD_USD": "100",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("monitor.DefaultAzureCredential", Mock())
    monkeypatch.setattr("monitor.ArmClient", Mock())
    upload = Mock(return_value={"json": "https://example.com/report.json"})
    send = Mock()
    monkeypatch.setattr("monitor.upload_reports", upload)
    monkeypatch.setattr("monitor.send_report", send)
    monkeypatch.setattr("monitor.enrich_activity_history", Mock())
    return upload, send


def test_main_reports_high_cost_unknown_and_keeps_complete_day_window(monkeypatch) -> None:
    import json

    upload, send = configure_main(monkeypatch)
    costs = Mock(return_value=[{
        "ResourceId": "/subscriptions/test-subscription/resourceGroups/rg/providers/unsupported/type/resource",
        "ResourceType": "unsupported/type", "ResourceGroupName": "rg", "Cost": 101, "Currency": "USD",
    }])
    monkeypatch.setattr("monitor.cost_rows", costs)
    monitor.main()
    window_start, window_end = costs.call_args.args[-2:]
    assert window_end - window_start == timedelta(days=30)
    assert window_start.hour == window_end.hour == window_start.minute == window_end.minute == 0
    artifacts = upload.call_args.args[-1]
    report = json.loads(artifacts["json"][0])
    assert report["findings"][0]["classification"] == "Unknown"
    assert report["findings"][0]["idle_likelihood"] == "Not assessed"
    assert report["findings"][0]["last_observed_activity_at"] == "Not tracked (no usage metric for this resource type)"
    assert "creator_alias" not in report["findings"][0]
    assert "last_user_alias" not in report["findings"][0]
    payload = send.call_args.args[1]
    assert "1 need review" in payload["subject"]
    assert "Needs review: 1" in payload["html"]
    assert payload["runId"] == report["runId"]
    assert set(artifacts) == {"json", "csv", "html"}


def test_cost_failure_prevents_report_and_sends_not_scanned_notice(monkeypatch) -> None:
    upload, send = configure_main(monkeypatch)
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=RuntimeError("throttled")))
    with pytest.raises(RuntimeError, match="Failed subscriptions: test-subscription"):
        monitor.main()
    upload.assert_not_called()
    send.assert_called_once()
    assert send.call_args.args[1]["subject"].endswith(": not scanned (Failed)")


def test_blob_failure_prevents_success_email(monkeypatch) -> None:
    upload, send = configure_main(monkeypatch)
    monkeypatch.setattr("monitor.cost_rows", Mock(return_value=[]))
    upload.side_effect = RuntimeError("storage failed")
    with pytest.raises(RuntimeError, match="Failed subscriptions: test-subscription"):
        monitor.main()
    send.assert_not_called()


def test_notification_failure_fails_main(monkeypatch) -> None:
    upload, send = configure_main(monkeypatch)
    monkeypatch.setattr("monitor.cost_rows", Mock(return_value=[]))
    send.side_effect = RuntimeError("Email not confirmed")
    with pytest.raises(RuntimeError, match="Failed subscriptions: test-subscription"):
        monitor.main()
    upload.assert_called_once()


def _http_error(status: int, url: str, body: dict | None = None) -> requests.HTTPError:
    import json

    response = requests.Response()
    response.status_code = status
    response.url = url
    response._content = json.dumps(body).encode() if body is not None else b""
    return requests.HTTPError(f"{status} Client Error", response=response)


ARM_DENIED = {"error": {
    "code": "AuthorizationFailed",
    "message": "The client '<mi>' does not have authorization to perform action "
               "'Microsoft.CostManagement/query/action' over scope '/subscriptions/f92fab0a-38b9-44ed-b800-2ed55fa1b9d9'.",
}}


def _configure_two_subscriptions(monkeypatch) -> tuple[Mock, Mock]:
    import json

    upload, send = configure_main(monkeypatch)
    monkeypatch.delenv("SUBSCRIPTION_ID")
    monkeypatch.setenv("SCAN_CONFIG_JSON", json.dumps({
        "subscriptions": [
            {"id": "c920e969-c175-44e3-a64b-d3009bafe279", "name": "Dev"},
            {"id": "f92fab0a-38b9-44ed-b800-2ed55fa1b9d9", "name": "Second"},
        ],
        "repositories": [], "usage_enabled": False,
    }))
    return upload, send


@pytest.mark.parametrize("status", [403, 401])
def test_subscription_without_permission_gets_its_own_notice_not_in_other_reports(monkeypatch, caplog, status) -> None:
    import json

    upload, send = _configure_two_subscriptions(monkeypatch)
    denied = _http_error(
        status, "https://management.azure.com/subscriptions/f92fab0a-38b9-44ed-b800-2ed55fa1b9d9"
        "/providers/Microsoft.CostManagement/query?api-version=2023-03-01", ARM_DENIED,
    )
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[[], denied]))
    monitor.main()
    assert send.call_count == 2
    report, notice = (call.args[1] for call in send.call_args_list)
    assert report["runId"].endswith("c920e969-c175-44e3-a64b-d3009bafe279")
    assert "not scanned" not in report["subject"] and "f92fab0a" not in report["html"]
    assert "scanIssues" not in json.loads(upload.call_args.args[-1]["json"][0])
    assert notice["subject"] == (
        "RAI cost monitor [Second / f92fab0a-38b9-44ed-b800-2ed55fa1b9d9]: not scanned (no permission)"
    )
    assert notice["runId"].endswith("f92fab0a-38b9-44ed-b800-2ed55fa1b9d9/not-scanned")
    email = notice["html"]
    assert "This subscription could not be scanned in this run" in email
    assert f"HTTP {status} AuthorizationFailed: The client &#x27;&lt;mi&gt;&#x27; does not have authorization" in email
    assert "Skipped: no permission" in email and "the denied call needed Cost Management Reader" in email
    assert "Second (f92fab0a-38b9-44ed-b800-2ed55fa1b9d9) skipped: no permission" in caplog.text
    assert "AuthorizationFailed" in caplog.text


def test_permission_skip_names_reader_for_inventory_calls(monkeypatch) -> None:
    _, send = _configure_two_subscriptions(monkeypatch)
    denied = _http_error(403, "https://management.azure.com/subscriptions/f92fab0a-38b9-44ed-b800-2ed55fa1b9d9/resources")
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[[], denied]))
    monitor.main()
    email = send.call_args.args[1]["html"]
    assert "the denied call needed Reader" in email and "HTTP 403" in email


def test_other_http_errors_still_fail_the_run_and_are_listed(monkeypatch) -> None:
    _, send = _configure_two_subscriptions(monkeypatch)
    error = _http_error(404, "https://management.azure.com/subscriptions/f92fab0a-38b9-44ed-b800-2ed55fa1b9d9/x")
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[[], error]))
    with pytest.raises(RuntimeError, match="Failed subscriptions: f92fab0a"):
        monitor.main()
    assert send.call_count == 2
    assert "f92fab0a" not in send.call_args_list[0].args[1]["html"]
    email = send.call_args.args[1]["html"]
    assert ">Failed</span></td>" in email and ">HTTP 404</td>" in email


def test_all_subscriptions_without_permission_send_one_notice_each_without_failing(monkeypatch) -> None:
    upload, send = _configure_two_subscriptions(monkeypatch)
    denied = _http_error(403, "https://management.azure.com/subscriptions/x/providers/Microsoft.CostManagement/query", ARM_DENIED)
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[denied, denied]))
    monitor.main()
    upload.assert_not_called()
    payloads = [call.args[1] for call in send.call_args_list]
    assert [payload["subject"] for payload in payloads] == [
        "RAI cost monitor [Dev / c920e969-c175-44e3-a64b-d3009bafe279]: not scanned (no permission)",
        "RAI cost monitor [Second / f92fab0a-38b9-44ed-b800-2ed55fa1b9d9]: not scanned (no permission)",
    ]
    assert all(payload["to"] == "owner@example.com" for payload in payloads)
    assert all(payload["html"].count("AuthorizationFailed") == 1 for payload in payloads)


def test_failed_error_email_fails_the_run(monkeypatch) -> None:
    _, send = _configure_two_subscriptions(monkeypatch)
    denied = _http_error(403, "https://management.azure.com/subscriptions/x/providers/Microsoft.CostManagement/query")
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[denied, denied]))
    send.side_effect = RuntimeError("Email not confirmed")
    with pytest.raises(RuntimeError, match="scan-issue notification"):
        monitor.main()


def test_send_report_rejects_invalid_json(monkeypatch) -> None:
    post = Mock(return_value=Mock(status_code=200))
    post.return_value.json.side_effect = ValueError("invalid JSON")
    monkeypatch.setattr("monitor.requests.post", post)
    with pytest.raises(RuntimeError, match="invalid email acknowledgement"):
        send_report("https://example.com/trigger", {"runId": "run1"})

def test_deleted_resource_is_not_found_and_skips_history() -> None:
    response = Mock(status_code=404)
    response.json.return_value = {"error": {"code": "ResourceNotFound", "message": "gone"}}
    client = Mock()
    client.request.side_effect = requests.HTTPError(response=response)
    result = assess(client, "/resource", EVENTHUB, START, END)
    assert result.classification == NOT_FOUND
    assert result.activity is not None and result.activity.last_observed_at == "Not found"
    assert "HTTP 404" in result.evidence


def test_statuses_and_activity_have_distinct_colours() -> None:
    findings = [
        Finding("/a", "rg", "type", "idle", 500, "USD", "Idle candidate", "zero",
                last_observed_activity_at="Not observed in last 90 days"),
        Finding("/b", "rg", "type", "gone", 400, "USD", NOT_FOUND, "404", last_observed_activity_at="Not found"),
        Finding("/c", "rg", "type", "gaps", 300, "USD", ZERO_USAGE_INCOMPLETE, "gaps",
                last_observed_activity_at="Unknown: telemetry incomplete"),
        Finding("/d", "rg", "type", "unknown", 200, "USD", "Unknown", "no rule"),
    ]
    page = monitor.render_html(findings, START, END, 100)
    for classification, tone in (("Idle candidate", "amber"), (NOT_FOUND, "red"),
                                 (ZERO_USAGE_INCOMPLETE, "orange"), ("Unknown", "gray")):
        assert monitor.badge(classification, tone) in page
    assert len({monitor.TONES[tone][0] for tone in ("amber", "red", "orange", "gray", "green", "purple")}) == 6
    assert monitor.badge("Not observed in last 90 days", "amber") in page
    assert monitor.badge("Unknown: telemetry incomplete", "orange") in page
    assert monitor.activity_tone("2026-08-20T00:00:00Z") == "green"
    assert monitor.activity_tone("Not found") == "red"
    assert monitor.activity_tone("Unknown: metrics query failed") == "purple"
    assert monitor.activity_tone("Not tracked (no usage metric for this resource type)") == "gray"
    assert "Needs review: 3" in page and "1 Unknown, 1 ZeroUsageButIncompleteData, 1 Not found" in page
