import csv
import io
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock

import pytest
import requests

import monitor
from config import MonitorConfig, SubscriptionConfig
from monitor import MetricEvidence, list_usage, render_usage_csv, render_usage_html, subscription_resources


SUB1 = "c920e969-c175-44e3-a64b-d3009bafe279"
SUB2 = "f92fab0a-38b9-44ed-b800-2ed55fa1b9d9"
START = datetime(2026, 11, 1, tzinfo=timezone.utc)
END = START + timedelta(days=30)
RESOURCE_ID = f"/subscriptions/{SUB1}/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/store1"


def sources(status="No matches"):
    return {
        "status": status, "evidence": "Likely consumers only, not proof of callers",
        "matches": [], "errors": [], "truncated": False,
    }


def inventory():
    return [
        {"id": RESOURCE_ID, "type": "Microsoft.Storage/storageAccounts", "name": "store1"},
        {"id": RESOURCE_ID + "/unknown", "type": "unsupported/type", "name": "<unknown>"},
    ]


def test_inventory_reads_every_page():
    next_url = f"{monitor.ARM}/subscriptions/{SUB1}/resources?api-version=2021-04-01&$skiptoken=next"
    client = Mock()
    client.request.side_effect = [
        Mock(json=lambda: {"value": inventory()[:1], "nextLink": next_url}),
        Mock(json=lambda: {"value": inventory()[1:]}),
    ]
    assert subscription_resources(client, SUB1) == inventory()
    assert client.request.call_args.args == ("GET", next_url)


@pytest.mark.parametrize("next_url", [
    "https://example.com/next",
    f"{monitor.ARM}/subscriptions/{SUB2}/resources?api-version=2021-04-01",
])
def test_inventory_rejects_unexpected_next_link(next_url):
    client = Mock()
    client.request.return_value.json.return_value = {"value": [], "nextLink": next_url}
    with pytest.raises(RuntimeError, match="unexpected pagination"):
        subscription_resources(client, SUB1)
    assert client.request.call_count == 1


def test_inventory_rejects_repeated_pages_and_cross_subscription_rows():
    client = Mock()
    client.request.return_value.json.return_value = {
        "value": [], "nextLink": f"{monitor.ARM}/subscriptions/{SUB1}/resources?api-version=2021-04-01",
    }
    with pytest.raises(RuntimeError, match="repeated"):
        subscription_resources(client, SUB1)
    client.request.return_value.json.return_value = {
        "value": [{"id": f"/subscriptions/{SUB2}/resource", "type": "unsupported/type"}],
    }
    with pytest.raises(ValueError, match="another subscription"):
        subscription_resources(client, SUB1)


def configure_usage(monkeypatch):
    monkeypatch.setattr(monitor, "subscription_resources", Mock(return_value=inventory()))
    monkeypatch.setattr(monitor, "metric_definitions", Mock(return_value={"transactions": "Transactions"}))
    totals = Mock(return_value={"Transactions": MetricEvidence(120, 30, 30, "Total")})
    monkeypatch.setattr(monitor, "metric_totals", totals)
    searcher = Mock()
    searcher.references.return_value = sources()
    return totals, searcher


def test_usage_includes_all_resources_with_separate_metric_and_coverage(monkeypatch):
    totals, searcher = configure_usage(monkeypatch)
    result = list_usage(Mock(), SUB1, START, END, searcher)
    assert len(result) == 2
    storage, unsupported = result
    assert storage["subscription_id"] == SUB1
    assert storage["status"] == "Complete"
    assert storage["metrics"]["Transactions"]["observed_sum"] == 120
    assert storage["metrics"]["Transactions"]["covered_days"] == 30
    assert storage["metrics"]["Transactions"]["aggregation"] == "Total"
    assert unsupported["status"] == "Unavailable"
    assert unsupported["metrics"] == {}
    assert "does not mean zero" in unsupported["evidence"]
    assert "No matches" == storage["sources"]["status"]
    assert searcher.references.call_count == 2
    assert totals.call_count == 1
    assert totals.call_args.args[3:5] == (START, END)


def test_application_gateway_usage_history_inputs_and_exports_share_the_idle_rule(monkeypatch):
    totals, searcher = configure_usage(monkeypatch)
    resource_id = RESOURCE_ID.replace("Microsoft.Storage/storageAccounts/store1", "Microsoft.Network/applicationGateways/rai-appgw")
    monkeypatch.setattr(monitor, "subscription_resources", Mock(return_value=[{
        "id": resource_id, "name": "rai-appgw", "type": "Microsoft.Network/applicationGateways",
    }]))
    names = ("TotalRequests", "FailedRequests", "CurrentConnections")
    monkeypatch.setattr(monitor, "metric_definitions", Mock(return_value={name.casefold(): name for name in names}))
    totals.return_value = {
        name: MetricEvidence(0, 30, 30, "Total", last_day_covered=True) for name in names
    }
    usage = list_usage(Mock(), SUB1, START, END, searcher)
    item = usage[0]
    assert item["status"] == "Complete"
    assert item["required_metrics"] == list(names)
    assert "Application Gateway" in item["signal"]
    assert totals.call_args.args[5] == dict.fromkeys(names, "Total")
    assert monitor.past_day_activity(item, END) == "Zero"
    cached_client = Mock()
    assessment = monitor.assess(cached_client, resource_id, item["resource_type"], START, END, usage=item)
    assert assessment.classification == "Idle candidate"
    cached_client.request.assert_not_called()
    for name in names:
        assert name in render_usage_csv(usage)
        assert name in render_usage_html(usage)


@pytest.mark.parametrize("metric_result,status", [
    ({}, "Unavailable"), ({"Transactions": MetricEvidence(0, 3, 30, "Total")}, "Partial"),
])
def test_usage_missing_or_partial_zeros_are_not_reported_as_complete(monkeypatch, metric_result, status):
    totals, searcher = configure_usage(monkeypatch)
    totals.return_value = metric_result
    result = list_usage(Mock(), SUB1, START, END, searcher)
    assert result[0]["status"] == status


def test_usage_metric_failure_is_explicit_and_does_not_skip_repository_search(monkeypatch):
    totals, searcher = configure_usage(monkeypatch)
    totals.side_effect = requests.Timeout("not to be included")
    result = list_usage(Mock(), SUB1, START, END, searcher)
    assert result[0]["status"] == "Unavailable"
    assert "Timeout" in result[0]["evidence"]
    assert "not to be included" not in result[0]["evidence"]
    assert searcher.references.call_count == 2


@pytest.mark.parametrize("status,code,action", [
    (403, "AuthorizationFailed", "permissions"),
    (404, "ResourceNotFound", "deleted"),
    (429, "TooManyRequests", "throttl"),
])
def test_unavailable_explains_http_failure_in_every_artifact(monkeypatch, status, code, action):
    totals, searcher = configure_usage(monkeypatch)
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps({"error": {"code": code, "message": "Provider <detail>"}}).encode()
    totals.side_effect = requests.HTTPError(response=response)
    item = list_usage(Mock(), SUB1, START, END, searcher)[0]
    assert item["status"] == "Unavailable"
    assert f"HTTP {status}" in item["evidence"] and code in item["evidence"]
    assert action in item["evidence"].lower()
    assert "Transactions" in item["evidence"]
    assert START.isoformat() in item["evidence"] and END.isoformat() in item["evidence"]
    assert code in render_usage_csv([item])
    assert "Provider &lt;detail&gt;" in render_usage_html([item])
    assert code in json.dumps(item)


def test_unavailable_missing_metric_lists_expected_and_available_metrics(monkeypatch):
    _, searcher = configure_usage(monkeypatch)
    monkeypatch.setattr(monitor, "metric_definitions", Mock(return_value={"other": "Other"}))
    item = list_usage(Mock(), SUB1, START, END, searcher)[0]
    assert item["status"] == "Unavailable"
    assert "Transactions" in item["evidence"] and "Other" in item["evidence"]
    assert "not zero" in item["evidence"]


def test_null_only_usage_explains_absent_numeric_buckets(monkeypatch):
    totals, searcher = configure_usage(monkeypatch)
    totals.return_value = {"Transactions": MetricEvidence(0, 0, 30, "Total")}
    item = list_usage(Mock(), SUB1, START, END, searcher)[0]
    assert item["status"] == "Unavailable"
    assert "0/30" in item["evidence"] and "null" in item["evidence"]
    assert "not zero" in item["evidence"]


def test_numeric_zero_buckets_without_a_complete_day_are_partial(monkeypatch):
    totals, searcher = configure_usage(monkeypatch)
    totals.return_value = {"Transactions": MetricEvidence(0, 0, 30, "Total", observed_points=1)}
    item = list_usage(Mock(), SUB1, START, END, searcher)[0]
    assert item["status"] == "Partial"
    assert item["metrics"]["Transactions"]["observed_points"] == 1
    assert "numeric bucket timestamps observed=1" in item["evidence"]


def test_usage_csv_and_html_preserve_unavailable_resources_and_escape_content(monkeypatch):
    _, searcher = configure_usage(monkeypatch)
    reference = sources("Matched")
    reference["matches"] = [{
        "repository": "<repo>", "path": "/config&deploy.json",
        "url": "https://dev.azure.com/org/proj/_git/repo?path=a&version=GBmain",
        "matched_term": "store1",
    }]
    reference["errors"] = [{"repository": "<failed>", "error": "HTTP 403"}]
    reference["truncated"] = True
    searcher.references.return_value = reference
    result = list_usage(Mock(), SUB1, START, END, searcher)
    text = render_usage_html(result)
    assert "&lt;unknown&gt;" in text and "<unknown>" not in text
    assert "&lt;repo&gt;" in text
    assert "path=a&amp;version=GBmain" in text
    assert "Repository results truncated" in text
    assert "HTTP 403" not in text
    assert "not verified request origins" in text
    rows = list(csv.DictReader(io.StringIO(render_usage_csv(result))))
    assert len(rows) == 2
    assert rows[0]["observed_sum"] == "120"
    assert rows[1]["observed_sum"] == ""
    assert json.loads(rows[0]["repository_evidence"])["truncated"]
    assert "HTTP 403" in rows[0]["repository_evidence"]


def test_usage_html_omits_consumer_column_when_no_repository_matches(monkeypatch):
    _, searcher = configure_usage(monkeypatch)
    reference = sources("Unavailable")
    reference["errors"] = [{"repository": "repo", "error": "HTTP 401"}]
    searcher.references.return_value = reference
    text = render_usage_html(list_usage(Mock(), SUB1, START, END, searcher))
    assert "Usage / transactions: 2 resources</h3>" in text
    assert "Likely consumers" not in text and "HTTP 401" not in text
    assert "column is omitted" in text
    assert text.count("<th ") == 4
    assert "Transactions" in text


def configure_multi_main(monkeypatch):
    config = MonitorConfig(
        subscriptions=(
            SubscriptionConfig(SUB1, "First <subscription>", "first@example.com"),
            SubscriptionConfig(SUB2, "Second subscription", "second@example.com"),
        ),
        repositories=(),
        usage_enabled=True,
    )
    monkeypatch.setattr(monitor, "load_config", Mock(return_value=config))
    monkeypatch.setattr(monitor, "DefaultAzureCredential", Mock())
    monkeypatch.setattr(monitor, "ArmClient", Mock())
    monkeypatch.setattr(monitor, "RepositorySearcher", Mock())
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    monkeypatch.setenv("COST_THRESHOLD_USD", "100")
    monkeypatch.setenv("STORAGE_ACCOUNT", "reports")
    monkeypatch.setenv("LOGIC_APP_TRIGGER_URL", "https://example.com/trigger")
    costs = Mock(return_value=[])
    upload = Mock(return_value={})
    send = Mock()
    usage = Mock(return_value=[])
    monkeypatch.setattr(monitor, "cost_rows", costs)
    monkeypatch.setattr(monitor, "upload_reports", upload)
    monkeypatch.setattr(monitor, "send_report", send)
    monkeypatch.setattr(monitor, "list_usage", usage)
    return costs, upload, send, usage


def test_main_keeps_subscription_emails_recipients_artifacts_and_usage_isolated(monkeypatch):
    costs, upload, send, usage = configure_multi_main(monkeypatch)
    costs.side_effect = [
        [{"ResourceId": RESOURCE_ID, "ResourceType": "unsupported/type", "Cost": 123}],
        [],
    ]
    usage.side_effect = [[{
        "subscription_id": sub_id,
        "resource_id": RESOURCE_ID.replace(SUB1, sub_id),
        "resource_name": f"low-cost-active-{index}",
        "resource_type": "Microsoft.Storage/storageAccounts",
        "status": "Complete",
        "signal": "Storage transactions",
        "metrics": {"Transactions": {
            "observed_sum": index + 10, "aggregation": "Total", "interval": "P1D",
            "covered_days": 30, "expected_days": 30, "last_nonzero_at": None,
        }},
        "evidence": "30-day observed usage",
        "sources": sources(),
    }] for index, sub_id in enumerate((SUB1, SUB2))]
    monitor.main()
    assert [call.args[1] for call in costs.call_args_list] == [SUB1, SUB2]
    assert [call.args[1] for call in usage.call_args_list] == [SUB1, SUB2]
    assert send.call_count == upload.call_count == 2
    first, second = [call.args[1] for call in send.call_args_list]
    assert first["to"] == "first@example.com"
    assert second["to"] == "second@example.com"
    assert first["runId"] != second["runId"]
    assert first["runId"].endswith(SUB1) and second["runId"].endswith(SUB2)
    assert SUB1 in first["subject"] and SUB2 not in first["subject"]
    assert SUB2 in second["subject"] and SUB1 not in second["subject"]
    assert "First &lt;subscription&gt;" in first["html"]
    assert "low-cost-active-0" in first["html"] and "low-cost-active-1" not in first["html"]
    assert "low-cost-active-1" in second["html"] and "low-cost-active-0" not in second["html"]
    for call, subscription_id in zip(upload.call_args_list, (SUB1, SUB2), strict=True):
        artifacts = call.args[-1]
        assert "usage.csv" in artifacts
        report = json.loads(artifacts["json"][0])
        assert report["subscriptionId"] == subscription_id
        assert all(finding["resource_id"].startswith(f"/subscriptions/{subscription_id}/") for finding in report["findings"])
        assert report["usage"][0]["subscription_id"] == subscription_id
        assert report["usage"][0]["metrics"]["Transactions"]["observed_sum"] > 0


@pytest.mark.parametrize("failure_stage", ["cost", "email", "inventory"])
def test_main_attempts_other_subscriptions_but_fails_job_when_one_fails(monkeypatch, failure_stage):
    costs, upload, send, usage = configure_multi_main(monkeypatch)
    if failure_stage == "cost":
        costs.side_effect = [RuntimeError("Cost throttled"), []]
    elif failure_stage == "email":
        send.side_effect = [RuntimeError("Email not confirmed"), None]
    else:
        usage.side_effect = [requests.HTTPError("Inventory forbidden"), []]
    with pytest.raises(RuntimeError, match=SUB1):
        monitor.main()
    assert costs.call_count == 2
    subjects = [call.args[1]["subject"] for call in send.call_args_list]
    assert any(SUB2 in subject and "not scanned" not in subject for subject in subjects)
    assert any(SUB1 in subject and "not scanned" in subject for subject in subjects) == (failure_stage != "email")
    assert upload.call_count == (2 if failure_stage == "email" else 1)


def test_scan_rejects_foreign_subscription_findings(monkeypatch):
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[
        {"ResourceId": RESOURCE_ID.replace(SUB1, SUB2), "ResourceType": "unsupported/type", "Cost": 101},
    ]))
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    with pytest.raises(ValueError, match="another subscription"):
        monitor.scan_subscription(Mock(), SUB1, START, END, 100)


@pytest.mark.parametrize("threshold", ["NaN", "inf", "-1"])
def test_invalid_threshold_fails_before_network(monkeypatch, threshold):
    costs, _, _, _ = configure_multi_main(monkeypatch)
    monkeypatch.setenv("COST_THRESHOLD_USD", threshold)
    with pytest.raises(ValueError, match="finite nonnegative"):
        monitor.main()
    costs.assert_not_called()


def zero_eventhub_usage():
    item = {
        "subscription_id": SUB1,
        "resource_id": RESOURCE_ID.replace("Microsoft.Storage/storageAccounts/store1", "Microsoft.EventHub/namespaces/idle"),
        "resource_name": "idle",
        "resource_type": "Microsoft.EventHub/namespaces",
        "status": "Complete",
        "signal": "Event Hubs traffic",
        "required_metrics": ["IncomingMessages", "OutgoingMessages", "IncomingBytes", "OutgoingBytes"],
        "metrics": {},
        "evidence": "30-day observed usage",
        "sources": sources(),
    }
    item["metrics"] = {name: {
        "observed_sum": 0, "aggregation": "Total", "interval": "P1D",
        "covered_days": 30, "expected_days": 30, "last_nonzero_at": None,
    } for name in item["required_metrics"]}
    return item


def test_zero_threshold_includes_unbilled_inventory_and_reuses_usage(monkeypatch):
    item = zero_eventhub_usage()
    costs = Mock(return_value=[])
    monkeypatch.setattr(monitor, "cost_rows", costs)
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    client = Mock()
    findings = monitor.scan_subscription(client, SUB1, START, END, 0, usage=[item])
    assert len(findings) == 1
    assert findings[0].cost == 0
    assert findings[0].classification == "Idle candidate"
    assert "Idle candidates: 1" in monitor.render_html(findings, START, END, 0)
    assert "No minimum cost" in monitor.render_html(findings, START, END, 0)
    client.request.assert_not_called()


def test_cached_partial_zeros_never_become_idle(monkeypatch):
    item = zero_eventhub_usage()
    item["metrics"]["IncomingMessages"]["covered_days"] = 0
    item["status"] = "Partial"
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[]))
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    assert monitor.scan_subscription(Mock(), SUB1, START, END, 0, usage=[item])[0].classification == (
        monitor.ZERO_USAGE_INCOMPLETE
    )


def test_cached_metric_failure_keeps_error_without_querying_again(monkeypatch):
    item = zero_eventhub_usage()
    item.update(status="Unavailable", metrics={}, evidence="HTTP 403 AuthorizationFailed; check permissions")
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[]))
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    client = Mock()
    finding = monitor.scan_subscription(client, SUB1, START, END, 0, usage=[item])[0]
    assert finding.classification == "Unknown"
    assert "HTTP 403 AuthorizationFailed" in finding.evidence
    client.request.assert_not_called()


def test_zero_threshold_deduplicates_inventory(monkeypatch):
    item = zero_eventhub_usage()
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[]))
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    assert len(monitor.scan_subscription(Mock(), SUB1, START, END, 0, usage=[item, item])) == 1


def test_zero_threshold_keeps_billed_cost_without_duplicate_inventory_rows(monkeypatch):
    item = zero_eventhub_usage()
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[{
        "ResourceId": item["resource_id"].lower(), "ResourceType": item["resource_type"],
        "ResourceGroupName": "rg", "Cost": 12, "Currency": "USD",
    }]))
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    findings = monitor.scan_subscription(Mock(), SUB1, START, END, 0, usage=[item])
    assert len(findings) == 1 and findings[0].cost == 12
    assert findings[0].classification == "Idle candidate"


def test_main_applies_per_subscription_threshold_to_collection_and_delivery(monkeypatch):
    _, upload, _, _ = configure_multi_main(monkeypatch)
    config = MonitorConfig((
        SubscriptionConfig(SUB1, "First", "first@example.com", 0),
        SubscriptionConfig(SUB2, "Second", "second@example.com"),
    ), ())
    monkeypatch.setattr(monitor, "load_config", Mock(return_value=config))
    collect = Mock(return_value=([], []))
    monkeypatch.setattr(monitor, "collect_subscription", collect)
    monitor.main()
    assert [call.args[4] for call in collect.call_args_list] == [0, 100]
    reports = [json.loads(call.args[-1]["json"][0]) for call in upload.call_args_list]
    assert [report["costThresholdUsd"] for report in reports] == [0, 100]
    assert "No minimum cost" in upload.call_args_list[0].args[-1]["html"][0]


def test_zero_threshold_inventories_resources_when_usage_export_is_disabled(monkeypatch):
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[]))
    monkeypatch.setattr(monitor, "subscription_resources", Mock(return_value=inventory()[1:]))
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    listing = Mock()
    monkeypatch.setattr(monitor, "list_usage", listing)
    findings, usage = monitor.collect_subscription(
        Mock(), SubscriptionConfig(SUB1, "First", "owner@example.com", 0), START, END, 0, Mock(), False,
    )
    assert len(findings) == 1 and findings[0].cost == 0
    assert findings[0].classification == "Unknown" and usage is None
    listing.assert_not_called()
    monitor.subscription_resources.assert_called_once()


@pytest.mark.parametrize("threshold,costs", [(100, [101]), (0, [0, 100, 101])])
def test_cost_threshold_boundary_is_consistent_in_scan_and_html(monkeypatch, threshold, costs):
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[
        {"ResourceId": RESOURCE_ID + f"/{cost}", "ResourceType": "unsupported/type", "Cost": cost}
        for cost in (0, 100, 101)
    ]))
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    findings = monitor.scan_subscription(Mock(), SUB1, START, END, threshold, usage=[])
    assert sorted(finding.cost for finding in findings) == costs
    assert f"Needs review: {len(costs)}" in monitor.render_html(findings, START, END, threshold)


def test_zero_threshold_rejects_foreign_inventory(monkeypatch):
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[]))
    item = zero_eventhub_usage()
    item["resource_id"] = item["resource_id"].replace(SUB1, SUB2)
    with pytest.raises(ValueError, match="another subscription"):
        monitor.scan_subscription(Mock(), SUB1, START, END, 0, usage=[item])


def test_usage_summary_distinguishes_zero_observations_from_idle_rules(monkeypatch):
    totals, searcher = configure_usage(monkeypatch)
    totals.return_value = {"Transactions": MetricEvidence(0, 30, 30, "Total")}
    text = render_usage_html(list_usage(Mock(), SUB1, START, END, searcher))
    assert "Complete zero observed usage: 1" in text
    assert "Not measured: 1 (not tracked: 1)" in text
    assert "validated idle rule" in text
    assert "Unavailable" not in text


@pytest.mark.parametrize("status,label", [
    (404, "Resource not found"), (403, "No permission"), (401, "No permission"),
    (429, "Throttled"), (500, "Query failed"),
])
def test_usage_failures_show_specific_reason(monkeypatch, status, label):
    totals, searcher = configure_usage(monkeypatch)
    response = requests.Response()
    response.status_code = status
    totals.side_effect = requests.HTTPError(f"{status} error", response=response)
    result = list_usage(Mock(), SUB1, START, END, searcher)
    assert result[0]["status"] == "Unavailable"
    assert monitor.usage_status_label(result[0])[0] == label
    text = render_usage_html(result)
    assert f">{label}<" in text and f"<strong>{label}</strong>:" in text


def test_missing_metrics_and_empty_telemetry_have_distinct_labels(monkeypatch):
    totals, searcher = configure_usage(monkeypatch)
    totals.return_value = {"Transactions": MetricEvidence(0, 0, 30, "Total")}
    result = list_usage(Mock(), SUB1, START, END, searcher)
    assert monitor.usage_status_label(result[0])[0] == "No data reported"
    item = dict(result[0], unavailable_reason="metrics_not_published", metrics={})
    assert monitor.usage_status_label(item)[0] == "Metrics not published"
    assert monitor.usage_status_label(dict(result[0], status="Complete")) == ("Complete", "")


def rg_usage(group, name, metrics=None, required=None):
    return {
        "subscription_id": SUB1,
        "resource_id": f"/subscriptions/{SUB1}/resourceGroups/{group}/providers/Microsoft.Test/items/{name}",
        "resource_name": name,
        "resource_type": "Microsoft.Test/items",
        "required_metrics": required if required is not None else list(metrics or {}),
        "metrics": metrics or {},
        "status": "Complete" if metrics else "Unavailable",
        "signal": "Test calls",
        "evidence": "Test evidence",
        "sources": sources(),
    }


def day_metric(last_nonzero_at=None, last_day_covered=True, unavailable_reason=""):
    return {
        "observed_sum": 1 if last_nonzero_at else 0, "aggregation": "Total", "interval": "P1D",
        "covered_days": 30, "expected_days": 30, "last_nonzero_at": last_nonzero_at,
        "unavailable_reason": unavailable_reason, "observed_points": 30, "last_day_covered": last_day_covered,
    }


def test_resource_group_summary_lists_idle_groups_first():
    yesterday = (END - timedelta(days=1)).isoformat()
    older = (END - timedelta(days=2)).isoformat()
    usage = [
        rg_usage("rg-busy", "zero", {"Calls": day_metric()}),
        rg_usage("rg-busy", "busy", {"Calls": day_metric(yesterday)}),
        rg_usage("RG-Idle", "old", {"Calls": day_metric(older)}),
        rg_usage("rg-idle", "nic"),
        rg_usage("rg-gap", "gap", {"Calls": day_metric(last_day_covered=False)}),
        rg_usage("rg-error", "err", {"Calls": day_metric(unavailable_reason="metric error")}),
        rg_usage("rg-missing", "missing", {"Calls": day_metric()}, required=["Calls", "Other"]),
    ]
    groups = monitor.summarize_resource_groups(usage, END)
    by_name = {group["resource_group"].casefold(): group for group in groups}
    assert [group["status"] for group in groups][0] == monitor.RG_IDLE
    assert by_name["rg-idle"]["status"] == monitor.RG_IDLE
    assert (by_name["rg-idle"]["resources"], by_name["rg-idle"]["zero_calls"], by_name["rg-idle"]["no_evidence"]) == (2, 1, 1)
    assert by_name["rg-busy"]["status"] == monitor.RG_ACTIVE
    assert by_name["rg-busy"]["active_resources"] == ["busy"]
    for name in ("rg-gap", "rg-error", "rg-missing"):
        assert by_name[name]["status"] == monitor.RG_NO_EVIDENCE
    text = monitor.render_html([], START, END, 100, usage=usage)
    day = (END - timedelta(days=1)).date()
    assert f"Idle resource groups on {day} (UTC): 1 of 5" in text
    assert "1 resource group(s) had 0 calls on" in text and "<strong>RG-Idle</strong>" in text
    summary, appendix = text.split("Appendix: details")
    assert summary.index("Idle resource groups on") < summary.index("Idle candidates by 30-day cost: 0")
    assert "rg-busy" not in summary
    assert "All resource groups" not in text
    assert appendix.index("A. Idle candidates: 0") < appendix.index("B. Needs review: 0")
    assert "C. Usage / transactions" in appendix and "D. How to read this report" in appendix
    assert f"#resource/subscriptions/{SUB1}/resourceGroups/RG-Idle" in text


def test_metric_totals_marks_last_day_coverage():
    client = Mock()
    points = [{"timeStamp": (START + timedelta(days=day)).isoformat(), "total": 0} for day in range(29)]
    client.request.return_value.json.return_value = {
        "interval": "P1D",
        "value": [{"name": {"value": "Transactions"}, "timeseries": [{"data": points}]}],
    }
    assert not monitor.metric_totals(client, RESOURCE_ID, ["Transactions"], START, END)["Transactions"].last_day_covered
    points.append({"timeStamp": (END - timedelta(days=1)).isoformat(), "total": 0})
    assert monitor.metric_totals(client, RESOURCE_ID, ["Transactions"], START, END)["Transactions"].last_day_covered


def test_upload_reports_keeps_subscription_prefix_and_usage_export_name(monkeypatch):
    factory = MagicMock()
    service = factory.return_value.__enter__.return_value
    service.get_blob_client.side_effect = [
        Mock(url="https://reports.blob.core.windows.net/reports/sub/report.json"),
        Mock(url="https://reports.blob.core.windows.net/reports/sub/report.usage.csv"),
    ]
    monkeypatch.setattr(monitor, "BlobServiceClient", factory)
    prefix = f"2026/12/02/run/{SUB2}"
    urls = monitor.upload_reports(Mock(), "reports", "reports", prefix, {
        "json": ("{}", "application/json"),
        "usage.csv": ("metric,total\r\nTransactions,1\r\n", "text/csv"),
    })
    assert [call.args[1] for call in service.get_blob_client.call_args_list] == [
        f"{prefix}/report.json", f"{prefix}/report.usage.csv",
    ]
    assert set(urls) == {"json", "usage.csv"}
    factory.return_value.__exit__.assert_called_once()


def storage_inventory(count):
    return [
        {"id": f"{RESOURCE_ID}{index}", "type": "Microsoft.Storage/storageAccounts", "name": f"store1{index}"}
        for index in range(count)
    ]


def configure_search_filter(monkeypatch, sums):
    monkeypatch.setattr(monitor, "subscription_resources", Mock(return_value=storage_inventory(len(sums))))
    monkeypatch.setattr(monitor, "metric_definitions", Mock(return_value={"transactions": "Transactions"}))
    monkeypatch.setattr(monitor, "metric_totals", Mock(side_effect=[
        {"Transactions": MetricEvidence(value, 30, 30, "Total")} for value in sums
    ]))
    searcher = Mock()
    searcher.references.return_value = sources()
    return searcher


def test_repository_search_only_for_costly_top_quarter_usage(monkeypatch):
    # Top quarter of 8 resources is the top 2 by usage; only those above USD 250 are searched.
    searcher = configure_search_filter(monkeypatch, [800, 700, 600, 500, 400, 300, 200, 0])
    costs = {f"{RESOURCE_ID}{index}".casefold(): cost for index, cost in enumerate(
        [251, 250, 900, 900, 900, 900, 900, 900]
    )}
    result = list_usage(Mock(), SUB1, START, END, searcher, costs)
    searched = [call.args[0] for call in searcher.references.call_args_list]
    assert searched == [f"{RESOURCE_ID}0"]
    assert [item["sources"]["status"] for item in result[:3]] == ["No matches", "Not searched", "Not searched"]
    assert "USD 250" in result[1]["sources"]["evidence"] and "top 25%" in result[1]["sources"]["evidence"]
    assert all(item["sources"]["matches"] == [] for item in result)
    render_usage_csv(result)
    render_usage_html(result)


def test_zero_or_unavailable_usage_is_never_high(monkeypatch):
    searcher = configure_search_filter(monkeypatch, [0, 0])
    costs = {f"{RESOURCE_ID}{index}".casefold(): 1000 for index in range(2)}
    list_usage(Mock(), SUB1, START, END, searcher, costs)
    searcher.references.assert_not_called()
    assert monitor.high_usage_resources([{**zero_eventhub_usage(), "metrics": {}}]) == set()


def test_high_usage_ranks_within_resource_type_and_includes_ties():
    def item(resource_id, resource_type, value):
        return {
            "resource_id": resource_id, "resource_type": resource_type,
            "metrics": {"Requests": {"observed_sum": value}},
        }
    usage = [item("/a", "type/one", 5), item("/b", "type/one", 5), item("/c", "type/one", 1),
             item("/d", "type/two", 1)]
    assert monitor.high_usage_resources(usage) == {"/a", "/b", "/d"}


def test_collect_queries_costs_once_and_passes_them_to_usage(monkeypatch):
    rows = [
        {"ResourceId": RESOURCE_ID.lower(), "ResourceType": "unsupported/type", "Cost": 200},
        {"ResourceId": RESOURCE_ID.upper(), "ResourceType": "unsupported/type", "Cost": 100},
    ]
    costs = Mock(return_value=rows)
    listing = Mock(return_value=[])
    monkeypatch.setattr(monitor, "cost_rows", costs)
    monkeypatch.setattr(monitor, "list_usage", listing)
    monkeypatch.setattr(monitor, "enrich_activity_history", Mock())
    findings, _ = monitor.collect_subscription(
        Mock(), SubscriptionConfig(SUB1, "First", "owner@example.com", 100), START, END, 100, Mock(), True,
    )
    costs.assert_called_once()
    assert listing.call_args.args[5] == {RESOURCE_ID.casefold(): 300}
    assert sorted(finding.cost for finding in findings) == [200]


def test_cached_not_found_usage_is_reported_as_not_found(monkeypatch):
    item = zero_eventhub_usage()
    item.update(status="Unavailable", metrics={}, required_metrics=[], error_status=404,
                evidence="HTTP 404 ResourceNotFound")
    monkeypatch.setattr(monitor, "cost_rows", Mock(return_value=[]))
    history = Mock()
    monkeypatch.setattr(monitor, "enrich_activity_history", history)
    finding = monitor.scan_subscription(Mock(), SUB1, START, END, 0, usage=[item])[0]
    assert finding.classification == "Not found"
    assert history.call_args.args[1] == []
    assert finding.resource_name in monitor.render_html([finding], START, END, 0)

PG_ID = f"/subscriptions/{SUB1}/resourceGroups/rg/providers/Microsoft.DBforPostgreSQL/flexibleServers/pg1"


def configure_postgres(monkeypatch, transactions: MetricEvidence, connections: MetricEvidence):
    monkeypatch.setattr(monitor, "subscription_resources", Mock(return_value=[
        {"id": PG_ID, "type": "Microsoft.DBforPostgreSQL/flexibleServers", "name": "pg1"},
    ]))
    monkeypatch.setattr(monitor, "metric_definitions", Mock(return_value={
        "connections_succeeded": "connections_succeeded", "xact_total": "xact_total",
    }))
    totals = Mock(return_value={"connections_succeeded": connections, "xact_total": transactions})
    monkeypatch.setattr(monitor, "metric_totals", totals)
    searcher = Mock()
    searcher.references.return_value = sources()
    return totals, searcher


def test_postgres_queries_transactions_and_connections_together(monkeypatch):
    totals, searcher = configure_postgres(
        monkeypatch, MetricEvidence(500, 30, 30, "Total", observed_points=30), MetricEvidence(9000, 30, 30, "Total"),
    )
    item = list_usage(Mock(), SUB1, START, END, searcher)[0]
    queried, aggregations = totals.call_args.args[2], totals.call_args.args[5]
    assert queried == ["connections_succeeded", "xact_total"]
    assert aggregations == {"connections_succeeded": "Total", "xact_total": "Total"}
    assert set(item["metrics"]) == {"connections_succeeded", "xact_total"}
    assert item["required_metrics"] == ["xact_total"]
    assert item["status"] == "Complete"
    assert item["evidence"].startswith("Decided by xact_total; connections_succeeded shown for context.")


def test_postgres_falls_back_to_connections_without_enhanced_metrics(monkeypatch):
    _, searcher = configure_postgres(
        monkeypatch, MetricEvidence(0, 0, 30, "Total"), MetricEvidence(9000, 30, 30, "Total", observed_points=30),
    )
    item = list_usage(Mock(), SUB1, START, END, searcher)[0]
    assert item["required_metrics"] == ["connections_succeeded"]
    assert item["status"] == "Complete"
    assert "metrics.collector_database_activity=on" in item["evidence"]
    assert "decided by connections_succeeded instead" in item["evidence"]
    assert "xact_total" in render_usage_html([item])


def test_postgres_zero_transactions_with_full_coverage_is_idle_despite_background_connections(monkeypatch):
    _, searcher = configure_postgres(
        monkeypatch, MetricEvidence(0, 30, 30, "Total", observed_points=30), MetricEvidence(9000, 30, 30, "Total"),
    )
    item = list_usage(Mock(), SUB1, START, END, searcher)[0]
    result = monitor.assess(Mock(), PG_ID, "Microsoft.DBforPostgreSQL/flexibleServers", START, END, usage=item)
    assert result.classification == "Idle candidate"
    assert result.metrics == ("xact_total",)
    assert result.evidence.startswith("Decided by xact_total")


def test_postgres_assess_without_usage_pass_uses_preferred_metrics(monkeypatch):
    totals = Mock(return_value={
        "connections_succeeded": MetricEvidence(9000, 30, 30, "Total"),
        "xact_total": MetricEvidence(0, 0, 30, "Total"),
    })
    monkeypatch.setattr(monitor, "metric_definitions", Mock(return_value={
        "connections_succeeded": "connections_succeeded", "xact_total": "xact_total",
    }))
    monkeypatch.setattr(monitor, "metric_totals", totals)
    result = monitor.assess(Mock(), PG_ID, "Microsoft.DBforPostgreSQL/flexibleServers", START, END)
    assert totals.call_args.args[2] == ["connections_succeeded", "xact_total"]
    assert result.classification == "Active"
    assert result.metrics == ("connections_succeeded",)


class _FakeBlob:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def get_blob_properties(self):
        from azure.core.exceptions import ResourceNotFoundError
        if self.name not in self.store:
            raise ResourceNotFoundError("missing")
        return Mock(last_modified=self.store[self.name][1])

    def download_blob(self):
        return Mock(readall=Mock(return_value=self.store[self.name][0]))

    def upload_blob(self, data, overwrite, content_settings):
        assert overwrite
        self.store[self.name] = (data, datetime.now(timezone.utc))


def _fake_blob_service(monkeypatch, store):
    from unittest.mock import MagicMock

    factory = MagicMock()
    service = factory.return_value.__enter__.return_value
    service.get_blob_client.side_effect = lambda container, name: _FakeBlob(store, name)
    monkeypatch.setattr(monitor, "BlobServiceClient", factory)
    monkeypatch.setenv("COST_CACHE_HOURS", "4")
    monkeypatch.setenv("STORAGE_ACCOUNT", "reports")
    return factory


def test_cost_cache_reuses_recent_query_and_requeries_when_stale(monkeypatch):
    store: dict = {}
    _fake_blob_service(monkeypatch, store)
    live = Mock(return_value=[{"ResourceId": RESOURCE_ID, "Cost": 5}])
    monkeypatch.setattr(monitor, "cost_rows", live)
    assert monitor.cached_cost_rows(Mock(), SUB1, START, END) == [{"ResourceId": RESOURCE_ID, "Cost": 5}]
    assert monitor.cached_cost_rows(Mock(), SUB1, START, END) == [{"ResourceId": RESOURCE_ID, "Cost": 5}]
    assert live.call_count == 1
    (name,) = store
    assert name == f"cost-cache/{SUB1}/{START:%Y%m%d}-{END:%Y%m%d}.json"
    store[name] = (store[name][0], datetime.now(timezone.utc) - timedelta(hours=5))
    monitor.cached_cost_rows(Mock(), SUB1, START, END)
    assert live.call_count == 2


def test_cost_cache_is_per_subscription_and_window(monkeypatch):
    store: dict = {}
    _fake_blob_service(monkeypatch, store)
    live = Mock(return_value=[])
    monkeypatch.setattr(monitor, "cost_rows", live)
    monitor.cached_cost_rows(Mock(), SUB1, START, END)
    monitor.cached_cost_rows(Mock(), SUB2, START, END)
    monitor.cached_cost_rows(Mock(), SUB1, START + timedelta(days=1), END + timedelta(days=1))
    assert live.call_count == 3 and len(store) == 3


def test_cost_cache_failures_fall_back_to_live_query(monkeypatch, caplog):
    from azure.core.exceptions import HttpResponseError

    factory = _fake_blob_service(monkeypatch, {})
    factory.return_value.__enter__.return_value.get_blob_client.side_effect = HttpResponseError("denied")
    live = Mock(return_value=[{"Cost": 1}])
    monkeypatch.setattr(monitor, "cost_rows", live)
    assert monitor.cached_cost_rows(Mock(), SUB1, START, END) == [{"Cost": 1}]
    assert "Cost cache read failed" in caplog.text and "Cost cache write failed" in caplog.text


def test_cost_cache_disabled_by_default(monkeypatch):
    monkeypatch.delenv("COST_CACHE_HOURS", raising=False)
    factory = Mock()
    monkeypatch.setattr(monitor, "BlobServiceClient", factory)
    live = Mock(return_value=[])
    monkeypatch.setattr(monitor, "cost_rows", live)
    monitor.cached_cost_rows(Mock(), SUB1, START, END)
    factory.assert_not_called()


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "four"])
def test_invalid_cost_cache_hours_rejected(monkeypatch, value):
    monkeypatch.setenv("COST_CACHE_HOURS", value)
    with pytest.raises(ValueError, match="COST_CACHE_HOURS"):
        monitor.cost_cache_hours()


def test_job_cost_queries_wait_at_most_the_first_pass_budget(monkeypatch):
    costs, _, _, _ = configure_multi_main(monkeypatch)
    costs.side_effect = [_throttled(), [], _throttled()]
    monitor.main()
    assert {call.kwargs["budget"] for call in costs.call_args_list} == {monitor.COST_FIRST_PASS_BUDGET_SECONDS}
    assert monitor.COST_FIRST_PASS_BUDGET_SECONDS == 300


def _throttled():
    return monitor.CostDataUnavailable("Cost Management throttled (HTTP 429): required wait 1800s")


def test_throttled_cost_sends_one_report_with_http_429_costs_and_no_follow_up(monkeypatch):
    costs, upload, send, usage = configure_multi_main(monkeypatch)
    # Phase 1: SUB1 throttled, SUB2 fine; the retry after SUB1's scan is still throttled. Nothing else is queried.
    costs.side_effect = [_throttled(), [], _throttled()]
    monitor.main()
    assert costs.call_count == 3
    subjects = [call.args[1]["subject"] for call in send.call_args_list]
    assert len(subjects) == 2
    assert SUB1 in subjects[0] and "(costs unavailable: HTTP 429)" in subjects[0]
    assert SUB2 in subjects[1] and "unavailable" not in subjects[1]
    assert not any("Updated" in subject or "follows" in subject for subject in subjects)
    html_text = send.call_args_list[0].args[1]["html"]
    summary = html_text.split("Appendix: details")[0]
    callout_text = (
        "Costs unavailable (HTTP 429).</strong> Cost Management throttled this run (tenant-wide query quota), so "
        "this report has no costs. Idle candidates and needs-review items are based on usage only, across all "
        "resources. Costs return in the next scheduled report."
    )
    assert html_text.count(callout_text) == 1
    assert summary.index(callout_text) < summary.index(">Idle candidates</div>")
    assert "pending" not in html_text.casefold() and "updated email" not in html_text
    assert "Idle candidates: 0 (usage only)" in html_text
    reports = [json.loads(call.args[-1]["json"][0]) for call in upload.call_args_list]
    assert [r["costStatus"] for r in reports] == ["unavailable", "complete"]
    assert usage.call_args_list[0].kwargs["search_repositories"] is False


def test_cost_available_after_usage_scan_sends_single_full_report(monkeypatch):
    costs, _, send, _ = configure_multi_main(monkeypatch)
    costs.side_effect = [_throttled(), [], [], ]
    monitor.main()
    subjects = [call.args[1]["subject"] for call in send.call_args_list]
    assert len(subjects) == 2 and not any("unavailable" in s or "Updated" in s for s in subjects)


def test_usage_table_shows_cost_column_or_pending():
    item = {
        "subscription_id": SUB1, "resource_id": RESOURCE_ID, "resource_name": "store1",
        "resource_type": "Microsoft.Storage/storageAccounts", "status": "Complete", "signal": "Transactions",
        "metrics": {"Transactions": {
            "observed_sum": 5, "aggregation": "Total", "interval": "P1D", "covered_days": 30, "expected_days": 30,
            "last_nonzero_at": None,
        }},
        "evidence": "ok", "sources": sources(),
    }
    with_cost = render_usage_html([item], costs={RESOURCE_ID.casefold(): 42.5})
    assert "<th" in with_cost and "30d cost" in with_cost and "42.50" in with_cost
    pending = render_usage_html([item], cost_pending=True)
    assert "30d cost" in pending and ">HTTP 429<" in pending
    assert "Cost Management" not in pending  # explained once, in the summary callout
    assert "30d cost" not in render_usage_html([item])


def test_cost_rows_reports_throttling_as_cost_data_unavailable():
    client = Mock()
    client.request.side_effect = RuntimeError("ARM retry time budget exhausted: HTTP 429; required wait 1800.0s")
    with pytest.raises(monitor.CostDataUnavailable):
        monitor.cost_rows(client, SUB1, START, END, budget=300)
    assert client.request.call_args.kwargs["retry_budget"] == 300
    client.request.side_effect = RuntimeError("ARM request failed after 12 attempts: HTTP 503")
    with pytest.raises(RuntimeError) as error:
        monitor.cost_rows(client, SUB1, START, END)
    assert not isinstance(error.value, monitor.CostDataUnavailable)


def test_subscription_ids_link_to_the_azure_portal():
    url = f"https://portal.azure.com/#resource/subscriptions/{SUB1}/overview"
    text = monitor.render_html([], START, END, 100, SubscriptionConfig(SUB1, "First <sub>", "a@example.com"), usage=[])
    assert f'<a href="{url}" style="color:#ffffff;text-decoration:underline">{SUB1}</a>' in text
    assert "First &lt;sub&gt; (" in text
    issues = monitor.render_scan_issues_html([{
        "subscription_id": SUB2, "subscription_name": "Second", "status": "Skipped: no permission",
        "error": "HTTP 403", "action": "Grant Reader",
    }])
    assert f'href="https://portal.azure.com/#resource/subscriptions/{SUB2}/overview"' in issues
    assert "&lt;a href" not in issues


def test_resource_and_resource_group_names_link_to_the_azure_portal():
    resource_id = f"/subscriptions/{SUB1}/resourceGroups/rg-a/providers/Microsoft.EventHub/namespaces/ns1"
    finding = monitor.Finding(
        resource_id=resource_id, resource_group="rg-a", resource_type="Microsoft.EventHub/namespaces",
        resource_name="ns1", cost=250.0, currency="USD", classification="Idle candidate", evidence="zero",
        idle_likelihood="High",
    )
    zero = {"Transactions": {
        "observed_sum": 0, "aggregation": "Total", "interval": "P1D", "covered_days": 30, "expected_days": 30,
        "last_nonzero_at": None, "last_day_covered": True,
    }}
    usage = [{
        "subscription_id": SUB1, "resource_id": resource_id, "resource_name": "ns1",
        "resource_type": "Microsoft.EventHub/namespaces", "status": "Complete", "signal": "s",
        "metrics": zero, "required_metrics": ["Transactions"], "evidence": "e", "sources": sources(),
    }]
    text = monitor.render_html([finding], START, END, 100, SubscriptionConfig(SUB1, "First", "a@example.com"), usage=usage)
    resource_url = f'href="https://portal.azure.com/#resource{resource_id}"'
    group_url = f'href="https://portal.azure.com/#resource/subscriptions/{SUB1}/resourceGroups/rg-a"'
    assert f'Largest: <a {resource_url}' in text
    assert text.count(resource_url) >= 3
    assert f'<a {group_url} style="color:#0f6cbd;text-decoration:none"><strong>rg-a</strong></a>' in text
    assert text.count(group_url) >= 4
    assert monitor.rg_link("", "rg-a") == "rg-a"
    assert monitor.linked_name_list(["a", "b", "c"], limit=2) == "a, b and 1 more"


def test_resource_group_listing_reads_every_page():
    next_url = f"{monitor.ARM}/subscriptions/{SUB1}/resourcegroups?api-version=2021-04-01&$skiptoken=x"
    client = Mock()
    client.request.side_effect = [
        Mock(json=lambda: {"value": [{"name": "rg-a"}], "nextLink": next_url}),
        Mock(json=lambda: {"value": [{"name": "rg-empty"}]}),
    ]
    assert monitor.subscription_resource_groups(client, SUB1) == ["rg-a", "rg-empty"]
    client.request.side_effect = [Mock(json=lambda: {"value": [{"name": ""}]})]
    with pytest.raises(ValueError):
        monitor.subscription_resource_groups(client, SUB1)


def test_summary_shows_current_resource_group_counts_and_empty_groups():
    resource_id = f"/subscriptions/{SUB1}/resourceGroups/rg-a/providers/Microsoft.Storage/storageAccounts/s1"
    usage = [{
        "subscription_id": SUB1, "resource_id": resource_id, "resource_name": "s1",
        "resource_type": "Microsoft.Storage/storageAccounts", "status": "Unavailable", "signal": "s",
        "metrics": {}, "required_metrics": [], "evidence": "e", "sources": sources(),
    }]
    sub = SubscriptionConfig(SUB1, "First", "a@example.com")
    text = monitor.render_html([], START, END, 100, sub, usage=usage, resource_groups=["RG-A", "rg-empty", "rg-old"])
    assert ">3</div>" in text and ">Resource groups</div>" in text
    assert "Current: 0 active, 0 idle, 1 no usage evidence, 2 empty" in text
    assert "<strong>3 resource group(s) currently in this subscription</strong>" in text
    assert f'resourceGroups/rg-empty" style="color:#0f6cbd;text-decoration:none">rg-empty</a>' in text
    assert "All resource groups" not in text
    without_listing = monitor.render_html([], START, END, 100, sub, usage=usage)
    assert "Current: 0 active, 0 idle, 1 no usage evidence<" in without_listing


def test_report_json_includes_resource_group_count(monkeypatch):
    _, upload, _, _ = configure_multi_main(monkeypatch)
    monkeypatch.setattr(monitor, "subscription_resource_groups", Mock(return_value=["rg-a", "rg-b"]))
    monitor.main()
    report = json.loads(upload.call_args_list[0].args[-1]["json"][0])
    assert report["resourceGroupCount"] == 2
    assert [group["status"] for group in report["resourceGroups"]] == ["Empty", "Empty"]


def test_resource_group_listing_failure_does_not_block_report(monkeypatch, caplog):
    _, _, send, _ = configure_multi_main(monkeypatch)
    monkeypatch.setattr(monitor, "subscription_resource_groups", Mock(side_effect=requests.HTTPError("boom")))
    monitor.main()
    assert send.call_count == 2 and "Resource group listing failed" in caplog.text


def test_summary_lists_every_idle_candidate_and_needs_review_rows_link_resources_and_groups():
    def finding(index, classification):
        rid = f"/subscriptions/{SUB1}/resourceGroups/rg-{index}/providers/Microsoft.EventHub/namespaces/ns{index}"
        return monitor.Finding(
            resource_id=rid, resource_group=f"rg-{index}", resource_type="Microsoft.EventHub/namespaces",
            resource_name=f"ns{index}", cost=200.0 + index, currency="USD", classification=classification,
            evidence="e", idle_likelihood="High",
        )
    findings = [finding(i, "Idle candidate") for i in range(15)] + [finding(99, "Unknown")]
    text = monitor.render_html(findings, START, END, 100, SubscriptionConfig(SUB1, "First", "a@example.com"), usage=[])
    summary, appendix = text.split("Appendix: details")
    assert "Idle candidates by 30-day cost: 15" in summary
    assert all(f">ns{i}</a>" in summary for i in range(15))
    review = appendix[appendix.index("Needs review: 1"):]
    assert f'href="https://portal.azure.com/#resource{findings[-1].resource_id}"' in review
    assert f'href="https://portal.azure.com/#resource/subscriptions/{SUB1}/resourceGroups/rg-99"' in review


def test_idle_candidate_sections_warn_before_deletion():
    text = monitor.render_html([], START, END, 100, SubscriptionConfig(SUB1, "First", "a@example.com"), usage=[])
    summary, appendix = text.split("Appendix: details")
    reminder = "No usage in the last 30 days does not mean a resource is unneeded. It may back a preview feature"
    assert reminder in summary and reminder in appendix
    assert summary.index("Idle candidates by 30-day cost") < summary.index(reminder)
    pending = monitor.render_html(
        [], START, END, 100, SubscriptionConfig(SUB1, "First", "a@example.com"), usage=[], cost_pending="HTTP 429",
    )
    assert reminder in pending


def test_pending_cost_report_counts_and_lists_findings_with_http_429_costs(monkeypatch):
    costs, _, send, usage = configure_multi_main(monkeypatch)
    resource_id = f"/subscriptions/{SUB1}/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/idle1"
    usage.return_value = [{
        "subscription_id": SUB1, "resource_id": resource_id, "resource_name": "idle1",
        "resource_type": "Microsoft.Storage/storageAccounts", "status": "Complete", "signal": "Transactions",
        "metrics": {"Transactions": {
            "observed_sum": 0, "aggregation": "Total", "interval": "P1D", "covered_days": 30, "expected_days": 30,
            "last_nonzero_at": None, "last_day_covered": True,
        }},
        "required_metrics": ["Transactions"], "evidence": "zero", "sources": sources(),
    }, {
        "subscription_id": SUB1, "resource_id": RESOURCE_ID + "x", "resource_name": "nic1",
        "resource_type": "unsupported/type", "status": "Unavailable", "unavailable_reason": "not_tracked",
        "signal": "none", "metrics": {}, "required_metrics": [], "evidence": "none", "sources": sources(),
    }]
    # SUB1 throttled in phase 1 and on the retry after its scan; SUB2 fine.
    costs.side_effect = [_throttled(), [], _throttled()]
    enrich = Mock()
    monkeypatch.setattr(monitor, "enrich_activity_history", enrich)
    monitor.main()
    payload = send.call_args_list[0].args[1]
    assert payload["subject"].endswith(": 1 idle candidates, 1 need review (costs unavailable: HTTP 429)")
    html_text = payload["html"]
    assert ">1</div>" in html_text and ">Usage only</div>" in html_text
    assert "Costs unavailable (HTTP 429).</strong> Cost Management throttled this run" in html_text
    assert "<strong>1 idle candidate(s)</strong> and <strong>1 resource(s) needing review</strong>, based on usage only." in html_text
    assert "Idle candidates: 1 (usage only)" in html_text
    assert ">idle1</a>" in html_text and ">nic1</a>" in html_text
    assert html_text.count(">HTTP 429<") >= 4
    assert "USD 0.00" not in html_text
    assert enrich.call_count == 1  # only SUB2's full scan enriches history; the pending scan skips it


def test_pending_needs_review_table_is_capped_in_email():
    findings = [
        monitor.Finding(
            resource_id=f"/subscriptions/{SUB1}/resourceGroups/rg/providers/a/b/r{i}", resource_group="rg",
            resource_type="a/b", resource_name=f"r{i}", cost=0, currency="USD", classification="Unknown",
            evidence="e",
        )
        for i in range(5)
    ]
    text = monitor.render_html(
        findings, START, END, 100, SubscriptionConfig(SUB1, "First", "a@example.com"), usage=[],
        usage_max_rows=2, full_report_url="https://example.com/report.html", cost_pending="HTTP 429",
    )
    review = text[text.index("Needs review: 5"):]
    assert "Showing the first 2 of 5 resources" in review and ">r1</a>" in review and ">r2</a>" not in review


def test_cost_retry_after_scan_failing_for_any_reason_still_sends_report(monkeypatch, caplog):
    costs, _, send, _ = configure_multi_main(monkeypatch)
    timeout = RuntimeError("ARM retry time budget exhausted: ReadTimeout; required wait 303.3s")
    # SUB1 throttled up front; SUB2 fine; SUB1's retry after its scan times out.
    costs.side_effect = [_throttled(), [], timeout]
    monitor.main()
    subjects = [call.args[1]["subject"] for call in send.call_args_list]
    assert len(subjects) == 2
    assert SUB1 in subjects[0] and "costs unavailable: HTTP 429" in subjects[0]
    assert SUB2 in subjects[1] and "not scanned" not in subjects[1]
    assert "still unavailable after its scan" in caplog.text
