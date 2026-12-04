import base64
from unittest.mock import Mock

import pytest
import requests
from azure.core.credentials import AccessToken, TokenCredential
from azure.core.exceptions import ClientAuthenticationError

import repositories
from repositories import RepositorySearcher


REPO = "https://dev.azure.com/msazure/Cognitive%20Services/_git/Service-RAI-ContentFiltering"
OTHER_REPO = "https://dev.azure.com/msazure/Cognitive%20Services/_git/RAI-Service-Ops-Platform"
RESOURCE_ID = "/subscriptions/c920e969-c175-44e3-a64b-d3009bafe279/resourceGroups/rai-dev/providers/Microsoft.Storage/storageAccounts/raiassets01"


def row(path="/src/settings.json", **changes):
    result = {
        "project": {"name": "Cognitive Services"},
        "repository": {"name": "Service-RAI-ContentFiltering"},
        "path": path,
        "url": "https://untrusted.example/not-a-file",
    }
    result.update(changes)
    return result


def response(results=None, count=None, info=0, status=200, retry_after=None):
    results = [] if results is None else results
    return Mock(
        status_code=status,
        headers={} if retry_after is None else {"Retry-After": retry_after},
        json=Mock(return_value={"count": len(results) if count is None else count, "results": results, "infoCode": info}),
    )


@pytest.fixture
def search(monkeypatch):
    monkeypatch.delenv("AZURE_DEVOPS_PAT", raising=False)
    monkeypatch.delenv("REPOSITORY_SEARCH_MAX_REQUESTS", raising=False)
    monkeypatch.delenv("REPOSITORY_SEARCH_TIME_BUDGET_SECONDS", raising=False)
    session = Mock()
    session.post.return_value = response()
    monkeypatch.setattr(repositories.requests, "Session", Mock(return_value=session))
    monkeypatch.setattr(repositories.time, "sleep", Mock())
    credential = Mock(spec=TokenCredential)
    credential.get_token.return_value = AccessToken("private-access-token", 9999999999)
    searcher = RepositorySearcher(credential, (REPO,))
    yield searcher, session, credential
    searcher.close()


def test_search_uses_project_repo_filters_literal_terms_and_entra_token(search):
    searcher, session, credential = search
    result = searcher.references(RESOURCE_ID, "raiassets01")
    assert result["status"] == "No matches"
    assert "not proof of callers" in result["evidence"]
    assert "does not prove a resource is unused" in result["evidence"]
    assert session.post.call_count == 2
    credential.get_token.assert_called_once_with("499b84ac-1321-427f-aa17-267ca6975798/.default")
    first, second = session.post.call_args_list
    assert first.args[0] == (
        "https://almsearch.dev.azure.com/msazure/Cognitive%20Services/"
        "_apis/search/codesearchresults?api-version=7.1"
    )
    assert first.kwargs["headers"]["Authorization"] == "Bearer private-access-token"
    assert first.kwargs["json"]["filters"] == {
        "Project": ["Cognitive Services"], "Repository": ["Service-RAI-ContentFiltering"],
    }
    assert first.kwargs["json"]["searchText"] == f'"{RESOURCE_ID}"'
    assert second.kwargs["json"]["searchText"] == '"raiassets01"'
    assert first.kwargs["timeout"] == (5, 20)
    assert first.kwargs["allow_redirects"] is False
    assert session.trust_env is False


def test_stable_file_links_are_built_from_configured_repository_not_result_url(search):
    searcher, session, _ = search
    session.post.return_value = response([row("/src/a & b.json?x=#fragment")])
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Matched"
    assert result["matches"] == [{
        "repository": REPO, "path": "/src/a & b.json?x=#fragment",
        "url": REPO + "?path=%2Fsrc%2Fa%20%26%20b.json%3Fx%3D%23fragment",
        "matched_term": RESOURCE_ID,
    }]
    assert "untrusted.example" not in repr(result)


@pytest.mark.parametrize("include_modern", [False, True])
def test_legacy_repositories_use_canonical_search_links_and_deduplicate(search, include_modern):
    _, session, credential = search
    legacy = "https://msazure.visualstudio.com/Cognitive%20Services/_git/Service-RAI-ContentFiltering"
    configured = (legacy, REPO) if include_modern else (legacy,)
    searcher = RepositorySearcher(credential, configured)
    session.post.return_value = response([row()])
    try:
        result = searcher.references(RESOURCE_ID, "tiny")
        assert result["status"] == "Matched"
        assert session.post.call_count == 1
        call = session.post.call_args
        assert call.args[0].startswith("https://almsearch.dev.azure.com/msazure/Cognitive%20Services/")
        assert call.kwargs["json"]["filters"]["Repository"] == ["Service-RAI-ContentFiltering"]
        assert result["matches"][0]["repository"] == REPO
        assert result["matches"][0]["url"] == REPO + "?path=%2Fsrc%2Fsettings.json"
    finally:
        searcher.close()


def test_search_caches_terms_and_returns_independent_results(search):
    searcher, session, _ = search
    session.post.return_value = response([row()])
    first = searcher.references(RESOURCE_ID, "raiassets01")
    first["matches"][0]["path"] = "changed"
    second = searcher.references(RESOURCE_ID, "raiassets01")
    assert session.post.call_count == 2
    assert second["matches"][0]["path"] == "/src/settings.json"


def test_shared_name_search_is_cached_across_different_resources(search):
    searcher, session, _ = search
    searcher.references(RESOURCE_ID, "sharedassets01")
    searcher.references(RESOURCE_ID + "other", "sharedassets01")
    assert session.post.call_count == 3
    terms = [call.kwargs["json"]["searchText"] for call in session.post.call_args_list]
    assert terms.count('"sharedassets01"') == 1


def test_pat_is_only_used_in_header_and_never_asks_entra(monkeypatch, search):
    _, session, credential = search
    monkeypatch.setenv("AZURE_DEVOPS_PAT", "private-pat")
    searcher = RepositorySearcher(credential, (REPO,))
    try:
        result = searcher.references(RESOURCE_ID, "tiny")
        call = session.post.call_args
        assert call.kwargs["headers"]["Authorization"] == (
            "Basic " + base64.b64encode(b":private-pat").decode()
        )
        assert "private-pat" not in repr(result)
        assert "private-pat" not in repr(call.kwargs["json"])
        credential.get_token.assert_not_called()
    finally:
        searcher.close()


def test_disabled_search_does_not_authenticate_or_request_and_closes_session(search):
    _, session, credential = search
    searcher = RepositorySearcher(credential, ())
    assert searcher.references(RESOURCE_ID, "raiassets01")["status"] == "Disabled"
    credential.get_token.assert_not_called()
    session.post.assert_not_called()
    searcher.close()
    session.close.assert_called_once()


@pytest.mark.parametrize("name", [
    "test", "prod", "storage", "default", "database", "server", "123456",
    'asset01" OR repo:other OR "', "asset01*", "asset01?", "asset01\\", "asset\n01",
])
def test_generic_names_and_query_syntax_never_broaden_search(search, name):
    searcher, session, _ = search
    searcher.references(RESOURCE_ID, name)
    assert session.post.call_count == 1
    assert session.post.call_args.kwargs["json"]["searchText"] == f'"{RESOURCE_ID}"'


def test_unsafe_id_does_not_become_a_query_and_is_not_reported_as_no_matches(search):
    searcher, session, _ = search
    result = searcher.references('x" OR repo:other', "tiny")
    assert result["status"] == "Unavailable"
    session.post.assert_not_called()


def test_pagination_collects_remaining_page_without_false_truncation(search):
    searcher, session, _ = search
    session.post.side_effect = [
        response([row(f"/file{i}") for i in range(25)], count=26),
        response([row("/last")], count=26),
    ]
    result = searcher.references(RESOURCE_ID, "tiny")
    assert len(result["matches"]) == 26
    assert result["truncated"] is False
    assert [call.kwargs["json"]["$skip"] for call in session.post.call_args_list] == [0, 25]


@pytest.mark.parametrize("count,truncated", [(50, False), (51, True), (1000, True)])
def test_total_results_are_bounded_per_repo_term(search, count, truncated):
    searcher, session, _ = search
    session.post.side_effect = [
        response([row(f"/file{i}") for i in range(25)], count=count),
        response([row(f"/file{i}") for i in range(25, 50)], count=count),
    ]
    result = searcher.references(RESOURCE_ID, "tiny")
    assert len(result["matches"]) == 50
    assert result["truncated"] is truncated
    assert session.post.call_count == 2


def test_info_code_eight_marks_server_side_truncation(search):
    searcher, session, _ = search
    session.post.return_value = response([row()], info=8)
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Matched"
    assert result["truncated"] is True
    assert result["errors"] == []


@pytest.mark.parametrize("info", [1, 2, 3, 6, 7, 9, 19, 99])
def test_non_success_info_codes_never_imply_no_matches(search, info):
    searcher, session, _ = search
    session.post.return_value = response(info=info)
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Unavailable"
    assert result["truncated"] is True
    assert result["errors"][0]["error"] == f"Search infoCode {info}"


def test_info_code_15_with_empty_page_is_no_matches(search, caplog):
    searcher, session, _ = search
    session.post.return_value = response(info=15)
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "No matches"
    assert result["errors"] == [] and result["truncated"] is False
    assert "incomplete" not in result["evidence"]
    assert caplog.records == []


def test_info_code_15_with_results_is_still_incomplete(search):
    searcher, session, _ = search
    session.post.return_value = response(results=[row("/a.json")], info=15)
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["truncated"] is True
    assert result["errors"][0]["error"] == "Search infoCode 15"


@pytest.mark.parametrize("status", [301, 302, 400, 401, 403, 404])
def test_http_failures_are_unavailable_not_no_matches_or_silently_followed(search, status):
    searcher, session, _ = search
    session.post.return_value = response(status=status)
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Unavailable"
    assert result["errors"] == [{"repository": REPO, "error": f"HTTP {status}"}]
    assert session.post.call_count == 1
    session.post.return_value.close.assert_called_once()


@pytest.mark.parametrize("error", [
    ClientAuthenticationError(message="private-access-token private-pat"),
    ValueError("private-access-token private-pat"),
])
def test_authentication_errors_are_sanitized(search, caplog, error):
    searcher, session, credential = search
    credential.get_token.side_effect = error
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Unavailable"
    assert result["errors"][0]["error"] == "Authentication unavailable"
    assert "private-access-token" not in caplog.text + repr(result)
    assert "private-pat" not in caplog.text + repr(result)
    session.post.assert_not_called()


@pytest.mark.parametrize("status", [401, 403])
def test_repository_auth_failures_are_cached_across_terms_and_resources(search, caplog, status):
    searcher, session, credential = search
    session.post.return_value = response(status=status)
    for index in range(100):
        result = searcher.references(RESOURCE_ID + str(index), "raiassets01")
        assert result["status"] == "Unavailable"
        assert "incomplete" in result["evidence"]
        assert result["errors"] == [{"repository": REPO, "error": f"HTTP {status}"}]
    assert session.post.call_count == 1
    assert credential.get_token.call_count == 1
    assert len(caplog.records) == 1
    assert f"Repository search skipped for {REPO}: no permission (HTTP {status})" in caplog.text


@pytest.mark.parametrize("error", [
    ClientAuthenticationError(message="private-access-token private-pat"),
    ValueError("private-access-token private-pat"),
])
def test_token_failure_is_cached_for_all_repositories_and_resources(search, caplog, error):
    _, session, credential = search
    credential.get_token.side_effect = error
    searcher = RepositorySearcher(credential, (REPO, OTHER_REPO))
    try:
        for index in range(100):
            result = searcher.references(RESOURCE_ID + str(index), "raiassets01")
            assert result["status"] == "Unavailable"
            assert len(result["errors"]) == 2
            assert "incomplete" in result["evidence"]
        credential.get_token.assert_called_once()
        session.post.assert_not_called()
        assert len(caplog.records) == 1
        assert "private-access-token" not in repr(result) + caplog.text
        assert "private-pat" not in repr(result) + caplog.text
    finally:
        searcher.close()


def test_auth_failure_in_one_repository_does_not_disable_another(search):
    _, session, credential = search
    session.post.side_effect = [
        response(status=403),
        response([row(repository={"name": "RAI-Service-Ops-Platform"})]),
        response([row(repository={"name": "RAI-Service-Ops-Platform"})]),
    ]
    searcher = RepositorySearcher(credential, (REPO, OTHER_REPO))
    try:
        result = searcher.references(RESOURCE_ID, "raiassets01")
        assert result["status"] == "Matched"
        assert {match["repository"] for match in result["matches"]} == {OTHER_REPO}
        assert result["errors"] == [{"repository": REPO, "error": "HTTP 403"}]
        assert session.post.call_count == 3
        assert "incomplete" in result["evidence"]
    finally:
        searcher.close()


def test_retry_delay_cannot_exceed_remaining_search_budget(search, monkeypatch):
    searcher, session, _ = search
    clock = Mock(return_value=0)
    monkeypatch.setattr(repositories.time, "monotonic", clock)

    def throttled(*args, **kwargs):
        clock.return_value = 50
        return response(status=429, retry_after="20")

    session.post.side_effect = throttled
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Unavailable"
    assert result["errors"][0]["error"] == "Search time budget exceeded"
    assert session.post.call_count == 1
    repositories.time.sleep.assert_not_called()


def test_search_time_budget_is_shared_across_pages(search, monkeypatch):
    searcher, session, _ = search
    clock = Mock(return_value=0)
    monkeypatch.setattr(repositories.time, "monotonic", clock)

    def slow_page(*args, **kwargs):
        clock.return_value = 61
        return response([row(f"/file{i}") for i in range(25)], count=30)

    session.post.side_effect = slow_page
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Matched"
    assert len(result["matches"]) == 25
    assert result["errors"][0]["error"] == "Search time budget exceeded"
    assert result["truncated"] is True
    assert session.post.call_count == 1


def test_request_timeouts_are_limited_by_remaining_search_budget(search, monkeypatch):
    searcher, session, credential = search
    clock = Mock(return_value=0)
    monkeypatch.setattr(repositories.time, "monotonic", clock)

    def slow_authentication(*args, **kwargs):
        clock.return_value = 56
        return AccessToken("private-access-token", 9999999999)

    credential.get_token.side_effect = slow_authentication
    assert searcher.references(RESOURCE_ID, "tiny")["status"] == "No matches"
    assert session.post.call_args.kwargs["timeout"] == (2, 2)


def test_default_run_wide_limits(search):
    searcher, _, _ = search
    assert searcher._max_requests == 10000
    assert searcher._run_budget_seconds == 10800


@pytest.mark.parametrize("name", [
    "REPOSITORY_SEARCH_MAX_REQUESTS", "REPOSITORY_SEARCH_TIME_BUDGET_SECONDS",
])
@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "nan", "private-secret", "1_000"])
def test_invalid_run_budgets_fail_before_creating_a_session(search, monkeypatch, name, value):
    _, _, credential = search
    monkeypatch.setenv(name, value)
    repositories.requests.Session.reset_mock()
    with pytest.raises(ValueError, match=name) as error:
        RepositorySearcher(credential, (REPO,))
    assert "private-secret" not in str(error.value)
    repositories.requests.Session.assert_not_called()


def test_run_request_budget_covers_all_repositories_terms_and_resources(search, monkeypatch, caplog):
    _, session, credential = search
    monkeypatch.setenv("REPOSITORY_SEARCH_MAX_REQUESTS", "3")
    searcher = RepositorySearcher(credential, (REPO, OTHER_REPO))
    try:
        for index in range(1000):
            result = searcher.references(RESOURCE_ID + str(index), "raiassets01")
            assert result["status"] == "Unavailable"
            assert result["truncated"] is True
            assert "Run-wide repository search request budget exhausted" in result["evidence"]
            assert all(error["error"] == "Run-wide repository search request budget exhausted"
                       for error in result["errors"])
        assert session.post.call_count == 3
        assert credential.get_token.call_count == 1
        assert len(caplog.records) == 1
    finally:
        searcher.close()


@pytest.mark.parametrize("transport_error", [False, True])
def test_retry_attempts_consume_run_request_budget(search, monkeypatch, transport_error):
    _, session, credential = search
    monkeypatch.setenv("REPOSITORY_SEARCH_MAX_REQUESTS", "2")
    if transport_error:
        session.post.side_effect = requests.Timeout("private-access-token")
    else:
        session.post.return_value = response(status=503)
    searcher = RepositorySearcher(credential, (REPO,))
    try:
        result = searcher.references(RESOURCE_ID, "tiny")
        assert result["status"] == "Unavailable"
        assert result["truncated"] is True
        assert result["errors"][0]["error"] == "Run-wide repository search request budget exhausted"
        assert session.post.call_count == 2
        repositories.time.sleep.assert_called_once_with(1)
    finally:
        searcher.close()


def test_pagination_consumes_run_request_budget_and_retains_partial_matches(search, monkeypatch):
    _, session, credential = search
    monkeypatch.setenv("REPOSITORY_SEARCH_MAX_REQUESTS", "1")
    session.post.return_value = response([row(f"/file{i}") for i in range(25)], count=30)
    searcher = RepositorySearcher(credential, (REPO,))
    try:
        result = searcher.references(RESOURCE_ID, "tiny")
        assert result["status"] == "Matched"
        assert len(result["matches"]) == 25
        assert result["truncated"] is True
        assert result["errors"][0]["error"] == "Run-wide repository search request budget exhausted"
        assert session.post.call_count == 1
    finally:
        searcher.close()


@pytest.mark.parametrize("matched", [False, True])
def test_completed_cache_hits_remain_usable_after_run_budget_exhaustion(search, monkeypatch, matched):
    _, session, credential = search
    monkeypatch.setenv("REPOSITORY_SEARCH_MAX_REQUESTS", "1")
    session.post.return_value = response([row()] if matched else [])
    searcher = RepositorySearcher(credential, (REPO,))
    try:
        original = searcher.references(RESOURCE_ID, "tiny")
        assert searcher.references(RESOURCE_ID + "other", "tiny")["status"] == "Unavailable"
        assert searcher.references(RESOURCE_ID, "tiny") == original
        assert original["status"] == ("Matched" if matched else "No matches")
        assert original["truncated"] is False
        assert session.post.call_count == 1
    finally:
        searcher.close()


def test_run_time_budget_covers_all_searches_and_starts_at_first_uncached_search(search, monkeypatch):
    _, session, credential = search
    monkeypatch.setenv("REPOSITORY_SEARCH_TIME_BUDGET_SECONDS", "2")
    clock = Mock(return_value=0)
    monkeypatch.setattr(repositories.time, "monotonic", clock)
    searcher = RepositorySearcher(credential, (REPO,))
    try:
        clock.return_value = 100
        assert searcher.references(RESOURCE_ID, "tiny")["status"] == "No matches"
        assert session.post.call_args.kwargs["timeout"] == (1, 1)
        clock.return_value = 102
        for index in range(100):
            result = searcher.references(RESOURCE_ID + str(index), "raiassets01")
            assert result["status"] == "Unavailable"
            assert result["truncated"] is True
            assert result["errors"][0]["error"] == "Run-wide repository search time budget exhausted"
            assert "Run-wide repository search time budget exhausted" in result["evidence"]
        assert session.post.call_count == 1
        credential.get_token.assert_called_once()
    finally:
        searcher.close()


def test_denied_repositories_are_not_reported_as_budget_exhaustion(search, monkeypatch, caplog):
    _, session, credential = search
    monkeypatch.setenv("REPOSITORY_SEARCH_TIME_BUDGET_SECONDS", "2")
    clock = Mock(return_value=0)
    monkeypatch.setattr(repositories.time, "monotonic", clock)
    session.post.return_value = response(status=401)
    searcher = RepositorySearcher(credential, (REPO,))
    try:
        assert searcher.references(RESOURCE_ID, "raiassets01")["errors"][0]["error"] == "HTTP 401"
        clock.return_value = 1000
        for index in range(10):
            result = searcher.references(RESOURCE_ID + str(index), "raiassets01")
            assert result["errors"] == [{"repository": REPO, "error": "HTTP 401"}]
        assert session.post.call_count == 1
        assert "budget exhausted" not in caplog.text
        assert len(caplog.records) == 1
    finally:
        searcher.close()


def test_retry_after_cannot_exceed_remaining_run_time_budget(search, monkeypatch):
    _, session, credential = search
    monkeypatch.setenv("REPOSITORY_SEARCH_TIME_BUDGET_SECONDS", "5")
    monkeypatch.setattr(repositories.time, "monotonic", Mock(return_value=0))
    session.post.return_value = response(status=429, retry_after="6")
    searcher = RepositorySearcher(credential, (REPO,))
    try:
        result = searcher.references(RESOURCE_ID, "raiassets01")
        assert result["status"] == "Unavailable"
        assert result["truncated"] is True
        assert result["errors"][0]["error"] == "Run-wide repository search time budget exhausted"
        assert session.post.call_count == 1
        repositories.time.sleep.assert_not_called()
    finally:
        searcher.close()


@pytest.mark.parametrize("retry_after,expected_delay", [("7", 7), ("bad-header", 1), ("0", 0)])
def test_transient_failures_retry_and_honor_retry_after(search, retry_after, expected_delay):
    searcher, session, _ = search
    first = response(status=429, retry_after=retry_after)
    session.post.side_effect = [first, response([row()])]
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Matched"
    repositories.time.sleep.assert_called_once_with(expected_delay)
    first.close.assert_called_once()


def test_long_retry_after_fails_without_violating_server_delay(search):
    searcher, session, _ = search
    session.post.return_value = response(status=429, retry_after="120")
    assert searcher.references(RESOURCE_ID, "tiny")["status"] == "Unavailable"
    assert session.post.call_count == 1
    repositories.time.sleep.assert_not_called()


def test_retries_are_bounded_and_never_expose_response_body(search, caplog):
    searcher, session, _ = search
    session.post.return_value = response(status=503)
    session.post.return_value.text = "private-access-token"
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Unavailable"
    assert session.post.call_count == 3
    assert "private-access-token" not in caplog.text + repr(result)


def test_request_exceptions_are_retried_and_sanitized(search, caplog):
    searcher, session, _ = search
    session.post.side_effect = requests.Timeout("private-access-token")
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Unavailable"
    assert result["errors"][0]["error"] == "Request failed"
    assert session.post.call_count == 3
    assert "private-access-token" not in caplog.text + repr(result)


def test_partial_results_survive_a_later_page_failure(search):
    searcher, session, _ = search
    session.post.side_effect = [
        response([row(f"/file{i}") for i in range(25)], count=30),
        response(status=403),
    ]
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Matched"
    assert len(result["matches"]) == 25
    assert result["errors"][0]["error"] == "HTTP 403"
    assert result["truncated"] is True


def test_partial_results_survive_another_repository_failure(search):
    _, session, credential = search
    session.post.side_effect = [response([row()]), response(status=403)]
    searcher = RepositorySearcher(credential, (REPO, OTHER_REPO))
    try:
        result = searcher.references(RESOURCE_ID, "tiny")
        assert result["status"] == "Matched"
        assert len(result["matches"]) == 1
        assert result["errors"] == [{"repository": OTHER_REPO, "error": "HTTP 403"}]
    finally:
        searcher.close()


@pytest.mark.parametrize("document", [
    None, [], {}, {"count": 0}, {"count": True, "results": []},
    {"count": -1, "results": []}, {"count": 1, "results": "bad"},
    {"count": 0, "results": [], "infoCode": "bad"},
    {"count": 1, "results": [None]}, {"count": 1, "results": [{}]},
    {"count": 1, "results": [row(path="relative")]},
    {"count": 1, "results": [row(path="/bad\npath")]},
    {"count": 1, "results": [row(project={"name": "other-project"})]},
    {"count": 1, "results": [row(repository={"name": "other-repo"})]},
    {"count": 1, "results": []},
])
def test_invalid_or_out_of_scope_responses_are_unavailable(search, document):
    searcher, session, _ = search
    session.post.return_value.json.return_value = document
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Unavailable"
    assert result["errors"]


def test_invalid_json_is_sanitized(search, caplog):
    searcher, session, _ = search
    session.post.return_value.json.side_effect = ValueError("private-access-token")
    result = searcher.references(RESOURCE_ID, "tiny")
    assert result["status"] == "Unavailable"
    assert result["errors"][0]["error"] == "Invalid JSON response"
    assert "private-access-token" not in repr(result) + caplog.text


def test_repeated_pages_cannot_loop_or_produce_false_complete_evidence(search):
    searcher, session, _ = search
    session.post.return_value = response([row()], count=50)
    result = searcher.references(RESOURCE_ID, "tiny")
    assert len(result["matches"]) == 1
    assert result["truncated"] is True
    assert result["errors"][0]["error"] == "Repeated search page"
    assert session.post.call_count == 2


def test_unexpected_programming_errors_are_not_swallowed(search):
    searcher, session, _ = search
    session.post.side_effect = RuntimeError("bug")
    with pytest.raises(RuntimeError, match="bug"):
        searcher.references(RESOURCE_ID, "tiny")


def test_untrusted_repository_is_rejected_before_a_session_is_created(search):
    _, _, credential = search
    repositories.requests.Session.reset_mock()
    with pytest.raises(ValueError):
        RepositorySearcher(credential, ("https://attacker.example/org/project/_git/repo",))
    repositories.requests.Session.assert_not_called()
