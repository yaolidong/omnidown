"""Read the JSON-like object assigned to a known page variable without executing JS."""
import json
import re
from typing import Any, Iterator


# Quoted strings, JS data constructors, bare identifiers or the closing
# parenthesis of a constructor. Everything else is copied unchanged and left to
# the JSON parser, which rejects any remaining code.
_TOKEN = re.compile(
    r'"(?:[^"\\]|\\.)*"'
    r'|new\s+(?P<ctor>Set|Map|Date)\s*\((?P<empty>\s*\))?'
    r'|-?\b(?P<ident>[A-Za-z_$][\w$]*)\b'
    r'|[()]'
)
# Values a server renderer emits for data that JSON cannot express.
_NULL_IDENTS = frozenset({"undefined", "NaN", "Infinity"})
_STRING_OR_TRAILING_COMMA = re.compile(r'"(?:[^"\\]|\\.)*"|,(?=\s*[}\]])')


def js_literal_to_json(raw: str) -> str | None:
    """Rewrite a serialized JS object literal to JSON, or None if it holds code.

    Supports what page renderers emit for plain data: undefined, NaN, Infinity,
    trailing commas and `new Set([...])`, `new Map([...])`, `new Date(n)`.
    Sets and Maps become their array argument. Function calls, member access
    and other identifiers are refused, so page state is never executed.
    """
    out: list[str] = []
    ctor_depth = 0  # open `new X(` whose `)` must be dropped
    pos = 0
    for match in _TOKEN.finditer(raw):
        out.append(raw[pos:match.start()])
        pos = match.end()
        token = match.group()
        if token.startswith('"'):
            out.append(token)
        elif match.group("ctor"):
            if match.group("empty"):
                out.append("null" if match.group("ctor") == "Date" else "[]")
            else:
                ctor_depth += 1
        elif token == "(":
            return None
        elif token == ")":
            if not ctor_depth:
                return None
            ctor_depth -= 1
        elif match.group("ident") in _NULL_IDENTS:
            out.append("null")
        elif token in ("true", "false", "null"):
            out.append(token)
        else:
            return None
    out.append(raw[pos:])
    if ctor_depth:
        return None
    text = "".join(out)
    # Drop trailing commas outside strings; a comma before `]` in a title stays.
    return _STRING_OR_TRAILING_COMMA.sub(
        lambda match: match.group() if match.group().startswith('"') else "", text
    )


def decode_state(raw: str) -> dict[str, Any] | None:
    text = js_literal_to_json(raw)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def page_state(html: str, marker: str) -> dict[str, Any] | None:
    match = re.search(re.escape(marker) + r"\s*=\s*(?=\{)", html)
    if not match:
        return None
    start = match.end()
    depth = 0
    quoted = escaped = False
    for pos in range(start, len(html)):
        ch = html[pos]
        if quoted:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quoted = False
        elif ch == '"':
            quoted = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if not depth:
                return decode_state(html[start:pos + 1])
    return None


def detail_nodes(obj: Any, key: str = "", depth: int = 0) -> Iterator[tuple[str, dict[str, Any]]]:
    """Visit detail containers while keeping recommendation feeds out of selection."""
    if depth > 14:
        return
    if isinstance(obj, dict):
        yield key, obj
        for name, value in obj.items():
            if name.lower().startswith(("recommend", "related", "suggest", "feed")):
                continue
            if isinstance(value, (dict, list)):
                yield from detail_nodes(value, name, depth + 1)
    elif isinstance(obj, list):
        for value in obj:
            yield from detail_nodes(value, key, depth + 1)
