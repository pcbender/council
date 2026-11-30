"""Evaluation dataset, deterministic validators, and clean-room harness for Council."""
from __future__ import annotations


def all_arg_values(argv: list[str] | None, flag: str) -> list[str]:
    values = []
    for idx, token in enumerate(argv or []):
        if token == flag and idx + 1 < len(argv):
            values.append(str(argv[idx + 1]))
        elif isinstance(token, str) and token.startswith(flag + "="):
            values.append(token.split("=", 1)[1])
    return values


def dispatch_timeout_is_adequate(argv: list[str] | None, member: str | None = None) -> bool:
    minimum = 900 if member == "gemini" or "gemini" in all_arg_values(argv, "--member") else 300
    values = all_arg_values(argv, "--timeout")
    if not values and "--timeout" in (argv or []):
        return False
    try:
        return all(int(value) >= minimum for value in values)
    except ValueError:
        return False
