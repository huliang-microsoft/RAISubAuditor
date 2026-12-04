"""Validated monitor settings, with explicit configuration taking precedence."""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import UUID


_EMAIL = re.compile(r"[^@\s;,<>\"']+@[^@\s;,<>\"']+\.[^@\s;,<>\"']+")


@dataclass(frozen=True)
class SubscriptionConfig:
    id: str
    name: str
    # Semicolon-separated recipients, as accepted by the Outlook connector's To field.
    email_to: str
    cost_threshold_usd: float | None = None


@dataclass(frozen=True)
class MonitorConfig:
    subscriptions: tuple[SubscriptionConfig, ...]
    repositories: tuple[str, ...]
    usage_enabled: bool = True


def repository_parts(value: str) -> tuple[str, str, str]:
    """Validate an explicit Azure DevOps Services repository URL."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Repository URLs must be nonempty strings without surrounding whitespace")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Repository URLs must not contain control characters")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or "?" in value
        or "#" in value
        or "\\" in value
    ):
        raise ValueError("Repositories must use HTTPS without credentials, query, or fragment")
    parts = parsed.path.split("/")
    if parsed.netloc.lower() == "dev.azure.com":
        if len(parts) != 5 or parts[0] or parts[3] != "_git":
            raise ValueError("Repository URLs must have organization/project/_git/repository paths")
        components = (parts[1], parts[2], parts[4])
    else:
        legacy = re.fullmatch(r"([a-zA-Z0-9][a-zA-Z0-9-]*)\.visualstudio\.com", parsed.netloc, re.IGNORECASE)
        if legacy is None:
            raise ValueError("Repository hosts must be dev.azure.com or organization.visualstudio.com")
        if len(parts) != 4 or parts[0] or parts[2] != "_git":
            raise ValueError("Legacy repository URLs must have project/_git/repository paths")
        components = (legacy.group(1), parts[1], parts[3])
    decoded = []
    for part in components:
        if re.search(r"%(?![0-9a-fA-F]{2})", part):
            raise ValueError("Repository URLs contain invalid percent encoding")
        component = unquote(part, errors="strict")
        if (
            not component.strip()
            or component != component.strip()
            or component in {".", ".."}
            or any(char in component for char in "/\\%?#")
            or any(ord(char) < 32 or ord(char) == 127 for char in component)
        ):
            raise ValueError("Repository URLs contain invalid path components")
        decoded.append(component)
    organization, project, repository = decoded
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", organization):
        raise ValueError("Repository URLs contain an invalid organization")
    return organization, project, repository


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value.strip()


def _recipients(value: Any, field: str) -> str:
    """Validate one address, a ';'/','-separated string, or a list of addresses."""
    if isinstance(value, str):
        items = re.split(r"[;,]", value)
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        items = value
    else:
        raise ValueError(f"{field} must be an email address string or an array of email addresses")
    addresses: dict[str, str] = {}
    for item in items:
        address = item.strip()
        if not address:
            if isinstance(value, list):
                raise ValueError(f"{field} must not contain empty email addresses")
            continue
        if not _EMAIL.fullmatch(address):
            raise ValueError(f"{field} contains an invalid email address")
        addresses.setdefault(address.lower(), address)
    if not addresses:
        raise ValueError(f"{field} must contain at least one email address")
    return ";".join(addresses.values())


def _parse_config(document: Any) -> MonitorConfig:
    if not isinstance(document, dict):
        raise ValueError("Monitor configuration must be a JSON object")
    if document.keys() - {"subscriptions", "repositories", "usage_enabled", "email_to", "monitor_owners"}:
        raise ValueError("Monitor configuration contains unsupported fields")
    # monitor_owners only configures deployment's failed-run alert; validate it so the job rejects typos too.
    if "monitor_owners" in document:
        _recipients(document["monitor_owners"], "monitor_owners")
    default_recipients = (
        _recipients(document["email_to"], "email_to") if "email_to" in document else None
    )
    entries = document.get("subscriptions")
    if not isinstance(entries, list) or not entries:
        raise ValueError("subscriptions must be a nonempty array")
    subscriptions = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each subscription must be an object")
        if entry.keys() - {"id", "name", "email_to", "cost_threshold_usd"}:
            raise ValueError("Subscription configuration contains unsupported fields")
        identifier = _text(entry.get("id"), "Subscription id")
        try:
            canonical_id = str(UUID(identifier))
        except ValueError:
            raise ValueError("Subscription id must be a UUID") from None
        if identifier.lower() != canonical_id:
            raise ValueError("Subscription id must be a hyphenated UUID")
        if canonical_id in seen:
            raise ValueError("Subscription ids must be unique")
        seen.add(canonical_id)
        if "email_to" in entry:
            recipient = _recipients(entry["email_to"], "Subscription email_to")
        elif default_recipients is not None:
            recipient = default_recipients
        else:
            recipient = _recipients(_text(os.environ.get("EMAIL_TO"), "email_to or EMAIL_TO"), "EMAIL_TO")
        name = _text(entry.get("name", canonical_id), "Subscription name")
        threshold = entry.get("cost_threshold_usd")
        if "cost_threshold_usd" in entry and (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not math.isfinite(threshold)
            or threshold < 0
        ):
            raise ValueError("Subscription cost_threshold_usd must be a finite nonnegative number")
        subscriptions.append(SubscriptionConfig(canonical_id, name, recipient, threshold))
    repositories = document.get("repositories", [])
    if not isinstance(repositories, list):
        raise ValueError("repositories must be an array of Azure DevOps URLs")
    for repository in repositories:
        repository_parts(repository)
    enabled = document.get("usage_enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("usage_enabled must be a boolean")
    return MonitorConfig(tuple(subscriptions), tuple(dict.fromkeys(repositories)), enabled)


def load_config() -> MonitorConfig:
    """Load inline JSON, a config file, legacy environment, or bundled defaults."""
    if "SCAN_CONFIG_JSON" in os.environ:
        try:
            document = json.loads(os.environ["SCAN_CONFIG_JSON"])
        except ValueError:
            raise ValueError("SCAN_CONFIG_JSON must contain valid JSON") from None
        return _parse_config(document)
    if "MONITOR_CONFIG_PATH" in os.environ:
        path = Path(_text(os.environ["MONITOR_CONFIG_PATH"], "MONITOR_CONFIG_PATH"))
    elif "SUBSCRIPTION_ID" in os.environ:
        identifier = _text(os.environ["SUBSCRIPTION_ID"], "SUBSCRIPTION_ID")
        recipient = _recipients(_text(os.environ.get("EMAIL_TO"), "EMAIL_TO"), "EMAIL_TO")
        return MonitorConfig((SubscriptionConfig(identifier, identifier, recipient),), (), False)
    else:
        path = Path(__file__).with_name("monitor-config.json")
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ValueError("Monitor configuration file could not be read as JSON") from None
    return _parse_config(document)
