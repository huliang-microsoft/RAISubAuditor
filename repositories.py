"""Bounded indexed-code references: likely consumers, never caller attribution."""

from __future__ import annotations

import base64
import copy
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import requests
from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError
from azure.identity import get_bearer_token_provider

from config import repository_parts


LOG = logging.getLogger("rai-devsub-monitor")
TOKEN_SCOPE = "499b84ac-1321-427f-aa17-267ca6975798/.default"
PAGE_SIZE = 25
MAX_RESULTS_PER_TERM = 50
MAX_ATTEMPTS = 3
MAX_RETRY_DELAY = 30
SEARCH_BUDGET_SECONDS = 60
DEFAULT_MAX_REQUESTS = 10000
DEFAULT_RUN_BUDGET_SECONDS = 10800
REQUEST_BUDGET_ERROR = "Run-wide repository search request budget exhausted"
TIME_BUDGET_ERROR = "Run-wide repository search time budget exhausted"
TIMEOUT = (5, 20)
# Undocumented ("internal") infoCode that Azure DevOps returns with count 0 for any query that has no matches,
# verified against msazure code search; treated as "no matches" only when the page is empty.
NO_RESULTS_INFO_CODE = 15
EVIDENCE = (
    "Indexed source-code references indicate likely consumers, not proof of callers or runtime usage. "
    "No matches does not prove a resource is unused. Coverage is limited to configured repositories "
    "and indexed branches."
)
_GENERIC_NAMES = {
    "default", "storage", "service", "resource", "account", "test", "prod",
    "production", "staging", "dev", "development", "namespace", "server",
    "cluster", "database", "endpoint", "unknown",
}


@dataclass(frozen=True)
class _Repository:
    url: str
    organization: str
    project: str
    name: str


class _SearchFailure(Exception):
    """Contains only a locally generated, credential-free error code."""


def _literal_term(value: str) -> str | None:
    # Reject syntax rather than deleting it and accidentally broadening a search.
    if (
        not value
        or len(value) > 2048
        or not re.fullmatch(r"[a-zA-Z0-9_./: -]+", value)
    ):
        return None
    return value


def _distinctive_name(value: str) -> bool:
    return (
        len(value) >= 6
        and sum(char.isalnum() for char in value) >= 6
        and any(char.isalpha() for char in value)
        and value.casefold() not in _GENERIC_NAMES
    )


def _retry_delay(value: str | None, attempt: int) -> float | None:
    if value is None:
        return float(2**attempt)
    try:
        delay = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return float(2**attempt)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        delay = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    if not math.isfinite(delay) or delay > MAX_RETRY_DELAY:
        return None
    return max(0.0, delay)


def _positive_budget(name: str, default: int) -> int:
    value = os.environ.get(name, str(default)).strip()
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError(f"{name} must be a positive integer")
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer") from None


class RepositorySearcher:
    def __init__(self, credential: TokenCredential, repositories: tuple[str, ...]):
        configured = []
        seen = set()
        for value in repositories:
            organization, project, name = repository_parts(value)
            identity = (organization.casefold(), project.casefold(), name.casefold())
            if identity in seen:
                continue
            seen.add(identity)
            url = f"https://dev.azure.com/{quote(organization, safe='')}/{quote(project, safe='')}/_git/{quote(name, safe='')}"
            configured.append(_Repository(url, organization, project, name))
        self._repositories = tuple(configured)
        self._credential = credential
        self._token_provider = get_bearer_token_provider(credential, TOKEN_SCOPE)
        self._pat = os.environ.get("AZURE_DEVOPS_PAT")
        self._max_requests = _positive_budget("REPOSITORY_SEARCH_MAX_REQUESTS", DEFAULT_MAX_REQUESTS)
        self._run_budget_seconds = _positive_budget(
            "REPOSITORY_SEARCH_TIME_BUDGET_SECONDS", DEFAULT_RUN_BUDGET_SECONDS,
        )
        self._requests_made = 0
        self._run_deadline: float | None = None
        self._run_error: str | None = None
        self._session = requests.Session()
        # Do not let ambient netrc credentials replace the explicit auth header.
        self._session.trust_env = False
        self._cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._repository_errors: dict[str, str] = {}
        self._authentication_error: str | None = None

    def close(self) -> None:
        self._session.close()

    def _exhaust_run_budget(self, code: str) -> str:
        if self._run_error is None:
            self._run_error = code
            LOG.warning("Repository search unavailable: %s", code)
        return self._run_error

    def _run_budget_error(self, now: float) -> str | None:
        if self._run_error is not None:
            return self._run_error
        if self._requests_made >= self._max_requests:
            return self._exhaust_run_budget(REQUEST_BUDGET_ERROR)
        if self._run_deadline is not None and now >= self._run_deadline:
            return self._exhaust_run_budget(TIME_BUDGET_ERROR)
        return None

    def _remaining_time(self, deadline: float) -> float:
        now = time.monotonic()
        error = self._run_budget_error(now)
        if error is not None:
            raise _SearchFailure(error)
        if now >= deadline:
            raise _SearchFailure("Search time budget exceeded")
        return deadline - now

    def _wait_to_retry(self, delay: float, deadline: float) -> None:
        if delay >= self._remaining_time(deadline):
            if deadline == self._run_deadline:
                raise _SearchFailure(self._exhaust_run_budget(TIME_BUDGET_ERROR))
            raise _SearchFailure("Search time budget exceeded")
        time.sleep(delay)

    def _headers(self) -> dict[str, str]:
        if self._pat:
            encoded = base64.b64encode(f":{self._pat}".encode()).decode("ascii")
            authorization = f"Basic {encoded}"
        else:
            if self._authentication_error is not None:
                raise _SearchFailure(self._authentication_error)
            try:
                token = self._token_provider()
            except (AzureError, ValueError):
                self._authentication_error = "Authentication unavailable"
                raise _SearchFailure(self._authentication_error) from None
            authorization = f"Bearer {token}"
        return {"Authorization": authorization, "Accept": "application/json"}

    def _request_page(
        self, repository: _Repository, term: str, skip: int, top: int, deadline: float,
    ) -> Any:
        url = (
            f"https://almsearch.dev.azure.com/{quote(repository.organization, safe='')}/"
            f"{quote(repository.project, safe='')}/_apis/search/codesearchresults?api-version=7.1"
        )
        body = {
            "searchText": f'"{term}"',
            "$skip": skip,
            "$top": top,
            "filters": {"Project": [repository.project], "Repository": [repository.name]},
            "$orderBy": [{"field": "filename", "sortOrder": "ASC"}],
            "includeFacets": False,
            "includeSnippet": False,
        }
        self._remaining_time(deadline)
        headers = self._headers()
        for attempt in range(MAX_ATTEMPTS):
            remaining = self._remaining_time(deadline)
            timeout = (min(TIMEOUT[0], remaining / 2), min(TIMEOUT[1], remaining / 2))
            self._requests_made += 1
            try:
                response = self._session.post(
                    url, json=body, headers=headers, timeout=timeout, allow_redirects=False,
                )
            except requests.RequestException:
                if attempt + 1 == MAX_ATTEMPTS:
                    raise _SearchFailure("Request failed") from None
                self._wait_to_retry(2**attempt, deadline)
                continue
            try:
                if response.status_code == 200:
                    try:
                        return response.json()
                    except ValueError:
                        raise _SearchFailure("Invalid JSON response") from None
                code = f"HTTP {response.status_code}"
                if response.status_code in {401, 403}:
                    self._repository_errors[repository.url] = code
                if response.status_code not in {408, 429, 500, 502, 503, 504}:
                    raise _SearchFailure(code)
                delay = _retry_delay(response.headers.get("Retry-After"), attempt)
                if attempt + 1 == MAX_ATTEMPTS or delay is None:
                    raise _SearchFailure(code)
            finally:
                response.close()
            self._wait_to_retry(delay, deadline)
        raise _SearchFailure("Retry limit reached")

    @staticmethod
    def _validate_page(
        document: Any, repository: _Repository, top: int,
    ) -> tuple[int, int, list[str]]:
        if not isinstance(document, dict):
            raise _SearchFailure("Invalid response shape")
        count, info, results = document.get("count"), document.get("infoCode", 0), document.get("results")
        if (
            type(count) is not int or count < 0
            or type(info) is not int or info < 0
            or not isinstance(results, list) or len(results) > top or count < len(results)
        ):
            raise _SearchFailure("Invalid response shape")
        paths = []
        for result in results:
            if not isinstance(result, dict):
                raise _SearchFailure("Invalid result shape")
            project, repo, path = result.get("project"), result.get("repository"), result.get("path")
            if not isinstance(project, dict) or not isinstance(repo, dict):
                raise _SearchFailure("Missing result scope")
            if not all(
                any(isinstance(scope.get(key), str) and scope[key].casefold() == expected.casefold()
                    for key in ("name", "id"))
                for scope, expected in ((project, repository.project), (repo, repository.name))
            ):
                raise _SearchFailure("Unexpected result scope")
            if (
                not isinstance(path, str) or not path.startswith("/") or len(path) > 4096
                or "\\" in path
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
            ):
                raise _SearchFailure("Invalid result path")
            paths.append(path)
        return count, info, paths

    def _search(self, repository: _Repository, term: str) -> dict[str, Any]:
        key = (repository.url, term.casefold())
        if key in self._cache:
            return self._cache[key]
        now = time.monotonic()
        # Check cached permission failures first so denied repositories are reported as such,
        # not later as run-budget exhaustion.
        unavailable = self._repository_errors.get(repository.url) or self._authentication_error
        if unavailable is not None:
            return {
                "matches": [], "errors": [{"repository": repository.url, "error": unavailable}],
                "truncated": False,
            }
        budget_error = self._run_budget_error(now)
        if budget_error is not None:
            return {
                "matches": [], "errors": [{"repository": repository.url, "error": budget_error}],
                "truncated": True,
            }
        result: dict[str, Any] = {"matches": [], "errors": [], "truncated": False}
        seen: set[str] = set()
        skip, total = 0, None
        if self._run_deadline is None:
            self._run_deadline = now + self._run_budget_seconds
        deadline = min(now + SEARCH_BUDGET_SECONDS, self._run_deadline)
        try:
            while skip < MAX_RESULTS_PER_TERM:
                top = min(PAGE_SIZE, MAX_RESULTS_PER_TERM - skip)
                document = self._request_page(repository, term, skip, top, deadline)
                count, info, paths = self._validate_page(document, repository, top)
                total = count if total is None else max(total, count)
                if info == 8:
                    result["truncated"] = True
                elif info == NO_RESULTS_INFO_CODE and count == 0 and not paths:
                    pass
                elif info:
                    result["truncated"] = True
                    result["errors"].append({"repository": repository.url, "error": f"Search infoCode {info}"})
                    LOG.warning("Repository search incomplete: infoCode %d", info)
                if not paths and skip < total:
                    raise _SearchFailure("Incomplete search response")
                if paths and all(path in seen for path in paths):
                    raise _SearchFailure("Repeated search page")
                for path in paths:
                    if path not in seen:
                        seen.add(path)
                        result["matches"].append({
                            "repository": repository.url,
                            "path": path,
                            "url": f"{repository.url}?path={quote(path, safe='')}",
                            "matched_term": term,
                        })
                skip += len(paths)
                if info not in {0, 8, NO_RESULTS_INFO_CODE} or skip >= total:
                    break
            result["truncated"] = result["truncated"] or (total is not None and skip < total)
        except _SearchFailure as error:
            code = str(error)
            result["errors"].append({"repository": repository.url, "error": code})
            result["truncated"] = (
                result["truncated"] or self._run_error is not None or (total is not None and skip < total)
            )
            if code in {"HTTP 401", "HTTP 403"}:
                LOG.warning(
                    "Repository search skipped for %s: no permission (%s). Add the job identity to the "
                    "Azure DevOps organization with Code (Read), or deploy with AZURE_DEVOPS_PAT.",
                    repository.url, code,
                )
            elif code != self._run_error:
                LOG.warning("Repository search unavailable: %s", code)
        self._cache[key] = result
        return result

    def references(self, resource_id: str, resource_name: str) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "Disabled", "evidence": EVIDENCE, "matches": [], "errors": [], "truncated": False,
        }
        if not self._repositories:
            return result
        terms = []
        identifier = _literal_term(resource_id)
        if identifier is not None:
            terms.append(identifier)
        name = _literal_term(resource_name)
        if name is not None and _distinctive_name(name) and name.casefold() not in {term.casefold() for term in terms}:
            terms.append(name)
        for repository in self._repositories:
            if identifier is None:
                result["errors"].append({"repository": repository.url, "error": "Unsafe or empty resource ID"})
            for term in terms:
                found = self._search(repository, term)
                result["matches"].extend(found["matches"])
                for error in found["errors"]:
                    if error not in result["errors"]:
                        result["errors"].append(error)
                result["truncated"] = result["truncated"] or found["truncated"]
        result["status"] = "Matched" if result["matches"] else ("Unavailable" if result["errors"] else "No matches")
        if result["errors"] or result["truncated"]:
            result["evidence"] += " Search coverage is incomplete."
        if self._run_error is not None and any(error["error"] == self._run_error for error in result["errors"]):
            result["evidence"] += f" {self._run_error}; unsearched references are unavailable."
        return copy.deepcopy(result)
