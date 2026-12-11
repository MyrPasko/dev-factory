"""Read and validate a current Purifier publication without writing to Jira."""

import base64
import json
import os
import re
from collections import defaultdict
from urllib.error import HTTPError
from urllib.parse import quote

import yaml
from pydantic import ValidationError

from . import jira_snapshot, purifier_wire as wire
from .contracts import digest
from .requirements_sources import _StrictYAML, story_figma_targets
from .services import JiraCloud, JiraTransport


class PublicationError(ValueError):
    def __init__(
        self, reason, detail, *, next_action="Verify the Jira publication or ask Purifier to publish a corrected revision."
    ):
        self.reason, self.detail, self.next_action = reason, detail, next_action
        super().__init__(detail)

    def diagnostic(self):
        return {"reason": self.reason, "detail": self.detail, "next_action": self.next_action}


def require(condition, detail, reason="invalid_publication"):
    if not condition:
        raise PublicationError(reason, detail)


class WireYAML(_StrictYAML):
    # YAML 1.2 core booleans. Dates are strings in the wire contract.
    yaml_implicit_resolvers = {
        key: [(tag, pattern) for tag, pattern in rules if tag not in
              ("tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp")]
        for key, rules in _StrictYAML.yaml_implicit_resolvers.items()
    }


WireYAML.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), "tTfF")



def utc_order(value):
    # The wire timestamp permits arbitrary fractional precision.
    return value[:19], value[20:-1].rstrip("0")


def unique_json(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate JSON field")
    return values


def validate(model, value):
    try:
        return model.model_validate(value).model_dump(exclude_unset=True)
    except ValidationError as exc:
        locations = [".".join(map(str, error["loc"])) for error in exc.errors()[:5]]
        raise PublicationError("invalid_publication",
                               f"{model.__name__} has invalid fields: {', '.join(locations)}") from None


def load_attachment(model, contents):
    try:
        value = yaml.load(contents.decode(), Loader=WireYAML)
    except (ValueError, TypeError, RecursionError, yaml.YAMLError):
        raise PublicationError("invalid_publication", f"{model.__name__} is not valid YAML") from None
    return validate(model, value)


def code_blocks(node):
    if node["type"] == "codeBlock":
        yield "".join(part["text"] for part in node.get("content", []))
    else:
        for child in node.get("content", []):
            yield from code_blocks(child)


class JiraHandoff:
    def __init__(self, transport, publishers, *, criteria_field="description"):
        require(isinstance(publishers, list) and publishers and
                all(isinstance(item, str) and item for item in publishers),
                "Configure trusted Jira publisher account IDs", "publication_unverifiable")
        self.transport, self.publishers = transport, set(publishers)
        self.criteria_field = criteria_field

    @classmethod
    def from_profile(cls, profile, transport=None):
        config = profile["jira_handoff"]
        if transport is None:
            variable = "DEV_FACTORY_JIRA_AUTHORIZATION"
            authorization = os.environ.get(variable)
            require(authorization, f"Set the Jira authorization environment variable {variable}",
                    "publication_unverifiable")
            transport = JiraTransport(config["origin"], authorization)
        return cls(transport, config.get("trusted_publishers"), criteria_field=config.get("criteria_field", "description"))

    def get(self, path):
        return self.transport("GET", path, None)

    def issue(self, key, fields):
        return self.get(JiraCloud._path(key) + "?fields=" + quote(",".join(sorted(set(fields)))))

    def comments(self, key):
        path = JiraCloud._path(key) + "/comment"
        comments, ids, total = [], set(), None
        while total is None or len(comments) < total:
            page = self.get(f"{path}?startAt={len(comments)}&maxResults=100")
            if total is None:
                total = page["total"]
            rows = page["comments"]
            require(type(total) is int and total >= 0 and page["total"] == total
                    and page["startAt"] == len(comments) and isinstance(rows, list)
                    and (rows or len(comments) == total) and len(comments) + len(rows) <= total,
                    f"Incomplete Jira comments for {key}", "publication_unverifiable")
            for row in rows:
                require(isinstance(row["id"], str) and row["id"] not in ids
                        and isinstance(row["author"]["accountId"], str) and isinstance(row["body"], dict)
                        and row["body"]["type"] == "doc",
                        f"Incomplete Jira comment metadata for {key}", "publication_unverifiable")
                ids.add(row["id"])
                comments.append(row)
        return comments

    def publication(self, comments):
        records = []
        for comment in comments:
            for candidate in code_blocks(comment["body"]):
                try:
                    record = json.loads(candidate, object_pairs_hook=unique_json)
                except ValueError:
                    require("purifier-publication/" not in candidate, "Malformed Purifier publication record")
                    continue
                if isinstance(record, dict) and str(record.get("format", "")).startswith("purifier-publication/"):
                    records.append((comment, record))
        require(len(records) == 1, "Expected exactly one current Purifier publication record")
        comment, record = records[0]
        require(comment["author"]["accountId"] in self.publishers, "Untrusted Purifier publication author")
        if comment["updated"] != comment["created"]:
            require((comment.get("updateAuthor") or {}).get("accountId") in self.publishers,
                    "Untrusted Purifier publication editor")
        return comment, validate(wire.Publication, record)

    def download(self, attachment):
        require(isinstance(attachment, str) and re.fullmatch(r"[0-9]+", attachment),
                "Invalid Jira attachment identity")
        contents = self.get(f"/rest/api/3/attachment/content/{attachment}?redirect=false")
        require(isinstance(contents, bytes), "Incomplete Jira attachment bytes", "publication_unverifiable")
        return contents

    def exact_attachment(self, attachments, ref):
        attachment = ref["attachment_id"]
        row = attachments.get(attachment)
        require(row and row["filename"] == ref["filename"] and row["size"] == ref["size"],
                f"Published Jira attachment {attachment} does not match the story attachment metadata")
        contents = self.download(attachment)
        require(len(contents) == ref["size"] and jira_snapshot.sha256(contents) == ref["sha256"],
                f"Published Jira attachment {attachment} failed byte integrity")
        return contents

    def snapshot(self, key, record, analysis, comments, managed):
        expected = analysis["source_snapshot"]
        selection = expected["selection"]
        require(expected["story"] == key and analysis["story"]["key"] == key,
                "Analysis belongs to another Jira issue")
        fields = selection["fields"]
        require({"summary", "description", self.criteria_field} <= set(fields),
                "Snapshot omits required Jira story fields", "publication_unverifiable")
        for values in selection.values():
            require(values == sorted(set(values), key=jira_snapshot.utf16),
                    "Noncanonical or duplicated Jira source selection")
        identity = self.issue(key, [*fields, "attachment", "parent", "issuetype"])
        key_fields = identity["fields"]
        require({"key": identity["key"], "id": identity["id"]} == record["story"]
                and analysis["story"]["id"] == identity["id"], "Package belongs to another Jira issue")
        require("attachment" in key_fields and isinstance(key_fields["attachment"], list)
                and "issuetype" in key_fields,
                "Incomplete Jira issue response", "publication_unverifiable")
        kind = key_fields["issuetype"]["name"]
        require(kind in ("Story", "Bug"), "Unsupported Jira issue type")
        attachment_rows = key_fields["attachment"]
        attachment_metadata = index(attachment_rows, "attachment")
        parent = key_fields.get("parent")
        epic = None
        if parent:
            parent_key = parent["key"]
            parent_type = (parent["fields"].get("issuetype") if "fields" in parent else None)
            if parent_type is None or parent_type.get("hierarchyLevel", 1) == 1:
                epic = self.issue(parent_key, selection["epic_fields"])
                require(epic["key"] == parent_key and isinstance(epic["fields"], dict),
                        "Incomplete Jira parent response", "publication_unverifiable")
        require(not managed.intersection(selection["attachment_ids"]), "Snapshot tracks a Purifier output")
        attachments = {aid: self.download(aid) for aid in selection["attachment_ids"] if aid in attachment_metadata}
        for aid, contents in attachments.items():
            require(len(contents) == attachment_metadata[aid]["size"],
                    f"Incomplete Jira attachment {aid}", "publication_unverifiable")
        cited = comment_source_ids(analysis, key)
        actual_comments = [c for c in comments if c["author"]["accountId"] in selection["comment_authors"]
                           or c["id"] in cited]
        documents = jira_snapshot.documents(identity, epic, actual_comments, selection)
        sources, checksum = jira_snapshot.projection(key, documents, attachments)
        base = index(expected["sources"], "snapshot source")
        current = index(sources, "snapshot source")
        require(expected["digest"] == jira_snapshot.json_digest(expected["sources"]),
                "Published source list and aggregate digest disagree")
        changed = sorted(name for name in base.keys() | current.keys() if base.get(name) != current.get(name))
        if changed:
            raise PublicationError("stale_analysis", "Changed Jira sources: " + ", ".join(changed))
        require(sources == expected["sources"] and checksum == expected["digest"],
                "Jira snapshot aggregate digest does not match the current sources")
        return kind, attachment_metadata, attachments, documents

    def read(self, key, previous=None):
        require(isinstance(key, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", key),
                "Expected a Jira issue key", "invalid_arguments")
        try:
            comments = self.comments(key)
            publisher, record = self.publication(comments)
            require(record["story"]["key"] == key, "Publication belongs to another Jira issue")
            compare_publication(record, previous)
            issue = self.issue(key, ["attachment"])
            require(issue["key"] == key and issue["id"] == record["story"]["id"], "Publication issue ID mismatch")
            metadata = index(issue["fields"]["attachment"], "attachment")
            analysis_bytes = self.exact_attachment(metadata, record["analysis"])
            analysis = load_attachment(wire.Analysis, analysis_bytes)
            replan, replan_bytes = None, None
            managed = {record["analysis"]["attachment_id"]}
            if record["replan"] != "none":
                replan_bytes = self.exact_attachment(metadata, record["replan"])
                replan = load_attachment(wire.Replan, replan_bytes)
                managed.add(record["replan"]["attachment_id"])
            sources = [c for c in comments if c["id"] != publisher["id"]]
            validate_analysis(analysis, sources)
            require(utc_order(analysis["analyzed_at"]) <= utc_order(record["published_at"]),
                    "Analysis timestamp is after publication")
            kind, current_metadata, attachments, documents = self.snapshot(key, record, analysis, sources, managed)
            require(all(current_metadata.get(aid) == metadata[aid] for aid in managed),
                    "Publication attachments changed during the Jira read", "publication_unverifiable")
            if replan:
                validate_replan(record, analysis, replan)
            validate_withdrawal(record, replan, previous)
            # Recheck the mutable publication and the complete comment snapshot before acceptance.
            require(comments == self.comments(key), "Jira comments changed during the publication read",
                    "publication_unverifiable")
            return effective_issue(record, analysis, replan, kind, attachments, current_metadata,
                                   analysis_bytes, replan_bytes, documents=documents)
        except PublicationError:
            raise
        except HTTPError as exc:
            raise PublicationError("publication_unverifiable", f"Jira read returned HTTP {exc.code}") from None
        except (OSError, KeyError, TypeError, AttributeError, ValueError, RecursionError) as exc:
            raise PublicationError("publication_unverifiable", f"Could not verify Jira data ({type(exc).__name__})") from None


def index(rows, label, key="id"):
    values = {row[key]: row for row in rows}
    require(len(rows) == len(values), f"Duplicate {label} identity")
    return values


def comparison(record):
    replan = record["replan"]
    return record["analysis"]["sha256"], replan if replan == "none" else replan["sha256"]


def compare_publication(record, previous):
    if not previous:
        return
    old = previous["record"]
    require(record["revision"] >= old["revision"], "Jira publication is older than the pinned revision",
            "publication_integrity")
    if record["revision"] == old["revision"]:
        require(comparison(record) == comparison(old), "Jira publication reused a revision with changed artifacts",
                "publication_integrity")
        require(record == old, "Jira publication record changed without advancing its revision",
                "publication_integrity")


def validate_withdrawal(record, replan, previous):
    withdrawal = record.get("withdrawn_replan")
    if withdrawal:
        require(withdrawal["revision"] < record["revision"] and
                (withdrawal["changed_sources"] or withdrawal["changed_ids"]) and
                (not replan or withdrawal["id"] != replan["id"]), "Invalid replan withdrawal")
    if not previous or record["revision"] == previous["record"]["revision"] or not previous.get("replan"):
        return
    old = previous["replan"]
    old_revision = previous["record"]["revision"]
    if replan and old["id"] == replan["id"]:
        require(old["adoption"] == replan["adoption"], "Rebinding changed the original Developer adoption")
        if replan["analysis"] != old["analysis"] or replan["changes"] != old["changes"]:
            require(replan["changes"] == old["changes"], "Rebinding changed the adopted scope")
            require(replan.get("rebinding") and (record["revision"] > old_revision + 1 or
                    replan["rebinding"]["from_analysis_sha256"] == old["analysis"]["sha256"]),
                    "Rebinding does not name the immediately preceding analysis")
    else:
        require(withdrawal and withdrawal["id"] == old["id"] and withdrawal["revision"] >= old_revision,
                "Publication omitted withdrawal of the previously adopted replan")


def comment_source_ids(analysis, key):
    return {link["source"].rsplit("/", 1)[-1] for row in [*analysis["requirements"], *analysis["clarifications"]]
            for link in row["sources"] if link["source"].startswith(key + "/comment/")}


def validate_analysis(analysis, comments):
    key = analysis["story"]["key"]
    items, questions, prerequisites, blockers, clarifications, decisions = (
        index(analysis[group], group) for group in
        ("requirements", "questions", "prerequisites", "blockers", "clarifications", "decisions"))
    snapshot = index(analysis["source_snapshot"]["sources"], "snapshot source")
    for item in items.values():
        sources = {link["source"] for link in item["sources"]}
        kind = item["extracted_from"] if item["extracted_from"] in ("comment", "attachment") else "field"
        require(sources <= snapshot.keys() and any(source.startswith(f"{key}/{kind}/") for source in sources),
                f"{item['id']} lacks a tracked {kind} source")
    authors = {c["id"]: c["author"]["accountId"] for c in comments}
    authorities = {(row["account_id"], row["authority"]) for row in analysis["authorities"]}
    for clarification in clarifications.values():
        identity, author = clarification["id"], clarification["author_account_id"]
        require((author, clarification["authority"]) in authorities, f"{identity} has no verified product authority")
        sources = {link["source"] for link in clarification["sources"]}
        cited = [source.rsplit("/", 1)[-1] for source in sources if source.startswith(f"{key}/comment/")]
        require(sources <= snapshot.keys() and cited and all(authors.get(cid) == author for cid in cited),
                f"{identity} has invalid Jira comment provenance")
        affected = set(clarification["affected_requirements"])
        for ref in clarification["supersedes"]:
            if ref["kind"] == "requirement":
                require(ref["id"] in affected, f"{identity} supersedes a requirement outside its scope")
            else:
                decision = decisions.get(ref["id"])
                require(decision and decision["status"] == "superseded" and decision.get("superseded_by") == identity
                        and set(decision["affected_requirements"]) <= affected,
                        f"{identity} supersedes an unknown, active or out-of-scope decision")
    for row in [*questions.values(), *prerequisites.values(), *blockers.values(), *clarifications.values(), *decisions.values()]:
        require(set(row.get("affected_requirements", row.get("blocks_requirements", []))) <= items.keys(),
                f"{row['id']} references an unknown requirement")
        for field, targets in (("question_id", questions), ("prerequisite_id", prerequisites), ("blocker_id", blockers),
                               ("answered_by", clarifications), ("resolved_by", clarifications),
                               ("superseded_by", clarifications)):
            if field in row:
                require(row[field] in targets, f"{row['id']} has unknown {field} {row[field]}")
    for question in questions.values():
        reply = clarifications.get(question.get("answered_by"))
        if question["status"] == "answered":
            require(reply and reply.get("question_id") == question["id"]
                    and set(question["affected_requirements"]) <= set(reply["affected_requirements"]),
                    f"{question['id']} lacks a scoped authoritative answer")
        else:
            require(reply is None, f"{question['id']} is open and names an answer")
    for blocker in blockers.values():
        resolution = clarifications.get(blocker.get("resolved_by"))
        if resolution:
            require(blocker["status"] == "resolved" and
                    (not blocker.get("question_id") or resolution.get("question_id") == blocker["question_id"]) and
                    set(blocker["affected_requirements"]) <= set(resolution["affected_requirements"]),
                    f"{blocker['id']} names a resolution outside its scope")
        prerequisite = prerequisites.get(blocker.get("prerequisite_id"))
        if prerequisite:
            require(set(blocker["affected_requirements"]) <= set(prerequisite["blocks_requirements"]),
                    f"{blocker['id']} exceeds its prerequisite scope")
            require(blocker["status"] != "resolved" or prerequisite["status"] == "available",
                    f"{blocker['id']} closes an unavailable prerequisite")
    for decision in decisions.values():
        if decision["status"] == "superseded":
            replacement = clarifications.get(decision.get("superseded_by"))
            require(replacement and {"kind": "decision", "id": decision["id"]} in replacement["supersedes"],
                    f"{decision['id']} lacks its superseding product clarification")
        else:
            require("superseded_by" not in decision and (decision.get("question_id") or decision.get("blocker_id")),
                    f"{decision['id']} lacks an active dispute")


def validate_replan(record, analysis, replan):
    require(replan["story"] == analysis["story"]["key"] and replan["id"] == record["replan"]["id"]
            and replan["analysis"]["sha256"] == record["analysis"]["sha256"], "Replan analysis binding mismatch")
    adoption = replan["adoption"]
    against = adoption["adopted_against"]
    analyzed, adopted, published = map(utc_order,
                                        (analysis["analyzed_at"], adoption["adopted_at"], record["published_at"]))
    require(utc_order(against["analyzed_at"]) <= adopted <= published and analyzed <= published,
            "Developer adoption chronology is invalid")
    rebinding = replan.get("rebinding")
    related = set()
    if against["analysis_sha256"] == replan["analysis"]["sha256"]:
        require(utc_order(against["analyzed_at"]) == analyzed and not rebinding,
                "Original Developer adoption does not match the analysis")
    else:
        require(rebinding and analyzed <= utc_order(rebinding["confirmed_at"]) <= published
                and rebinding["from_analysis_sha256"] != replan["analysis"]["sha256"],
                "Replan is missing a valid Purifier equivalence confirmation")
    blockers = index(analysis["blockers"], "blockers")
    questions = index(analysis["questions"], "questions")
    active = {d[key] for d in analysis["decisions"] if d["status"] == "active"
              for key in ("question_id", "blocker_id") if key in d}
    classified = set()
    for change in replan["changes"]:
        aids, bids, qids = (set(change[field]) for field in ("requirement_ids", "blocker_ids", "question_ids"))
        require(bids <= blockers.keys() and qids <= questions.keys(), "Replan references an unknown blocker or question")
        named = [blockers[bid] for bid in bids]
        scopes = [set(row["affected_requirements"]) for row in named]
        require(not classified & aids and all(row["status"] == "open" for row in named)
                and all(scope & aids for scope in scopes) and aids <= set.union(*scopes),
                "Replan names overlapping changes or a closed or unrelated blocker")
        disputed = qids | {row["question_id"] for row in named if "question_id" in row}
        require(not (disputed | bids) & active, "Developer Compromise and Run Scope Replan are both active")
        classified.update(aids)
        related.update(aids | bids | disputed | {row["prerequisite_id"] for row in named if "prerequisite_id" in row})
    if rebinding:
        compared = set(rebinding["compared_ids"])
        available = {row["id"] for group in ("requirements", "questions", "prerequisites", "blockers",
                                            "clarifications", "decisions") for row in analysis[group]}
        require(related <= compared <= available, "Rebinding coverage does not match the adopted scope")


def effective_issue(record, analysis, replan, kind, attachments, metadata, analysis_bytes, replan_bytes, *, documents=None):
    key = analysis["story"]["key"]
    requirements, criteria, answers, findings, sources = [], {}, [], [], {}
    blockers, changes, coverage, question_coverage, dispositions = {}, {}, defaultdict(set), defaultdict(set), {}
    package = {"record": record, "analysis": analysis, "replan": replan,
               "analysis_bytes": base64.b64encode(analysis_bytes).decode(),
               "replan_bytes": base64.b64encode(replan_bytes).decode() if replan_bytes else None,
               "source_attachments": {}}
    source_documents = {}
    original_blockers = index(analysis["blockers"], "blockers")
    active = [d for d in analysis["decisions"] if d["status"] == "active"]
    for change in (replan or {}).get("changes", []):
        changes.update({item: change for item in change["requirement_ids"]})
        for blocker in change["blocker_ids"]:
            coverage[blocker].update(change["requirement_ids"])
        disputes = set(change["question_ids"]) | {original_blockers[bid].get("question_id") for bid in change["blocker_ids"]}
        for question in disputes - {None}:
            question_coverage[question].update(change["requirement_ids"])
    for row in analysis["blockers"]:
        scope = row["affected_requirements"]
        covered = coverage[row["id"]]
        for decision in active:
            if row["kind"] != "implementation_prerequisite" and (
                    decision.get("blocker_id") == row["id"] or
                    row.get("question_id") and decision.get("question_id") == row["question_id"]):
                covered.update(decision["affected_requirements"])
        remaining = [item for item in scope if item not in covered]
        if row["status"] == "open" and (remaining or not scope):
            blockers[row["id"]] = dict(requirements=remaining, detail=row["description"], unknown_scope=not scope)
    for decision in active:
        if question := decision.get("question_id"):
            question_coverage[question].update(decision["affected_requirements"])
    blocked_questions = {b.get("question_id") for b in analysis["blockers"] if b["id"] in blockers}
    for row in analysis["questions"]:
        if row["status"] == "open" and row["id"] not in blocked_questions:
            scope = [item for item in row["affected_requirements"] if item not in question_coverage[row["id"]]]
            if scope or not row["affected_requirements"]:
                blockers[row["id"]] = dict(requirements=scope, detail=row["question"], unknown_scope=not scope)
    linked_prerequisites = {row.get("prerequisite_id") for row in analysis["blockers"] if row["status"] == "open"}
    for row in analysis["prerequisites"]:
        if row["status"] == "unavailable" and row["id"] not in linked_prerequisites:
            blockers[row["id"]] = dict(requirements=row["blocks_requirements"], detail=row["statement"],
                                       unknown_scope=not row["blocks_requirements"])
    if analysis["requirements_readiness"]["verdict"] == "NOT_READY" and not analysis["blockers"] and not blockers:
        blockers["requirements-readiness"] = dict(requirements=[], unknown_scope=True,
                                                   detail="; ".join(analysis["requirements_readiness"]["reasons"]))
    source_digests = {row["id"]: row["digest"] for row in analysis["source_snapshot"]["sources"]}
    for row in analysis["requirements"]:
        item = row["id"]
        change = changes.get(item)
        if change:
            dispositions[item] = {"requirement": item, "replan": replan["id"],
                                  "original_scenario": row["expected_outcome"],
                                  "label": "Replaced by replan" if change["action"] == "replace" else "Outside the scope of this run",
                                  "outcome": change.get("expected_outcome") or change["postponed"]}
            if change["action"] == "postpone":
                continue
        clarifications = [c for c in analysis["clarifications"] if item in c["affected_requirements"] and c["supersedes"]]
        settlements = [{**c, "outcome": c["statement"]} for c in clarifications]
        settlements += [{**d, "outcome": d["decision"]} for d in active if item in d["affected_requirements"]]
        observation = change["expected_outcome"] if change else row["expected_outcome"]
        behavior = change["implement"] if change else row["description"]
        if settlements and not change:
            direct = [c["outcome"] for c in settlements
                      if {"kind": "requirement", "id": item} in c.get("supersedes", [])]
            if direct:
                behavior = " ".join(direct)
                observation = behavior
            else:
                behavior += " Apply the following authoritative behavior within this requirement: " + " ".join(
                    c["outcome"] for c in settlements)

        requirements.append(behavior)
        criteria[item] = behavior + " Expected outcome: " + observation
        refs = {link["source"] for entry in [row, *clarifications] for link in entry["sources"]}
        ref_ids = []
        for ref in sorted(refs):
            identity = "jira-" + digest(ref)[:20]
            ref_ids.append(identity)
            sources[identity] = {"kind": "jira", "reference": ref, "sha256": source_digests[ref]}
            if ref.startswith(key + "/attachment/"):
                aid = ref.rsplit("/", 1)[-1]
                artifact = attachments[aid]
                package["source_attachments"][identity] = {
                    "filename": metadata[aid]["filename"], "sha256": jira_snapshot.sha256(artifact),
                    "bytes": base64.b64encode(artifact).decode(),
                }
            elif documents is not None:
                source_documents[identity] = base64.b64encode(documents[ref]).decode()
        findings.append(dict(id=item, kind="behavior", criteria=[item], sources=ref_ids,
                             consequence=behavior, behavior=behavior, observation=observation))
        if not change:
            answers.extend(dict(id=c["id"], criterion=item, outcome=c["outcome"],
                                authority=c.get("authority") or c["protocol"], effective=True) for c in settlements)
    issue = dict(key=key, revision=str(record["revision"]), type=kind, source="purifier", description=analysis["story"]["title"],
                 requirements=requirements, criteria=criteria, decisions=answers, answers=answers, questions=[], resolves=[],
                 findings=findings, requirement_sources=sources, purifier=package,
                 purifier_blockers=blockers, replan_dispositions=dispositions)
    if targets := story_figma_targets(key, documents):
        issue["figma_preflight_targets"] = targets
    issue["fingerprint"] = digest(issue)
    # The publication already pins the digest of each derived document.
    package["source_documents"] = source_documents
    return issue
