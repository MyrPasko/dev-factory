"""Canonicalize Jira REST values for jira-source-snapshot/1."""

import hashlib
import re

import rfc8785


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def utf16(value):
    return value.encode("utf-16-be")


def normalize(value):
    if isinstance(value, dict):
        if value.get("type") == "doc":
            return numbers(value)
        return {key: normalize(item) for key, item in value.items() if key not in ("self", "avatarUrls")}
    if isinstance(value, list):
        items = [normalize(item) for item in value]
        if items and all(isinstance(item, dict) and isinstance(item.get("id"), str) for item in items):
            numeric = all(re.fullmatch(r"[0-9]+", item["id"]) for item in items)

            def order(item):
                # Using length and lexical order avoids a decimal-to-int limit on Jira IDs.
                digits = item["id"].lstrip("0") if numeric else ""
                return len(digits), digits, utf16(item["id"]), utf16(rfc8785.dumps(item).decode())

            return sorted(items, key=order)
        return items
    return numbers(value)


def numbers(value):
    if isinstance(value, dict):
        return {key: numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [numbers(item) for item in value]
    return float(value) if type(value) is int else value


def json_digest(value):
    return sha256(canonical_bytes(value))


def canonical_bytes(value):
    return rfc8785.dumps(normalize(value))


def documents(story, epic, comments, selection):
    key, fields = story["key"], story["fields"]
    values = {
        f"{key}/identity": {"id": story["id"], "key": key},
        f"{key}/epic": {"key": epic["key"] if epic else None},
    }
    values.update({f"{key}/field/{name}": fields.get(name) for name in selection["fields"]})
    if epic:
        values.update({f"{epic['key']}/field/{name}": epic["fields"].get(name) for name in selection["epic_fields"]})
    values.update({f"{key}/comment/{item['id']}": {
        "id": item["id"], "author": item["author"]["accountId"], "body": item["body"],
    } for item in comments})
    return {name: canonical_bytes(value) for name, value in values.items()}


def projection(key, material, attachments):
    digests = {name: sha256(contents) for name, contents in material.items()}
    digests.update({f"{key}/attachment/{name}": sha256(contents) for name, contents in attachments.items()})
    sources = [{"id": name, "digest": digests[name]} for name in sorted(digests, key=utf16)]
    return sources, json_digest(sources)


def project(story, epic, comments, attachments, selection):
    return projection(story["key"], documents(story, epic, comments, selection), attachments)
