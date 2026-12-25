"""Account-argument schema injection and call-time account resolution."""

from __future__ import annotations

import copy
from typing import Any

from mcp_plugin_sdk import Tool


class AccountCallError(Exception):
    """A structured missing/unknown account failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def account_argument_name(schema: dict[str, Any]) -> str:
    """Return the injected argument name without clobbering plugin arguments."""
    properties = schema.get("properties")
    props = properties if isinstance(properties, dict) else {}
    if "account" not in props:
        return "account"
    candidate = "mcp_account"
    suffix = 2
    while candidate in props:
        candidate = f"mcp_account_{suffix}"
        suffix += 1
    return candidate


def _account_lines(accounts: list[dict[str, Any]]) -> str:
    lines = ["", "", "Accounts:"]
    for account in accounts:
        account_id = str(account.get("id") or account.get("account_id") or "default")
        label = str(account.get("label") or account_id)
        note = str(account.get("note") or "")
        suffix = f" — {note}" if note else ""
        lines.append(f"- {account_id}: {label}{suffix}")
    return "\n".join(lines)


def inject_account_tool(
    tool: Tool,
    accounts: list[dict[str, Any]],
) -> Tool:
    """Return a copy of ``tool`` with the core account argument injected."""
    if not accounts:
        accounts = [{"id": "default", "label": "Default", "note": ""}]
    schema = copy.deepcopy(tool.input_schema)
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        properties = {}
        schema["properties"] = properties
    arg_name = account_argument_name(schema)
    account_ids = [
        str(a.get("id") or a.get("account_id") or "default") for a in accounts
    ]
    description = (
        "Account id for this call. Valid ids: "
        + ", ".join(account_ids)
        + (" (required)." if len(accounts) > 1 else " (optional, defaults to the only account).")
    )
    properties[arg_name] = {
        "type": "string",
        "description": description,
        "enum": account_ids,
    }
    if len(accounts) > 1:
        required = schema.get("required")
        if not isinstance(required, list):
            required = []
            schema["required"] = required
        if arg_name not in required:
            required.append(arg_name)
    else:
        required = schema.get("required")
        if isinstance(required, list) and arg_name in required:
            required.remove(arg_name)
    text = tool.description or ""
    if len(accounts) > 1:
        text = text + _account_lines(accounts)
    return Tool(name=tool.name, description=text, input_schema=schema)


def resolve_account_and_arguments(
    tool_name: str,
    schema: dict[str, Any],
    arguments: Any,
    accounts: list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    """Choose the account, strip the injected argument, return clean arguments."""
    if not isinstance(arguments, dict):
        raise AccountCallError(
            "invalid_arguments", f"Invalid arguments for tool '{tool_name}'."
        )
    if not accounts:
        accounts = [{"id": "default", "label": "Default", "note": ""}]
    valid_ids = [
        str(a.get("id") or a.get("account_id") or "default") for a in accounts
    ]
    arg_name = account_argument_name(schema)
    raw = arguments.get(arg_name)
    cleaned = dict(arguments)
    if arg_name in cleaned:
        cleaned.pop(arg_name, None)
    if len(accounts) == 1:
        if raw is None:
            return cleaned, valid_ids[0]
        if not isinstance(raw, str) or raw not in valid_ids:
            raise AccountCallError(
                "unknown_account",
                f"Unknown account {raw!r} for tool '{tool_name}'. "
                f"Valid account ids: {', '.join(valid_ids)}.",
            )
        return cleaned, raw
    if raw is None:
        raise AccountCallError(
            "account_required",
            f"Tool '{tool_name}' requires an account argument. "
            f"Valid account ids: {', '.join(valid_ids)}.",
        )
    if not isinstance(raw, str) or raw not in valid_ids:
        raise AccountCallError(
            "unknown_account",
            f"Unknown account {raw!r} for tool '{tool_name}'. "
            f"Valid account ids: {', '.join(valid_ids)}.",
        )
    return cleaned, raw


__all__ = [
    "AccountCallError",
    "account_argument_name",
    "inject_account_tool",
    "resolve_account_and_arguments",
]
