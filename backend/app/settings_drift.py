"""Which switches differ from their code default in this running API (Fable, 11 Dec 2026). Founder read only.

Found on 11 Dec: TCG_EBAY_MARKET_REFRESH_ENABLED (the Trawl sold-price job) is documented and coded as default
OFF, yet it was ON in production, and nobody could see that from the code or the plans. This read lists every
on/off or number setting whose value in this process differs from its default in the code, so a founder can
compare it with what the plans say.

Two kinds of setting are covered:
1. Fields of ``Settings`` built in ``Settings.from_env`` with a literal default: ``_boolean``,
   ``_failsafe_boolean``, ``_bounded_int``, ``_failsafe_int``, ``_failsafe_choice``.
2. Switches read straight from the environment elsewhere in ``backend/app``: ``os.getenv`` or
   ``os.environ.get`` of a ``TCG_*`` name (written out, or held in a module constant) whose name marks an
   on/off switch (``..._ENABLED``, ``..._ONLY``, ``..._APPLY``, ``..._SHADOW``, ``TCG_ONE_MARKET_PRICE``).
   Read as on when the value is 1, true, yes or on.

Never returned: any text value (URLs, ids, keys, tokens, secrets). Only on/off, whole numbers and the
named choices of ``_failsafe_choice`` are ever shown.
"""
from __future__ import annotations

import ast
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

APP = Path(__file__).resolve().parent
TRUE = {"1", "true", "yes", "on"}
SWITCH_NAME = re.compile(r"^TCG_[A-Z0-9_]*(?:_ENABLED|_ONLY|_APPLY|_SHADOW)$|^TCG_ONE_MARKET_PRICE$")
SETTINGS_READERS = {"_boolean": "bool", "_failsafe_boolean": "bool", "_bounded_int": "int",
                    "_failsafe_int": "int", "_failsafe_choice": "choice"}


def _literal(node: ast.AST | None) -> Any:
    try:
        return ast.literal_eval(node) if node is not None else None
    except ValueError:
        return None


@lru_cache(maxsize=1)
def settings_defaults() -> tuple[dict[str, Any], ...]:
    """(field, env name, kind, default) for every Settings field read with a literal default."""
    tree = ast.parse((APP / "settings.py").read_text(encoding="utf-8"))
    rows = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "from_env"):
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            for keyword in call.keywords:
                value = keyword.value
                if (keyword.arg and isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                        and value.func.id in SETTINGS_READERS and len(value.args) >= 2):
                    name, default = _literal(value.args[0]), _literal(value.args[1])
                    if isinstance(name, str) and default is not None:
                        rows.append({"field": keyword.arg, "env": name, "kind": SETTINGS_READERS[value.func.id],
                                     "default": default})
    return tuple(sorted(rows, key=lambda row: row["env"]))


def _env_name(node: ast.AST, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


@lru_cache(maxsize=1)
def direct_switches() -> tuple[dict[str, Any], ...]:
    """(env name, default on?, where) for on/off switches read straight from the environment."""
    found: dict[str, dict[str, Any]] = {}
    for path in sorted(APP.glob("*.py")):
        if path.name in {"settings.py", "settings_drift.py"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = {target.id: node.value.value for node in tree.body if isinstance(node, ast.Assign)
                     and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
                     for target in node.targets if isinstance(target, ast.Name)}
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.args):
                continue
            func = call.func
            is_getenv = isinstance(func.value, ast.Name) and func.value.id == "os" and func.attr == "getenv"
            is_environ_get = (func.attr == "get" and isinstance(func.value, ast.Attribute)
                              and func.value.attr == "environ")
            if not (is_getenv or is_environ_get):
                continue
            name = _env_name(call.args[0], constants)
            if not name or not SWITCH_NAME.match(name):
                continue
            default = _literal(call.args[1]) if len(call.args) > 1 else None
            on = str(default).strip().casefold() in TRUE if default is not None else False
            found.setdefault(name, {"env": name, "kind": "bool", "default": on, "where": path.name})
    return tuple(sorted(found.values(), key=lambda row: row["env"]))


def _shown(kind: str, value: Any) -> Any:
    if kind == "bool":
        return bool(value)
    if kind == "int" and isinstance(value, int) and not isinstance(value, bool):
        return value
    if kind == "choice" and isinstance(value, str) and len(value) <= 40:
        return value
    return None                                    # anything else is never shown


def drift(settings: Any, environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Every covered switch whose live value differs from its code default, and how many were checked."""
    environ = os.environ if environ is None else environ
    differences, checked = [], 0
    for row in settings_defaults():
        if not hasattr(settings, row["field"]):
            continue
        live, default = _shown(row["kind"], getattr(settings, row["field"])), _shown(row["kind"], row["default"])
        if live is None or default is None:
            continue
        checked += 1
        if live != default:
            differences.append({"env": row["env"], "field": row["field"], "kind": row["kind"],
                                "default": default, "live": live, "source": "settings.py"})
    for row in direct_switches():
        checked += 1
        raw = environ.get(row["env"])
        live = row["default"] if raw is None or not str(raw).strip() else str(raw).strip().casefold() in TRUE
        if live != row["default"]:
            differences.append({"env": row["env"], "field": None, "kind": "bool", "default": row["default"],
                                "live": live, "source": row["where"]})
    return {"checked": checked, "differences": sorted(differences, key=lambda row: row["env"])}


# --- Founder route ---------------------------------------------------------------------------------------------

from fastapi import APIRouter, Depends  # noqa: E402

from .access_control import require_platform_admin_request  # noqa: E402

router = APIRouter(prefix="/api/v1/founder/settings-drift", tags=["settings-drift"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("")
async def settings_drift_list() -> dict[str, Any]:
    """On/off and number settings whose value in this API process differs from the code default."""
    from .settings import get_settings  # noqa: PLC0415
    return drift(get_settings())
