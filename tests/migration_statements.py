"""Split a migration file into statements the way the production migration gate runs it.

The gate executes a file statement by statement with no implicit transaction
(4 Dec 2026: "LOCK TABLE can only be used in transaction blocks ... At
statement: 0"). Sending the whole file in one simple-query call, as the test
databases did, runs it inside one implicit transaction and hides that class
of failure. Tests use ``statements`` and ``apply_like_the_gate`` instead.

The splitter understands -- and /* */ comments, '...' strings (with ''), "..."
identifiers and $tag$ ... $tag$ bodies; a ';' inside any of them does not end
a statement.
"""
from __future__ import annotations

import re

_DOLLAR = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$")


def statements(sql: str) -> list[str]:
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            end = n if end < 0 else end
            buf.append(sql[i:end])
            i = end
            continue
        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            end = n if end < 0 else end + 2
            buf.append(sql[i:end])
            i = end
            continue
        if ch in ("'", '"'):
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            buf.append(sql[i:j + 1])
            i = j + 1
            continue
        if ch == "$":
            m = _DOLLAR.match(sql, i)
            if m:
                tag = m.group(0)
                end = sql.find(tag, m.end())
                end = n if end < 0 else end + len(tag)
                buf.append(sql[i:end])
                i = end
                continue
        if ch == ";":
            text = "".join(buf).strip()
            if _has_code(text):
                out.append(text)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    text = "".join(buf).strip()
    if _has_code(text):
        out.append(text)
    return out


def _has_code(text: str) -> bool:
    stripped = re.sub(r"--[^\n]*", "", text)
    stripped = re.sub(r"/\*.*?\*/", "", stripped, flags=re.S)
    return bool(stripped.strip())


def _first_words(statement: str) -> str:
    code = re.sub(r"--[^\n]*", "", statement)
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    return " ".join(code.split()).lower()


def needs_transaction_block(statement: str) -> bool:
    """Statements PostgreSQL refuses outside an explicit transaction block (an error, so the gate stops).

    SET LOCAL outside a block only warns and has no effect, so it is not counted.
    """
    return _first_words(statement).startswith("lock ")


def opens(statement: str) -> bool:
    return _first_words(statement) in {"begin", "begin transaction", "start transaction", "begin work"}


def closes(statement: str) -> bool:
    return _first_words(statement) in {"commit", "end", "rollback", "commit transaction", "commit work"}


async def apply_like_the_gate(connection, sql: str) -> None:
    """Run each statement on its own, outside any implicit transaction (autocommit)."""
    for statement in statements(sql):
        await connection.execute(statement)
