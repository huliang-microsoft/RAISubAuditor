import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
import requests

import monitor
from test_usage import configure_multi_main


SUB = "c920e969-c175-44e3-a64b-d3009bafe279"
START = datetime(2026, 11, 3, tzinfo=timezone.utc)
END = START + timedelta(days=30)
DAYS = [(START + timedelta(days=offset)).date().isoformat() for offset in range(30)]


def rid(name, kind="Microsoft.Storage/storageAccounts", group="rg-a"):
    return f"/subscriptions/{SUB}/resourceGroups/{group}/providers/{kind}/{name}"


def at(day, hour=12):
    return START + timedelta(days=day, hours=hour)


@pytest.mark.parametrize("resource_id,expected", [
    (rid("s1"), "Microsoft.Storage/storageAccounts"),
    (rid("vm1/extensions/ext", "Microsoft.Compute/virtualMachines"), "Microsoft.Compute/virtualMachines/extensions"),
    (f"/subscriptions/{SUB}/resourceGroups/rg-a", ""),
    (rid("s1") + "/providers/Microsoft.Insights/diagnosticSettings/d1", "Microsoft.Insights/diagnosticSettings"),
    (f"/subscriptions/{SUB}/providers/Microsoft.Authorization/roleAssignments/abc", "Microsoft.Authorization/roleAssignments"),
])
def test_resource_type_of(resource_id, expected):
    assert monitor.resource_type_of(resource_id) == expected


def test_daily_cost_series_fills_missing_days_and_sums_rows():
    rows = [
        {"UsageDate": 20261103, "Cost": 1.5, "Currency": "USD"},
        {"UsageDate": 20261103, "Cost": 2.0, "Currency": "USD"},
        {"UsageDate": "2026-12-02T00:00:00", "Cost": 4, "Currency": "USD"},
        {"UsageDate": 20261202.0, "Cost": 1, "Currency": "USD"},
    ]
    series, currency = monitor.daily_cost_series(rows, START, END)
    assert len(series) == 30 and currency == "USD"
    assert series[0] == 3.5 and series[-1] == 5 and sum(series) == 8.5


def test_inventory_trends_add_back_deleted_items_and_date_new_ones():
    resources = [
        {"id": rid("old"), "type": "Microsoft.Storage/storageAccounts", "createdTime": "2024-01-01T00:00:00Z"},
        {"id": rid("new"), "type": "Microsoft.Storage/storageAccounts", "createdTime": at(10).isoformat()},
        {"id": rid("unknown"), "type": "Microsoft.Storage/storageAccounts", "createdTime": None},
        {"id": rid("recreated"), "type": "Microsoft.Storage/storageAccounts", "createdTime": at(20).isoformat()},
    ]
    groups = [
        {"name": "rg-a", "createdTime": "2023-01-01T00:00:00.1234567Z"},
        {"name": "rg-new", "createdTime": at(5).isoformat()},
    ]
    deleted_group = f"/subscriptions/{SUB}/resourcegroups/rg-gone"
    deleted = {
        rid("gone").casefold(): (rid("gone"), at(15)),
        rid("short").casefold(): (rid("short"), at(8)),
        rid("recreated").casefold(): (rid("recreated"), at(19)),
        f"/subscriptions/{SUB}/providers/microsoft.authorization/roleassignments/x": (
            f"/subscriptions/{SUB}/providers/Microsoft.Authorization/roleAssignments/x", at(3),
        ),
        deleted_group: (deleted_group, at(25)),
    }
    created = {rid("short").casefold(): at(4)}
    known = {"microsoft.storage/storageaccounts"}
    trends = monitor.inventory_trends(SUB, resources, groups, created, deleted, known, START, END)
    resources_by_day = trends["resources"]
    # Day 0: old, unknown, gone and the earlier copy of recreated (deleted on day 19, recreated on day 20).
    assert resources_by_day[0] == 4
    assert resources_by_day[4] == 5  # short created on day 4
    assert resources_by_day[8] == 4  # short deleted on day 8
    assert resources_by_day[10] == 5  # new created on day 10
    assert resources_by_day[15] == 4  # gone deleted on day 15
    assert resources_by_day[19] == 3  # recreated's earlier copy deleted on day 19
    assert resources_by_day[20] == 4  # recreated again on day 20
    assert trends["deletedResources"] == 3 and trends["createdResources"] == 3
    assert trends["resourceGroups"][0] == 2 and trends["resourceGroups"][5] == 3 and trends["resourceGroups"][25] == 2
    assert trends["deletedResourceGroups"] == 1 and trends["createdResourceGroups"] == 1


def test_recreated_resource_group_keeps_its_earlier_lifetime():
    key = f"/subscriptions/{SUB}/resourcegroups/rg1"
    groups = [{"name": "RG1", "createdTime": at(20).isoformat()}]
    trends = monitor.inventory_trends(SUB, [], groups, {}, {key: (key, at(10))}, set(), START, END)
    assert trends["resourceGroups"] == [1] * 10 + [0] * 10 + [1] * 10
    assert trends["deletedResourceGroups"] == 1
    unknown_recreation = [{"name": "rg1", "createdTime": None}]
    trends = monitor.inventory_trends(SUB, [], unknown_recreation, {}, {key: (key, at(10))}, set(), START, END)
    assert trends["resourceGroups"] == [1] * 30 and trends["deletedResourceGroups"] == 0


def test_deletions_after_the_window_count_as_existing_but_not_as_deleted_in_it():
    known = {"microsoft.storage/storageaccounts"}
    deleted = {
        rid("late").casefold(): (rid("late"), END + timedelta(hours=3)),
        rid("brief").casefold(): (rid("brief"), END + timedelta(hours=3)),
    }
    created = {rid("brief").casefold(): END + timedelta(hours=1)}
    trends = monitor.inventory_trends(SUB, [], [], created, deleted, known, START, END)
    assert trends["resources"] == [1] * 30  # late existed throughout; brief only existed after the window
    assert trends["deletedResources"] == 0 and trends["createdResources"] == 0


def test_activity_log_events_reads_every_page_and_rejects_foreign_links():
    path = f"{monitor.ARM}/subscriptions/{SUB}/providers/Microsoft.Insights/eventtypes/management/values"
    client = Mock()
    client.request.side_effect = [
        Mock(json=lambda: {"value": [{"a": 1}], "nextLink": f"{path}?api-version=2015-04-01&$skipToken=x"}),
        Mock(json=lambda: {"value": [{"b": 2}, "junk"]}),
    ]
    assert monitor.activity_log_events(client, SUB, START, START + timedelta(days=1)) == [{"a": 1}, {"b": 2}]
    first, second = client.request.call_args_list
    assert "eventTimestamp ge '2026-11-03T00:00:00Z'" in first.kwargs["params"]["$filter"]
    assert "status eq 'Succeeded'" in first.kwargs["params"]["$filter"]
    assert second.kwargs["params"] is None
    client.request.side_effect = [Mock(json=lambda: {"value": [], "nextLink": "https://example.com/next"})]
    with pytest.raises(RuntimeError, match="unexpected pagination"):
        monitor.activity_log_events(client, SUB, START, START + timedelta(days=1))


def test_resource_lifecycle_keeps_first_create_last_delete_and_reports_failed_days(monkeypatch):
    def events(client, subscription_id, day_start, day_end):
        if day_start == START + timedelta(days=2):
            raise requests.HTTPError("throttled")
        stamp = (day_start + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        return [
            {"operationName": {"value": "Microsoft.Storage/storageAccounts/write"}, "resourceId": rid("s1"),
             "eventTimestamp": stamp, "properties": {"statusCode": "Created"}},
            {"operationName": {"value": "Microsoft.Storage/storageAccounts/write"}, "resourceId": rid("s2"),
             "eventTimestamp": stamp, "properties": {"statusCode": "OK"}},
            {"operationName": {"value": "Microsoft.Storage/storageAccounts/delete"}, "resourceId": rid("s1") + "/",
             "eventTimestamp": stamp},
            {"operationName": "bad", "resourceId": None, "eventTimestamp": stamp},
        ]

    monkeypatch.setattr(monitor, "activity_log_events", events)
    created, deleted, reason = monitor.resource_lifecycle(Mock(), SUB, START, START + timedelta(days=4))
    key = rid("s1").casefold()
    assert created == {key: START + timedelta(hours=1)}
    assert deleted[key] == (rid("s1"), START + timedelta(days=3, hours=1))
    assert reason == "Activity Log unreadable for 1 day(s): 2026-11-05"


def test_resource_lifecycle_reads_a_partial_final_day(monkeypatch):
    windows = []
    monkeypatch.setattr(monitor, "activity_log_events", lambda client, sub, a, b: windows.append((a, b)) or [])
    monitor.resource_lifecycle(Mock(), SUB, START, START + timedelta(days=1, hours=6))
    assert sorted(windows) == [
        (START, START + timedelta(days=1)), (START + timedelta(days=1), START + timedelta(days=1, hours=6)),
    ]


def chart_trends():
    return {
        "days": DAYS,
        "cost": {"daily": [float(day) for day in range(30)], "currency": "USD", "total": 435.0},
        "inventory": {
            "resources": [100 + day for day in range(30)], "resourceGroups": [10] * 30,
            "createdResources": 29, "createdResourceGroups": 0, "deletedResources": 0, "deletedResourceGroups": 0,
            "incompleteReason": "",
        },
    }


def test_trend_charts_render_three_outlook_safe_bar_charts_and_cost_tile():
    page = monitor.render_html([], START, END, 100, trends=chart_trends())
    assert "30-day trends (2026-11-03 to 2026-12-02 UTC)" in page
    for title in ("Daily cost (whole subscription)", "Resource groups", "Resources"):
        assert f">{title}</div>" in page
    assert ">USD 435</div>" in page and ">Subscription cost</div>" in page
    assert 'title="2026-12-02: USD 29.00"' in page and 'title="2026-11-03: 100"' in page
    assert "<svg" not in page and "<img" not in page and "<script" not in page
    assert "axis 100 to 129" in page and "0 to USD 29.00" in page
    assert "+" in monitor.percent_change(chart_trends()["cost"]["daily"])
    summary = page[page.index(">Summary<"):]
    assert summary.index(">Subscription cost<") < summary.index("30-day trends") < summary.index("<ul")


def test_trend_charts_show_reasons_when_data_is_unavailable():
    trends = {"days": DAYS, "cost": {"error": "HTTP 429 (Cost Management throttled)"},
              "inventory": {"error": "HTTP 403 AuthorizationFailed: <denied>"}}
    page = monitor.render_html([], START, END, 100, trends=trends)
    assert "Cost trend unavailable: HTTP 429 (Cost Management throttled)." in page
    assert page.count("Count trend unavailable: HTTP 403 AuthorizationFailed: &lt;denied&gt;.") == 2
    assert ">Subscription cost</div>" not in page
    assert monitor.render_trends_html(None) == ""


def test_flat_and_zero_series_render_without_division_errors():
    flat = monitor.bar_chart(DAYS, [5.0] * 30, "green", str, zero_baseline=False)
    zero = monitor.bar_chart(DAYS, [0.0] * 30, "blue", str, zero_baseline=True)
    assert f'height="{monitor.TREND_CHART_HEIGHT // 2}"' in flat
    assert 'bgcolor' not in zero


def test_daily_cost_uses_its_own_query_and_cache_entry(monkeypatch):
    store = {}

    class Blob:
        def __init__(self, name):
            self.name = name

        def get_blob_properties(self):
            from azure.core.exceptions import ResourceNotFoundError
            raise ResourceNotFoundError("missing")

        def upload_blob(self, data, **kwargs):
            store[self.name] = data

    from unittest.mock import MagicMock
    factory = MagicMock()
    factory.return_value.__enter__.return_value.get_blob_client.side_effect = lambda container, name: Blob(name)
    monkeypatch.setattr(monitor, "BlobServiceClient", factory)
    monkeypatch.setenv("COST_CACHE_HOURS", "4")
    monkeypatch.setenv("STORAGE_ACCOUNT", "reports")
    daily = Mock(return_value=[{"UsageDate": 20261103, "Cost": 1}])
    monkeypatch.setattr(monitor, "daily_cost_rows", daily)
    monkeypatch.setattr(monitor, "cost_rows", Mock(side_effect=AssertionError("per-resource query not expected")))
    assert monitor.cached_cost_rows(Mock(), SUB, START, END, daily=True) == [{"UsageDate": 20261103, "Cost": 1}]
    assert list(store) == [f"cost-cache/{SUB}/{START:%Y%m%d}-{END:%Y%m%d}-daily.json"]


def test_daily_cost_query_has_daily_granularity_and_no_grouping():
    client = Mock()
    client.request.return_value.json.return_value = {"properties": {
        "columns": [{"name": "Cost"}, {"name": "UsageDate"}, {"name": "Currency"}],
        "rows": [[1.25, 20261103, "USD"]],
    }}
    assert monitor.daily_cost_rows(client, SUB, START, END) == [{"Cost": 1.25, "UsageDate": 20261103, "Currency": "USD"}]
    dataset = client.request.call_args.kwargs["json"]["dataset"]
    assert dataset["granularity"] == "Daily" and "grouping" not in dataset


def test_collect_trends_is_best_effort_and_uses_usage_creation_times(monkeypatch):
    monkeypatch.setattr(monitor, "cached_cost_rows", Mock(side_effect=monitor.CostDataUnavailable("429")))
    monkeypatch.setattr(monitor, "resource_group_inventory", Mock(return_value=[{"name": "rg-a", "createdTime": None}]))
    monkeypatch.setattr(monitor, "resource_lifecycle", Mock(return_value=({}, {}, "")))
    inventory = Mock(side_effect=AssertionError("inventory comes from usage"))
    monkeypatch.setattr(monitor, "subscription_resources", inventory)
    usage = [{"resource_id": rid("s1"), "resource_type": "Microsoft.Storage/storageAccounts",
              "created_time": at(10).isoformat()}]
    trends = monitor.collect_trends(Mock(), SUB, START, END, usage, [])
    assert trends["cost"] == {"error": "HTTP 429 (Cost Management throttled)"}
    assert trends["inventory"]["resources"][9] == 0 and trends["inventory"]["resources"][10] == 1
    assert monitor.resource_lifecycle.call_args.args[3] >= END  # deletions since midnight still count
    monkeypatch.setattr(monitor, "resource_group_inventory", Mock(side_effect=TypeError("bug")))
    assert monitor.collect_trends(Mock(), SUB, START, END, usage, [])["inventory"] == {
        "error": "could not be retrieved; see the job logs",
    }


def test_inventory_listings_request_creation_times():
    client = Mock()
    client.request.return_value.json.return_value = {"value": []}
    monitor.subscription_resources(client, SUB)
    assert "$expand=createdTime" in client.request.call_args.args[1]
    client.request.return_value.json.return_value = {"value": [{"name": "rg-a", "createdTime": "2024-01-01T00:00:00Z"}]}
    assert monitor.resource_group_inventory(client, SUB) == [{"name": "rg-a", "createdTime": "2024-01-01T00:00:00Z"}]
    assert "$expand=createdTime" in client.request.call_args.args[1]


def test_main_adds_trends_to_each_subscription_report(monkeypatch):
    _, upload, send, _ = configure_multi_main(monkeypatch)
    collect = Mock(return_value=chart_trends())
    monkeypatch.setattr(monitor, "collect_trends", collect)
    monitor.main()
    assert [call.args[1] for call in collect.call_args_list] == [
        "c920e969-c175-44e3-a64b-d3009bafe279", "f92fab0a-38b9-44ed-b800-2ed55fa1b9d9",
    ]
    report = json.loads(upload.call_args_list[0].args[-1]["json"][0])
    assert report["trends"]["cost"]["total"] == 435.0
    assert "30-day trends" in send.call_args_list[0].args[1]["html"]
