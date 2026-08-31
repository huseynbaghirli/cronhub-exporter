"""Minimal-diff edits to a JSON file.

The pipeline writes `short_id` and `$schema` back into job files that people
wrote and will keep editing. Round-tripping through `json.dumps` would work,
but it would also reflow every file it touches - blank lines gone, key order
changed - turning a one-line bot commit into a whole-file diff nobody can
review.

So the edit is textual, then verified semantically: the result must parse and
must equal the expected object. If it does not, the edit is thrown away and
the file is rewritten canonically instead. A mangled file is never possible;
the worst case is an ugly diff.
"""

from __future__ import annotations

import json
import re
from typing import Any


def _scalar(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _detect_indent(text: str) -> str:
    for line in text.splitlines()[1:]:
        stripped = line.lstrip()
        if stripped and stripped != "}":
            indent = line[: len(line) - len(stripped)]
            if indent:
                return indent
            break
    return "  "


_VALUE = r'"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|true|false|null'


def _replace_existing(text: str, key: str, value: Any) -> str | None:
    pattern = re.compile(
        r'^(?P<indent>[ \t]*)(?P<key>' + re.escape(json.dumps(key)) + r')'
        r'(?P<sep>[ \t]*:[ \t]*)(?P<value>' + _VALUE + r')',
        re.MULTILINE,
    )
    matches = list(pattern.finditer(text))
    if not matches:
        return None
    # A top-level key sits at the shallowest indentation; anything deeper is
    # inside a nested object and must not be touched.
    best = min(matches, key=lambda m: len(m.group("indent")))
    return (
        text[: best.start("value")] + _scalar(value) + text[best.end("value") :]
    )


def _insert(text: str, key: str, value: Any, after: str | None) -> str | None:
    indent = _detect_indent(text)
    entry = f"{indent}{json.dumps(key)}: {_scalar(value)}"

    if after:
        anchor = re.compile(
            r'^(?P<indent>[ \t]*)' + re.escape(json.dumps(after))
            + r'[ \t]*:[ \t]*(?:' + _VALUE + r')[ \t]*(?P<comma>,?)[ \t]*$',
            re.MULTILINE,
        )
        m = anchor.search(text)
        if m:
            line_end = m.end()
            if m.group("comma"):
                return text[:line_end] + "\n" + entry + "," + text[line_end:]
            # the anchor was the last entry, so it now needs a comma
            return text[: m.end("comma")] + ",\n" + entry + text[line_end:]

    brace = text.find("{")
    if brace == -1:
        return None
    rest = text[brace + 1 :]
    if rest.strip().startswith("}"):
        # an empty object: no trailing comma wanted
        return text[: brace + 1] + "\n" + entry + "\n" + rest.lstrip("\n")
    return text[: brace + 1] + "\n" + entry + "," + rest


def set_field(text: str, key: str, value: Any, after: str | None = None) -> str:
    """Sets a top-level key, preserving the file's formatting where it can.

    `after` names the key the new entry should follow when it has to be
    inserted, so generated keys land somewhere a human would have put them.
    """
    original = json.loads(text)
    if not isinstance(original, dict):
        raise ValueError("job file must contain a JSON object")

    expected = dict(original)
    expected[key] = value
    if original.get(key) == value and key in original:
        return text

    candidate = _replace_existing(text, key, value)
    if candidate is None:
        candidate = _insert(text, key, value, after)

    if candidate is not None:
        try:
            if json.loads(candidate) == expected:
                return candidate
        except json.JSONDecodeError:
            pass

    # The textual edit did not produce what it promised - fall back to a
    # canonical rewrite rather than writing something unverified.
    ordered: dict[str, Any] = {}
    for k in original:
        ordered[k] = expected[k]
    if key not in ordered:
        ordered[key] = value
    return json.dumps(ordered, indent=2, ensure_ascii=False) + "\n"
