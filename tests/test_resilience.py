import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock

import pytest
import requests
from azure.core.exceptions import ResourceNotFoundError

import monitor
from config import SubscriptionConfig
from monitor import (
    DELIVERY_SENT, DELIVERY_UNCONFIRMED, COST_NOT_SUPPORTED, SUBSCRIPTION_UNAVAILABLE,
    DeliveryLedger, EmailNotSent, EmailUnconfirmed, send_report,
)


SUB1 = "c920e969-c175-44e3-a64b-d3009bafe279"
SUB2 = "f92fab0a-38b9-44ed-b800-2ed55fa1b9d9"
START = datetime(2026, 11, 1, tzinfo=timezone.utc)
END = START + timedelta(days=30)


def http_error(status: int, url: str, body: dict | None = None) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response.url = url
    response._content = json.dumps(body).encode() if body is not None else b""
    return requests.HTTPError(f"{status} Error", response=response)


class FakeLedger:
    """In-memory stand-in for the blob-backed ledger; shared across simulated ACA retries."""

    def __init__(self) -> None:
        self.states: dict[str, str] = {}
        self.enabled = True
        self.attempts = 0

    def state(self, key: str) -> str | None:
        return self.states.get(key)

    def mark(self, key: str, state: str, detail: str = "") -> None:
        self.states[key] = state

    def next_attempt(self) -> int:
        self.attempts += 1
        return self.attempts


def configure(monkeypatch, ledger: FakeLedger | None = None) -> tuple[Mock, Mock]:
    for name, value in {
        "STORAGE_ACCOUNT": "reportsaccount", "REPORT_CONTAINER": "reports",
        "LOGIC_APP_TRIGGER_URL": "https://example.com/trigger", "COST_THRESHOLD_USD": "100",
        "EMAIL_TO": "owner@example.com",
        "SCAN_CONFIG_JSON": json.dumps({
            "subscriptions": [{"id": SUB1, "name": "Dev"}, {"id": SUB2, "name": "Second"}],
            "repositories": [], "usage_enabled": False,
        }),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("SUBSCRIPTION_ID", raising=False)
    monkeypatch.setattr("monitor.DefaultAzureCredential", Mock())
    monkeypatch.setattr("monitor.ArmClient", Mock())
    monkeypatch.setattr("monitor.enrich_activity_history", Mock())
    upload = Mock(return_value={"html": "https://reportsaccount.blob.core.windows.net/reports/x/report.html"})
    send = Mock()
    monkeypatch.setattr("monitor.upload_reports", upload)
    monkeypatch.setattr("monitor.send_report", send)
    if ledger is not None:
        monkeypatch.setattr("monitor.DeliveryLedger", Mock(return_value=ledger))
    return upload, send


def emailed(send: Mock) -> list[str]:
    """Subscription per email: '<id>' for a report, '<id>:not-scanned' for a not-scanned notice."""
    names = []
    for call in send.call_args_list:
        parts = call.args[1]["runId"].split("/")
        names.append(f"{parts[-2]}:not-scanned" if parts[-1] == "not-scanned" else parts[-1])
    return names


def html_for(send: Mock, name: str) -> str:
    return next(call.args[1]["html"] for call, sent in zip(send.call_args_list, emailed(send)) if sent == name)


# Item 3: unexpected exception types are contained.

def test_unexpected_error_in_one_subscription_still_reports_the_others(monkeypatch, caplog) -> None:
    _, send = configure(monkeypatch)
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[TypeError("can only join an iterable"), []]))
    with pytest.raises(RuntimeError, match=f"Failed subscriptions: {SUB1}"):
        monitor.main()
    assert emailed(send) == [SUB2, f"{SUB1}:not-scanned"]
    notice = html_for(send, f"{SUB1}:not-scanned")
    assert "TypeError: can only join an iterable" in notice and "likely a monitor bug" in notice
    assert "TypeError" not in html_for(send, SUB2) and "not scanned" not in html_for(send, SUB2)
    assert "Traceback" in caplog.text


def test_unexpected_error_while_delivering_one_subscription_still_delivers_the_others(monkeypatch) -> None:
    _, send = configure(monkeypatch)
    monkeypatch.setattr("monitor.cost_rows", Mock(return_value=[]))
    send.side_effect = [KeyError("runId"), None]
    with pytest.raises(RuntimeError, match=f"Failed subscriptions: {SUB1}"):
        monitor.main()
    assert send.call_count == 2


@pytest.mark.parametrize("function,args", [
    ("assess", ("/r", "Microsoft.EventHub/namespaces", START, END)),
    ("observe_activity_history", ("/r", "Microsoft.EventHub/namespaces", None, END)),
])
def test_per_resource_metric_bugs_become_unknown_not_crashes(function, args) -> None:
    client = Mock()
    client.request.side_effect = AttributeError("'NoneType' object has no attribute 'get'")
    result = getattr(monitor, function)(client, *args)
    observation = result.activity if function == "assess" else result
    assert observation.last_observed_at == monitor.ACTIVITY_QUERY_FAILED


def test_usage_listing_contains_metric_and_repository_search_bugs(monkeypatch) -> None:
    resource = f"/subscriptions/{SUB1}/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/s1"
    monkeypatch.setattr(monitor, "subscription_resources", Mock(return_value=[
        {"id": resource, "type": "Microsoft.Storage/storageAccounts", "name": "s1"},
    ]))
    monkeypatch.setattr(monitor, "metric_definitions", Mock(side_effect=TypeError("bad metric payload")))
    searcher = Mock()
    searcher.references.side_effect = KeyError("value")
    [item] = monitor.list_usage(Mock(), SUB1, START, END, searcher)
    assert item["status"] == "Unavailable" and "TypeError" in item["evidence"]
    assert item["sources"]["status"] == "Unavailable"
    assert item["sources"]["errors"] == [{"repository": "*", "error": "KeyError"}]


# Item 4: unavailable subscriptions are configuration gaps, not failures.

@pytest.mark.parametrize("status,url,body,expected", [
    (404, f"https://management.azure.com/subscriptions/{SUB2}/resources",
     {"error": {"code": "SubscriptionNotFound", "message": f"The subscription '{SUB2}' could not be found."}},
     SUBSCRIPTION_UNAVAILABLE),
    (409, f"https://management.azure.com/subscriptions/{SUB2}/providers/Microsoft.CostManagement/query",
     {"error": {"code": "ReadOnlyDisabledSubscription", "message": "The subscription is disabled."}},
     SUBSCRIPTION_UNAVAILABLE),
    (422, f"https://management.azure.com/subscriptions/{SUB2}/providers/Microsoft.CostManagement/query",
     {"error": {"code": "422", "message": "Cost Management supports only Enterprise Agreement, Web direct and "
                "Microsoft Customer Agreement offer types."}},
     COST_NOT_SUPPORTED),
])
def test_unavailable_subscription_is_skipped_without_failing(monkeypatch, status, url, body, expected) -> None:
    _, send = configure(monkeypatch)
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[[], http_error(status, url, body)]))
    monitor.main()
    assert emailed(send) == [SUB1, f"{SUB2}:not-scanned"]
    notice = html_for(send, f"{SUB2}:not-scanned")
    assert expected in notice and "monitor-config.json" in notice
    assert expected not in html_for(send, SUB1)


def test_resource_level_404_without_subscription_code_still_fails() -> None:
    issue = monitor.scan_issue(
        SubscriptionConfig(SUB2, "Second", "x@example.com"),
        http_error(404, f"https://management.azure.com/subscriptions/{SUB2}/x", {"error": {"code": "NotFound"}}),
    )
    assert issue["status"] == "Failed"


# Item 5: email delivery is idempotent across ACA retries and large emails are trimmed.

@pytest.mark.parametrize("side_effect,expected", [
    (requests.ConnectTimeout("no route"), EmailNotSent),
    (requests.ReadTimeout("slow"), EmailUnconfirmed),
    (requests.ConnectionError("reset"), EmailUnconfirmed),
])
def test_send_report_classifies_transport_errors(monkeypatch, side_effect, expected) -> None:
    monkeypatch.setattr("monitor.requests.post", Mock(side_effect=side_effect))
    with pytest.raises(expected):
        send_report("https://example.com/trigger?sig=secret", {"runId": "run1"})


@pytest.mark.parametrize("status,body,expected", [
    (502, {"status": "Failed", "runId": "run1"}, EmailNotSent),
    (401, None, EmailNotSent),
    (429, None, EmailNotSent),
    (504, None, EmailUnconfirmed),
    (502, None, EmailUnconfirmed),
    (202, {}, EmailUnconfirmed),
    (200, {"status": "Sent", "runId": "other"}, EmailUnconfirmed),
])
def test_send_report_classifies_responses(monkeypatch, status, body, expected) -> None:
    response = Mock(status_code=status)
    if body is None:
        response.json.side_effect = ValueError("not JSON")
    else:
        response.json.return_value = body
    monkeypatch.setattr("monitor.requests.post", Mock(return_value=response))
    with pytest.raises(expected):
        send_report("https://example.com/trigger", {"runId": "run1"})


def test_retry_after_definite_send_failure_only_resends_the_failed_subscription(monkeypatch) -> None:
    ledger = FakeLedger()
    _, send = configure(monkeypatch, ledger)
    costs = Mock(return_value=[])
    monkeypatch.setattr("monitor.cost_rows", costs)
    send.side_effect = [None, EmailNotSent("HTTP 502")]
    with pytest.raises(RuntimeError, match=f"Failed subscriptions: {SUB2}"):
        monitor.main()
    assert ledger.states == {SUB1: DELIVERY_SENT}

    send.reset_mock(side_effect=True)
    costs.reset_mock()
    monitor.main()
    assert emailed(send) == [SUB2]
    assert costs.call_count == 1
    assert ledger.states == {SUB1: DELIVERY_SENT, SUB2: DELIVERY_SENT}


def test_retry_after_unconfirmed_send_does_not_resend_and_still_fails(monkeypatch, caplog) -> None:
    ledger = FakeLedger()
    _, send = configure(monkeypatch, ledger)
    monkeypatch.setattr("monitor.cost_rows", Mock(return_value=[]))
    send.side_effect = [None, EmailUnconfirmed("HTTP 504")]
    with pytest.raises(RuntimeError, match=f"Failed subscriptions: {SUB2}"):
        monitor.main()
    assert ledger.states == {SUB1: DELIVERY_SENT, SUB2: DELIVERY_UNCONFIRMED}

    send.reset_mock(side_effect=True)
    with pytest.raises(RuntimeError, match=f"Failed subscriptions: {SUB2}"):
        monitor.main()
    send.assert_not_called()
    assert "could not confirm its email; not resending" in caplog.text


def test_scan_issue_email_is_not_resent_on_retry(monkeypatch) -> None:
    ledger = FakeLedger()
    _, send = configure(monkeypatch, ledger)
    denied = http_error(403, f"https://management.azure.com/subscriptions/{SUB1}/resources")
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[denied, denied, denied, denied]))
    monitor.main()
    assert emailed(send) == [f"{SUB1}:not-scanned", f"{SUB2}:not-scanned"]
    monitor.main()
    assert send.call_count == 2


def test_delivery_ledger_round_trip_and_failure_tolerance(monkeypatch) -> None:
    blobs: dict[str, bytes] = {}

    def blob_client(container, name):
        blob = Mock()
        blob.upload_blob.side_effect = lambda data, **_: blobs.__setitem__(name, data)

        def download():
            if name not in blobs:
                raise ResourceNotFoundError("missing")
            return Mock(readall=Mock(return_value=blobs[name]))

        blob.download_blob.side_effect = download
        return blob

    service = MagicMock()
    service.__enter__.return_value.get_blob_client.side_effect = blob_client
    monkeypatch.setattr("monitor.BlobServiceClient", Mock(return_value=service))
    ledger = DeliveryLedger(Mock(), "account", "reports", "rai-devsub-monitor-job-abc123")
    assert ledger.state(SUB1) is None
    ledger.mark(SUB1, DELIVERY_SENT, "run1")
    assert ledger.state(SUB1) == DELIVERY_SENT
    assert list(blobs) == [f"deliveries/rai-devsub-monitor-job-abc123/{SUB1}.json"]

    service.__enter__.return_value.get_blob_client.side_effect = RuntimeError("storage down")
    assert ledger.state(SUB1) is None
    ledger.mark(SUB1, DELIVERY_SENT)
    assert not DeliveryLedger(Mock(), "account", "reports", None).enabled

    service.__enter__.return_value.get_blob_client.side_effect = blob_client
    assert [ledger.next_attempt() for _ in range(3)] == [1, 2, 3]
    assert "deliveries/rai-devsub-monitor-job-abc123/attempts.json" in blobs
    service.__enter__.return_value.get_blob_client.side_effect = RuntimeError("storage down")
    assert ledger.next_attempt() == 0
    assert DeliveryLedger(Mock(), "account", "reports", None).next_attempt() == 0


# Retries: cost follow-ups survive a retry, and "Failed" notices wait for the last attempt.

THROTTLED = monitor.CostDataUnavailable("Cost Management throttled (HTTP 429): required wait 1800s")


def test_failed_notice_waits_for_the_last_attempt(monkeypatch) -> None:
    ledger = FakeLedger()
    _, send = configure(monkeypatch, ledger)
    monkeypatch.setenv("JOB_RETRY_LIMIT", "2")
    boom = RuntimeError("ARM request failed after 12 attempts: HTTP 503")
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[boom, [], boom, boom]))
    for _ in range(2):
        with pytest.raises(RuntimeError, match=f"Failed subscriptions: {SUB1}"):
            monitor.main()
    assert emailed(send) == [SUB2]  # attempts 1-2: SUB2 reported once, SUB1's notice deferred
    with pytest.raises(RuntimeError, match=f"Failed subscriptions: {SUB1}"):
        monitor.main()
    assert emailed(send) == [SUB2, f"{SUB1}:not-scanned"]  # attempt 3 of 3: the notice is sent


def test_failed_subscription_that_recovers_on_retry_gets_no_notice(monkeypatch) -> None:
    ledger = FakeLedger()
    _, send = configure(monkeypatch, ledger)
    monkeypatch.setenv("JOB_RETRY_LIMIT", "2")
    boom = RuntimeError("ARM request failed after 12 attempts: HTTP 503")
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[boom, [], []]))
    with pytest.raises(RuntimeError):
        monitor.main()
    monitor.main()
    assert emailed(send) == [SUB2, SUB1]


def test_configuration_gap_notice_is_sent_immediately_even_with_retries_left(monkeypatch) -> None:
    ledger = FakeLedger()
    _, send = configure(monkeypatch, ledger)
    monkeypatch.setenv("JOB_RETRY_LIMIT", "2")
    denied = http_error(403, f"https://management.azure.com/subscriptions/{SUB1}/resources")
    monkeypatch.setattr("monitor.cost_rows", Mock(side_effect=[denied, []]))
    monitor.main()
    assert emailed(send) == [SUB2, f"{SUB1}:not-scanned"]


def test_retry_sends_nothing_more_for_a_subscription_reported_with_http_429_costs(monkeypatch) -> None:
    ledger = FakeLedger()
    _, send = configure(monkeypatch, ledger)
    monkeypatch.setenv("JOB_RETRY_LIMIT", "2")
    boom = RuntimeError("ARM request failed after 12 attempts: HTTP 503")
    # Attempt 1: SUB1 throttled (up front and after its scan); SUB2 fails, so ACA retries. Attempt 2: SUB2 succeeds.
    cost = Mock(side_effect=[THROTTLED, boom, THROTTLED, []])
    monkeypatch.setattr("monitor.cost_rows", cost)
    with pytest.raises(RuntimeError, match=f"Failed subscriptions: {SUB2}"):
        monitor.main()
    assert emailed(send) == [SUB1]
    assert send.call_args.args[1]["subject"].endswith("(costs unavailable: HTTP 429)")
    monitor.main()
    assert emailed(send) == [SUB1, SUB2]
    assert cost.call_count == 4  # the retry queried SUB2 only; SUB1 is not revisited


@pytest.mark.parametrize("value", ["-1", "two", "1.5"])
def test_invalid_job_retry_limit_fails_before_network(monkeypatch, value) -> None:
    configure(monkeypatch)
    monkeypatch.setenv("JOB_RETRY_LIMIT", value)
    cost = Mock()
    monkeypatch.setattr("monitor.cost_rows", cost)
    with pytest.raises(ValueError, match="JOB_RETRY_LIMIT"):
        monitor.main()
    cost.assert_not_called()


def usage_item(index: int) -> dict:
    return {
        "subscription_id": SUB1,
        "resource_id": f"/subscriptions/{SUB1}/resourceGroups/rg/providers/Microsoft.Test/items/res-{index}",
        "resource_name": f"res-{index}", "resource_type": "Microsoft.Test/items",
        "status": "Unavailable", "signal": "None", "metrics": {}, "required_metrics": [], "evidence": "e",
        "sources": {"status": "Not searched", "matches": [], "errors": [], "truncated": False, "evidence": ""},
    }


def test_large_usage_table_is_kept_in_blob_but_omitted_from_email(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_ACCOUNT", "reportsaccount")
    monkeypatch.setenv("LOGIC_APP_TRIGGER_URL", "https://example.com/trigger")
    monkeypatch.setattr(monitor, "EMAIL_USAGE_MAX_ROWS", 2)
    report_url = "https://reportsaccount.blob.core.windows.net/reports/run/report.html"
    upload = Mock(return_value={"html": report_url})
    send = Mock()
    monkeypatch.setattr(monitor, "upload_reports", upload)
    monkeypatch.setattr(monitor, "send_report", send)
    subscription = SubscriptionConfig(SUB1, "Dev", "x@example.com")
    usage = [usage_item(index) for index in range(3)]
    monitor.deliver_subscription_report(Mock(), subscription, [], usage, START, END, 100, "run")
    blob_html = upload.call_args.args[-1]["html"][0]
    email_html = send.call_args.args[1]["html"]
    assert all(f"res-{index}" in blob_html for index in range(3))
    assert "res-0" not in email_html and "omitted from this email" in email_html and report_url in email_html

    send.reset_mock()
    monitor.deliver_subscription_report(Mock(), subscription, [], usage[:2], START, END, 100, "run")
    assert "res-1" in send.call_args.args[1]["html"]
