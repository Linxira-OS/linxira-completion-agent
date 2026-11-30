from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any


class CompletionError(RuntimeError):
    pass


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CompletionError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _document(raw: bytes, description: str) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_strict_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CompletionError(f"invalid {description}: {exc}") from exc
    if not isinstance(value, dict):
        raise CompletionError(f"{description} must be a JSON object")
    return value


def _ids(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise CompletionError(f"{field} must be a string array")
    if len(value) != len(set(value)):
        raise CompletionError(f"{field} contains duplicate IDs")
    return value


@dataclass(frozen=True)
class CompletionItem:
    id: str
    kind: str
    name: str
    description: str
    provider: str
    source: str
    source_name: str
    source_trust: str
    size_mib: int
    packages: tuple[str, ...]
    license_id: str
    requires_acceptance: bool
    repository_change: str
    executable: bool
    sensitive: bool
    reason: str


@dataclass(frozen=True)
class CompletionPlan:
    catalog: dict[str, Any]
    receipt: dict[str, Any]
    catalog_sha256: str
    receipt_sha256: str
    items: tuple[CompletionItem, ...]


def _localized(value: Any, locale: str) -> str:
    if not isinstance(value, dict):
        return ""
    selected = value.get(locale) or value.get("en")
    return selected if isinstance(selected, str) else ""


def load_completion_plan(catalog_path: Path, receipt_path: Path, *, locale: str = "en") -> CompletionPlan:
    if catalog_path.is_symlink() or receipt_path.is_symlink():
        raise CompletionError("catalog and installer receipt must not be symlinks")
    try:
        catalog_raw = catalog_path.read_bytes()
        receipt_raw = receipt_path.read_bytes()
    except OSError as exc:
        raise CompletionError(str(exc)) from exc
    catalog = _document(catalog_raw, "Catalog v3")
    receipt = _document(receipt_raw, "installer selection receipt")
    catalog_digest = hashlib.sha256(catalog_raw).hexdigest()
    receipt_digest = hashlib.sha256(receipt_raw).hexdigest()

    if catalog.get("catalogVersion") != 3:
        raise CompletionError("Completion Agent requires Catalog v3")
    if receipt.get("schemaVersion") != "org.linxira.installer.selection-receipt.v1":
        raise CompletionError("unsupported installer selection receipt")
    if receipt.get("catalogSha256") != catalog_digest:
        raise CompletionError("catalog changed after the installer selection was recorded")
    selected = _ids(receipt.get("selectedLeafIds"), "selectedLeafIds")
    selected_bundles = _ids(receipt.get("selectedBundleIds"), "selectedBundleIds")
    pending = _ids(receipt.get("pendingItems"), "pendingItems")
    satisfied = _ids(receipt.get("satisfiedItems"), "satisfiedItems")
    installed = _ids(receipt.get("installedItems"), "installedItems")
    deferred = _ids(receipt.get("deferredItems"), "deferredItems")
    if not set(pending).issubset(selected):
        raise CompletionError("pendingItems must be a subset of selectedLeafIds")
    if set(satisfied) | set(pending) != set(selected) or set(satisfied) & set(pending):
        raise CompletionError("installer receipt must classify every selected item exactly once")
    if installed != satisfied or deferred != pending:
        raise CompletionError("installer installed and deferred classifications disagree")
    statuses = receipt.get("itemStatuses")
    satisfied_set = set(satisfied)
    expected_statuses = [
        {
            "id": leaf_id,
            "status": "installed" if leaf_id in satisfied_set else "explicitly-deferred",
        }
        for leaf_id in selected
    ]
    if statuses != expected_statuses:
        raise CompletionError("installer item statuses are inconsistent")
    selection = receipt.get("selectionDocument")
    if (
        receipt.get("status") != "installed"
        or not isinstance(selection, dict)
        or selection.get("schemaVersion") != "org.linxira.component-selection.v1"
        or selection.get("catalogSha256") != receipt.get("catalogSha256")
        or selection.get("catalogRelease") != receipt.get("catalogRelease")
        or selection.get("selectedLeafIds") != selected
        or selection.get("selectedBundleIds") != selected_bundles
    ):
        raise CompletionError("installer receipt provenance is missing or inconsistent")

    sources = {
        item["id"]: item for item in catalog.get("sources", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    leaves: dict[str, dict[str, Any]] = {}
    for collection, expected_kind in (
        ("applications", "application"),
        ("components", "component"),
        ("desktops", "desktop"),
        ("operations", "operation"),
        ("systemTools", "systemTool"),
    ):
        for item in catalog.get(collection, []):
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                if item.get("kind", expected_kind) != expected_kind:
                    raise CompletionError(f"invalid {collection} leaf kind: {item['id']}")
                if item["id"] in leaves:
                    raise CompletionError(f"duplicate catalog leaf ID: {item['id']}")
                leaves[item["id"]] = item

    items: list[CompletionItem] = []

    def required_operations(leaf_id: str, visiting: frozenset[str] = frozenset()) -> set[str]:
        if leaf_id in visiting:
            raise CompletionError(f"catalog requires cycle at {leaf_id}")
        leaf = leaves.get(leaf_id, {})
        operations: set[str] = set()
        for dependency_id in leaf.get("requires", []):
            if not isinstance(dependency_id, str):
                continue
            dependency = leaves.get(dependency_id)
            if not isinstance(dependency, dict):
                continue
            if dependency.get("kind") == "operation":
                operations.add(dependency_id)
            else:
                operations.update(
                    required_operations(dependency_id, visiting | {leaf_id})
                )
        return operations

    for leaf_id in pending:
        leaf = leaves.get(leaf_id)
        if leaf is None:
            raise CompletionError(f"pending item is not a Catalog v3 leaf: {leaf_id}")
        source_id = leaf.get("source")
        kind = leaf.get("kind") if isinstance(leaf.get("kind"), str) else "unknown"
        source = sources.get(source_id, {})
        provider = leaf.get("provider") if isinstance(leaf.get("provider"), str) else "unknown"
        license_info = leaf.get("license") if isinstance(leaf.get("license"), dict) else {}
        availability = leaf.get("availability") if isinstance(leaf.get("availability"), dict) else {}
        artifact = leaf.get("artifact") if isinstance(leaf.get("artifact"), dict) else {}
        review = leaf.get("review") if isinstance(leaf.get("review"), dict) else {}
        operation_dependencies = required_operations(leaf_id)
        requires_acceptance = license_info.get("requiresAcceptance") is True
        user_opt_in = source.get("userOptInRequired") is True
        offline_policy = availability.get("offlinePolicy", "included")
        installable = (
            kind in {"application", "component"} and provider == "pacman" and source_id == "arch"
            and availability.get("status") == "available"
            and availability.get("channel") == "default"
            and "x86_64" in availability.get("architectures", [])
            and review.get("status") == "reviewed"
            and requires_acceptance is False
            and not operation_dependencies
        )
        installer_eligible = installable and offline_policy == "included"
        completion_eligible = installable and offline_policy in {
            "online-only",
            "defer-with-consent",
        }
        if installer_eligible or kind == "desktop":
            raise CompletionError(
                "installer deferred an item that must be handled before first boot: " + leaf_id
            )
        repository_change = "None"
        if leaf_id == "steam":
            repository_change = "Enable Arch multilib"
        elif user_opt_in:
            repository_change = f"Enable {source_id} (provider not implemented)"
        if completion_eligible:
            reason = "Installs from the official Arch repository after first boot"
        elif operation_dependencies:
            reason = "Deferred until the required reviewed system operation is implemented"
        elif kind in {"component", "operation"} and provider == "pacman" and source_id == "arch":
            reason = "Deferred until the required provider and review contract is implemented"
        elif kind == "desktop":
            reason = "Desktop environments are selected and installed only by the installer"
        else:
            reason = (
                availability.get("reason") if isinstance(availability.get("reason"), str)
                else "The required provider or review contract is not implemented"
            )
        items.append(CompletionItem(
            id=leaf_id,
            kind=kind,
            name=_localized(leaf.get("name"), locale) or leaf_id,
            description=_localized(leaf.get("description"), locale),
            provider=provider,
            source=str(source_id or "unknown"),
            source_name=_localized(source.get("name"), locale) or str(source_id or "unknown"),
            source_trust=str(source.get("trust", "unknown")),
            size_mib=leaf.get("sizeMiB") if isinstance(leaf.get("sizeMiB"), int) else 0,
            packages=tuple(
                package for package in artifact.get("ids", [])
                if isinstance(package, str) and package
            ),
            license_id=str(license_info.get("spdx", "unknown")),
            requires_acceptance=requires_acceptance,
            repository_change=repository_change,
            executable=completion_eligible,
            sensitive=requires_acceptance or user_opt_in or provider != "pacman" or leaf_id == "steam",
            reason=reason,
        ))
    return CompletionPlan(catalog, receipt, catalog_digest, receipt_digest, tuple(items))
