"""Validate a complete text edit batch against the candidate index before changing it."""

from bisect import bisect_left
import json
import re
from pathlib import PurePosixPath

from pydantic import TypeAdapter

from .contracts import AddLocaleKeys, Delete, Edit


FILE_EDIT = TypeAdapter(Edit | Delete | AddLocaleKeys)
JSON_SPACE = re.compile(r"[ \t\r\n]*")


class InvalidBatch(ValueError):
    reason = "invalid_edit_batch"

    def __init__(self, path, reason):
        self.path = path
        super().__init__(f"{path}: {reason}")


class InvalidPath(InvalidBatch):
    reason = "operation_failed"


def locale_replacement(path, entries):
    def unique_pairs(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("the locale has duplicate keys")
        return values

    try:
        text = path.read_bytes().decode("utf-8")
        current = json.loads(text, object_pairs_hook=unique_pairs)
        if not isinstance(current, dict) or any(not isinstance(value, str) for value in current.values()):
            raise ValueError("expected a flat locale object with string values")
        keys = list(current)
        if keys != sorted(keys):
            raise ValueError("existing locale keys are out of alphabetical order")
        values = {entry.key: entry.value for entry in entries}
        if len(values) != len(entries):
            raise ValueError("new locale keys must be unique")
        if overlap := values.keys() & current.keys():
            raise ValueError("locale keys already exist: " + ", ".join(sorted(overlap)))
    except (OSError, ValueError) as exc:
        raise InvalidBatch("public/locales/en-US.json", str(exc)) from exc

    decoder = json.JSONDecoder()
    after_open = JSON_SPACE.match(text).end() + 1
    cursor = JSON_SPACE.match(text, after_open).end()
    members = []
    for key in keys:
        start = cursor
        _, colon = decoder.raw_decode(text, cursor)
        value_start = JSON_SPACE.match(text, JSON_SPACE.match(text, colon).end() + 1).end()
        _, end = decoder.raw_decode(text, value_start)
        members.append((start, end))
        cursor = JSON_SPACE.match(text, JSON_SPACE.match(text, end).end() + 1).end()

    leading = text[after_open:members[0][0]] if members else text[after_open:cursor]
    if not members:
        prefix = ("\r\n  " if "\r\n" in leading else "\n  ") if "\n" in leading else leading
        items = [json.dumps(key) + ": " + json.dumps(values[key]) for key in sorted(values)]
        return text[:after_open] + prefix + ("," + prefix).join(items) + text[after_open:]

    separator = text[members[0][1]:members[1][0]] if len(members) > 1 else "," + leading
    insertions = {}
    for key in sorted(values):
        position = bisect_left(keys, key)
        insertions.setdefault(position, []).append(json.dumps(key) + ": " + json.dumps(values[key]))
    pieces, start = [], 0
    for position, items in insertions.items():
        offset = members[-1][1] if position == len(members) else members[position][0]
        addition = separator.join(items)
        pieces.extend((text[start:offset], separator + addition if position == len(members) else addition + separator))
        start = offset
    return "".join(pieces) + text[start:]


def validate_batch(root, records, index):
    seen = set()
    operations = []
    for raw in records:
        edit = FILE_EDIT.validate_python(raw)
        name = edit.path
        relative = PurePosixPath(name)
        dest = root / relative
        if (not relative.parts or relative.is_absolute() or str(relative) != name
                or any(part in ("..", ".git") for part in name.casefold().split("/"))
                or "\\" in name or "\0" in name or dest.resolve() != dest or dest.is_symlink()):
            raise InvalidPath(name, "expected an exact repository-relative path")
        if name in seen or dest.is_dir() or any(p.is_file() for p in dest.parents if p != root):
            raise InvalidBatch(name, "duplicate path or file/directory conflict")
        seen.add(name)
        mode = index.get(name)
        if mode and mode not in ("100644", "100755"):
            raise InvalidBatch(name, "expected a regular file")
        if isinstance(edit, Delete):
            if not mode:
                raise InvalidBatch(name, "deletion requires an exact tracked file")
        elif isinstance(edit, AddLocaleKeys):
            if not mode:
                raise InvalidBatch(name, "locale additions require the existing tracked file")
            edit = Edit(path=name, content=locale_replacement(dest, edit.entries))
        else:
            content = edit.content.strip()
            if (re.fullmatch(r"__[A-Z][A-Z0-9_]*__", content) or content == "devfactory:delete-tracked-file"
                    or mode and dest.stat().st_size and not content):
                raise InvalidBatch(name, "whole-file placeholder or empty replacement")
        operations.append((dest, edit))
    for dest, edit in operations:
        if any(str(parent) in seen for parent in PurePosixPath(edit.path).parents):
            raise InvalidBatch(edit.path, "conflicting paths in the same batch")
    return operations
