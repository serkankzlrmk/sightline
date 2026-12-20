"""Copy each tool's docstring ``Args:`` lines into its JSON-schema parameter descriptions.

FastMCP builds a tool's input schema from the function signature, but it does not
read the docstring, so without this every parameter reached clients (and directory
scorers such as Glama's TDQS) with no description. Apply it under ``@app.tool``::

    @app.tool(description=...)
    @describe_params
    def search_evidence(ctx: Context, query: str, limit: int = 5) -> str:
        \"\"\"Args:
        query: keywords or a question.
        limit: 1-10 passages (default 5).
        \"\"\"

Names, types and defaults are unchanged, so the schema stays backward compatible.
A line such as ``date_from / date_to: ...`` describes both parameters.
"""

from __future__ import annotations

import inspect
import re
from typing import Annotated

from pydantic import Field

_ENTRY_RE = re.compile(r"^(?P<names>[a-z_][a-z0-9_]*(?:\s*/\s*[a-z_][a-z0-9_]*)*)\s*:\s*(?P<text>.*)$")


def parse_args_section(doc: str | None) -> dict[str, str]:
    """Return {param: description} from a Google-style ``Args:`` block."""
    if not doc or "Args:" not in doc:
        return {}
    body = doc.split("Args:", 1)[1]
    found: dict[str, str] = {}
    current: list[str] = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _ENTRY_RE.match(line)
        if match:
            current = [n.strip() for n in match.group("names").split("/")]
            for name in current:
                found[name] = match.group("text").strip()
        elif current:  # continuation line
            for name in current:
                found[name] = f"{found[name]} {line}".strip()
    return found


def describe_params(fn):
    """Attach docstring parameter descriptions to ``fn``'s signature for FastMCP."""
    descriptions = parse_args_section(fn.__doc__)
    if not descriptions:
        return fn
    sig = inspect.signature(fn, eval_str=True)
    params = []
    for param in sig.parameters.values():
        text = descriptions.get(param.name)
        if text and param.annotation is not inspect.Parameter.empty:
            param = param.replace(annotation=Annotated[param.annotation, Field(description=text)])
        params.append(param)
    fn.__signature__ = sig.replace(parameters=params)
    return fn
