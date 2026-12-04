import json
from dataclasses import FrozenInstanceError

import pytest

from config import MonitorConfig, SubscriptionConfig, load_config, repository_parts


SUB1 = "c920e969-c175-44e3-a64b-d3009bafe279"
SUB2 = "f92fab0a-38b9-44ed-b800-2ed55fa1b9d9"
SUB3 = "c830bb7a-83f5-45e3-81fc-3c2053e7d16f"
SUB4 = "c09db252-0fb9-4669-bada-906e110ddd9b"
REPO = "https://dev.azure.com/msazure/Cognitive%20Services/_git/Service-RAI-ContentFiltering"


@pytest.fixture(autouse=True)
def clear_config_environment(monkeypatch):
    for name in ("SCAN_CONFIG_JSON", "MONITOR_CONFIG_PATH", "SUBSCRIPTION_ID", "EMAIL_TO"):
        monkeypatch.delenv(name, raising=False)


def inline(monkeypatch, **changes):
    document = {"subscriptions": [{"id": SUB1, "email_to": "owner@example.com"}], "repositories": [REPO]}
    document.update(changes)
    monkeypatch.setenv("SCAN_CONFIG_JSON", json.dumps(document))
    return document


def test_bundled_defaults_use_exact_subscriptions_repositories_and_recipients(monkeypatch):
    monkeypatch.setenv("EMAIL_TO", "owner@example.com")
    config = load_config()
    assert [sub.id for sub in config.subscriptions] == [SUB2, SUB3, SUB4, SUB1]
    assert [sub.name for sub in config.subscriptions] == [
        "Kensho", "Cognitive Services Anomaly Finder API", "RAI AI Integrity Dev", "OpenAI RAI Dev",
    ]
    assert all(
        sub.email_to == "coreairaifte@microsoft.com;suxi@microsoft.com;rai-team@service.microsoft.com"
        for sub in config.subscriptions
    )
    assert config.repositories == (
        "https://dev.azure.com/msazure/Cognitive%20Services/_git/Service-ContentModerator-vnext",
        REPO,
        "https://dev.azure.com/msazure/Cognitive%20Services/_git/RAI-Service-Ops-Platform",
        "https://dev.azure.com/msazure/Cognitive%20Services/_git/Service-MetricsAdvisor-Common",
        "https://dev.azure.com/msazure/Cognitive%20Services/_git/RAI-AbuseEngine",
    )
    assert config.usage_enabled is True
    assert [sub.cost_threshold_usd for sub in config.subscriptions] == [0, 0, 0, 0]


@pytest.mark.parametrize("threshold", [0, 25, 99.5])
def test_per_subscription_cost_threshold(monkeypatch, threshold):
    inline(monkeypatch, subscriptions=[
        {"id": SUB1, "email_to": "owner@example.com", "cost_threshold_usd": threshold},
    ])
    assert load_config().subscriptions[0].cost_threshold_usd == threshold


@pytest.mark.parametrize("threshold", [-1, True, False, None, "0", [], float("nan"), float("inf")])
def test_invalid_subscription_cost_threshold(monkeypatch, threshold):
    inline(monkeypatch, subscriptions=[
        {"id": SUB1, "email_to": "owner@example.com", "cost_threshold_usd": threshold},
    ])
    with pytest.raises(ValueError, match="cost_threshold_usd"):
        load_config()


def test_multiple_recipients_with_global_default_and_overrides(monkeypatch):
    inline(monkeypatch, email_to=["a@example.com", " b@example.com ", "A@example.com"], subscriptions=[
        {"id": SUB1},
        {"id": SUB2, "email_to": "c@example.com; d@example.com"},
        {"id": SUB3, "email_to": ["e@example.com"]},
    ])
    monkeypatch.setenv("EMAIL_TO", "fallback@example.com")
    assert [sub.email_to for sub in load_config().subscriptions] == [
        "a@example.com;b@example.com", "c@example.com;d@example.com", "e@example.com",
    ]


def test_email_to_environment_accepts_lists(monkeypatch):
    inline(monkeypatch, subscriptions=[{"id": SUB1}])
    monkeypatch.setenv("EMAIL_TO", "x@example.com, y@example.com")
    assert load_config().subscriptions[0].email_to == "x@example.com;y@example.com"


@pytest.mark.parametrize("value", [
    [], "", " ; ", None, 5, ["a@example.com", ""], ["a@example.com", 1], "not-an-address",
    "Name <a@example.com>", ["a@example.com b@example.com"],
])
@pytest.mark.parametrize("field", ["email_to", "monitor_owners"])
def test_invalid_recipient_lists(monkeypatch, value, field):
    inline(monkeypatch, **{field: value}, subscriptions=[{"id": SUB1}])
    monkeypatch.setenv("EMAIL_TO", "fallback@example.com")
    with pytest.raises(ValueError):
        load_config()


def test_monitor_owners_do_not_change_report_recipients(monkeypatch):
    inline(monkeypatch, monitor_owners=["owner1@example.com", "owner2@example.com"], subscriptions=[{"id": SUB1}])
    monkeypatch.setenv("EMAIL_TO", "fallback@example.com")
    assert load_config().subscriptions[0].email_to == "fallback@example.com"


def test_inline_config_has_highest_priority(monkeypatch):
    inline(monkeypatch)
    monkeypatch.setenv("MONITOR_CONFIG_PATH", "nonexistent.json")
    monkeypatch.setenv("SUBSCRIPTION_ID", "legacy")
    assert load_config() == MonitorConfig((SubscriptionConfig(SUB1, SUB1, "owner@example.com"),), (REPO,))


def test_file_config_precedes_legacy_and_relative_paths_work(monkeypatch):
    import config as module

    # Use an existing project file rather than a temporary directory.
    monkeypatch.chdir(module.Path(__file__).resolve().parents[1])
    monkeypatch.setenv("MONITOR_CONFIG_PATH", "monitor-config.json")
    monkeypatch.setenv("SUBSCRIPTION_ID", "legacy")
    monkeypatch.setenv("EMAIL_TO", "fallback@example.com")
    assert len(load_config().subscriptions) == 4


def test_legacy_config_preserves_non_uuid_ids_and_disables_new_collection(monkeypatch):
    monkeypatch.setenv("SUBSCRIPTION_ID", "test-subscription")
    monkeypatch.setenv("EMAIL_TO", "legacy@example.com")
    assert load_config() == MonitorConfig(
        (SubscriptionConfig("test-subscription", "test-subscription", "legacy@example.com"),), (), False,
    )


def test_recipient_overrides_and_optional_names(monkeypatch):
    inline(monkeypatch, subscriptions=[
        {"id": SUB1, "name": "Development", "email_to": "specific@example.com"},
        {"id": SUB2},
    ], repositories=[], usage_enabled=False)
    monkeypatch.setenv("EMAIL_TO", "fallback@example.com")
    config = load_config()
    assert config.subscriptions == (
        SubscriptionConfig(SUB1, "Development", "specific@example.com"),
        SubscriptionConfig(SUB2, SUB2, "fallback@example.com"),
    )
    assert config.repositories == ()
    assert config.usage_enabled is False


def test_all_explicit_recipients_do_not_require_email_to(monkeypatch):
    inline(monkeypatch)
    assert load_config().subscriptions[0].email_to == "owner@example.com"


@pytest.mark.parametrize("source,value", [
    ("SCAN_CONFIG_JSON", ""), ("SCAN_CONFIG_JSON", "{invalid"),
    ("SCAN_CONFIG_JSON", "null"), ("SCAN_CONFIG_JSON", "[]"),
    ("MONITOR_CONFIG_PATH", ""), ("MONITOR_CONFIG_PATH", "nonexistent.json"),
])
def test_explicit_invalid_config_never_falls_back(monkeypatch, source, value):
    monkeypatch.setenv(source, value)
    monkeypatch.setenv("SUBSCRIPTION_ID", SUB1)
    monkeypatch.setenv("EMAIL_TO", "fallback@example.com")
    with pytest.raises(ValueError):
        load_config()


@pytest.mark.parametrize("subscriptions", [
    [], {}, [None], [{"id": "invalid"}], [{"id": SUB1.replace("-", "")}],
    [{"id": SUB1}, {"id": SUB1.upper()}], [{"id": SUB1, "name": ""}],
    [{"id": SUB1, "email_to": ""}], [{"id": SUB1, "email_to": None}],
    [{"id": SUB1, "unknown": "typo"}],
])
def test_invalid_subscription_entries(monkeypatch, subscriptions):
    inline(monkeypatch, subscriptions=subscriptions)
    monkeypatch.setenv("EMAIL_TO", "fallback@example.com")
    with pytest.raises(ValueError):
        load_config()


@pytest.mark.parametrize("repository", [
    "http://dev.azure.com/org/project/_git/repo",
    "https://example.com/org/project/_git/repo",
    "https://dev.azure.com.evil/org/project/_git/repo",
    "https://user:secret@dev.azure.com/org/project/_git/repo",
    "https://dev.azure.com:443/org/project/_git/repo",
    "https://dev.azure.com/org/project/_git/repo?x=1",
    "https://dev.azure.com/org/project/_git/repo#branch",
    "https://dev.azure.com/org/project/_git/repo?",
    "https://dev.azure.com/org/project/_git/repo#",
    "https://dev.azure.com/org/project/_git/",
    "https://dev.azure.com/org/project/_git/repo/extra",
    "https://dev.azure.com/org/project/_git/repo/",
    "https://dev.azure.com/org/project/_git/%2f..",
    "https://dev.azure.com/org/project/_git/%252f..",
    "https://dev.azure.com/org/project/_git/%2e%2e",
    "https://dev.azure.com/org/project/_git/repo%0a",
    "https://dev.azure.com/org/project/_git/repo%XX",
    "https://dev.azure.com/org/project/_git/repo\\other",
    " https://dev.azure.com/org/project/_git/repo",
    "https://dev.azure.com/org/project/_git/re\npo",
    None, 123,
])
def test_untrusted_or_ambiguous_repository_urls_are_rejected(monkeypatch, repository):
    inline(monkeypatch, repositories=[repository])
    with pytest.raises(ValueError):
        load_config()


@pytest.mark.parametrize("organization", ["msazure", "MSAzure"])
def test_legacy_repository_urls_are_accepted(monkeypatch, organization):
    repository = f"https://{organization}.visualstudio.com/Cognitive%20Services/_git/RAI-AbuseEngine"
    inline(monkeypatch, repositories=[repository])
    assert load_config().repositories == (repository,)
    assert repository_parts(repository) == (organization, "Cognitive Services", "RAI-AbuseEngine")


@pytest.mark.parametrize("repository", [
    "http://msazure.visualstudio.com/project/_git/repo",
    "https://msazure.visualstudio.com.evil/project/_git/repo",
    "https://evil.msazure.visualstudio.com/project/_git/repo",
    "https://visualstudio.com/project/_git/repo",
    "https://user@msazure.visualstudio.com/project/_git/repo",
    "https://msazure.visualstudio.com:443/project/_git/repo",
    "https://msazure.visualstudio.com/project/_git/repo?",
    "https://msazure.visualstudio.com/project/_git/repo#",
    "https://msazure.visualstudio.com/project/_git/repo/extra",
    "https://msazure.visualstudio.com/project/_git/repo/",
    "https://msazure.visualstudio.com/project/_git/",
    "https://msazure.visualstudio.com/project/_git/%2f..",
    "https://msazure.visualstudio.com/project/_git/%252f..",
    "https://msazure.visualstudio.com/project/_git/%2e%2e",
    "https://msazure.visualstudio.com/project/_git/repo%0a",
    "https://msazure.visualstudio.com/project/_git/repo%XX",
    "https://msazure.visualstudio.com/project/_git/repo\\other",
])
def test_legacy_repository_urls_retain_strict_validation(monkeypatch, repository):
    inline(monkeypatch, repositories=[repository])
    with pytest.raises(ValueError):
        load_config()


@pytest.mark.parametrize("changes", [
    {"usage_enabled": "false"}, {"usage_enabled": 0}, {"repositories": REPO},
    {"repositories": None}, {"unexpected": True},
])
def test_invalid_schema(monkeypatch, changes):
    inline(monkeypatch, **changes)
    with pytest.raises(ValueError):
        load_config()


@pytest.mark.parametrize("legacy", [False, True])
def test_email_is_required_when_no_subscription_recipient_exists(monkeypatch, legacy):
    if legacy:
        monkeypatch.setenv("SUBSCRIPTION_ID", SUB1)
    else:
        inline(monkeypatch, subscriptions=[{"id": SUB1}])
    with pytest.raises(ValueError, match="EMAIL_TO"):
        load_config()


def test_configuration_is_immutable(monkeypatch):
    inline(monkeypatch)
    config = load_config()
    with pytest.raises(FrozenInstanceError):
        config.usage_enabled = False
    with pytest.raises(FrozenInstanceError):
        config.subscriptions[0].name = "Changed"
