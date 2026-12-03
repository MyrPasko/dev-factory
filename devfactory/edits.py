"""Validate a complete text edit batch against the candidate index before changing it."""

import re
from pathlib import PurePosixPath

from .contracts import Delete, Edit


class InvalidBatch(ValueError):
    reason = "invalid_edit_batch"

    def __init__(self, path, reason):
        self.path = path
        super().__init__(f"{path}: {reason}")


class InvalidPath(InvalidBatch):
    reason = "operation_failed"


def validate_batch(root, records, index):
    seen = set()
    operations = []
    for raw in records:
        edit = (Delete if raw.get("op") == "delete" else Edit).model_validate(raw)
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
