import base64
import copy
import json
import unittest

import yaml
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from devfactory import jira_snapshot
from devfactory.purifier import JiraHandoff, PublicationError, effective_issue, validate_analysis, validate_replan

FIXTURES = Path(__file__).parent / "fixtures" / "purifier"
HANDOFF = FIXTURES / "dev-factory-handoff"


def read(path):
    return json.loads((HANDOFF / path).read_text())


class MockJira:
    def __init__(self, path="revision-1"):
        self.story = read("story/jira-issue.json")
        self.story["fields"]["issuetype"] = {"name": "Story"}
        source = read("story/source-snapshot.json")["input"]
        self.epic = source["epic"]
        self.original_comments = read("story/jira-comments-before-publication.json")["comments"]
        self.original_attachments = self.story["fields"]["attachment"]
        self.source_bytes = {item["id"]: base64.b64decode(item["bytes_base64"]) for item in source["attachments"]}
        self.use(path)

    def use(self, path):
        self.comments = [*copy.deepcopy(self.original_comments), read(f"{path}/jira-comment.json")]
        self.attachments = [*self.original_attachments, *read(f"{path}/jira-attachments.json")]
        self.contents = {**self.source_bytes, **{a["id"]: (HANDOFF / path / a["filename"]).read_bytes()
                                              for a in self.attachments if a["id"] not in self.source_bytes}}

    def rewrite_package(self, change):
        """Modify one synthetic publication and recompute its attachment metadata."""
        record_block = self.comments[-1]["body"]["content"][-1]["content"][0]
        record = json.loads(record_block["text"])
        analysis_data = yaml.safe_load(self.contents[record["analysis"]["attachment_id"]])
        replan_data = yaml.safe_load(self.contents[record["replan"]["attachment_id"]]) if record["replan"] != "none" else None
        change(analysis_data, replan_data)

        def publish(ref, document):
            attachment_id = ref["attachment_id"]
            content = yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode()
            self.contents[attachment_id] = content
            ref.update(size=len(content), sha256=jira_snapshot.sha256(content))
            attachment = next(row for row in self.attachments if row["id"] == attachment_id)
            attachment["size"] = len(content)

        publish(record["analysis"], analysis_data)
        if replan_data:
            replan_data["analysis"]["sha256"] = record["analysis"]["sha256"]
            publish(record["replan"], replan_data)
        record_block["text"] = json.dumps(record)

    def __call__(self, method, url, body):
        assert method == "GET" and body is None, (method, url)
        path = urlsplit(url)
        query = parse_qs(path.query)
        if "/attachment/content/" in path.path:
            return self.contents[path.path.split("/")[-1]]
        if path.path.endswith("/comment"):
            offset = int(query["startAt"][0])
            return {"startAt": offset, "total": len(self.comments),
                    "comments": copy.deepcopy(self.comments[offset:offset+2])}
        if path.path.endswith(self.epic["key"]):
            return copy.deepcopy(self.epic)
        if path.path.endswith(self.story["key"]):
            payload = copy.deepcopy(self.story)
            payload["fields"]["attachment"] = copy.deepcopy(self.attachments)
            return payload
        raise AssertionError(url)


class PurifierTest(unittest.TestCase):
    def setUp(self):
        self.mock = MockJira()
        self.reader = JiraHandoff(self.mock, ["acct-dev-dan"], criteria_field="customfield_10028")

    def test_published_revisions_use_one_effective_scope(self):
        pinned = None
        for revision in range(1, 5):
            with self.subTest(revision=revision):
                self.mock.use(f"revision-{revision}")
                issue = self.reader.read("DEMO-42", pinned)
                pinned = issue["purifier"]
                self.assertEqual(issue["revision"], str(revision))
                expected = read(f"revision-{revision}/expected.json")
                self.assertEqual(pinned["record"]["analysis"]["sha256"], expected["analysis_sha256"])
                self.assertEqual(pinned["analysis"]["source_snapshot"]["digest"], expected["source_snapshot_digest"])
                self.assertEqual([{"id": identity, "requirements": value["requirements"]}
                                  for identity, value in issue["purifier_blockers"].items()], expected["still_blocking"])
                self.assertEqual("ITEM-003" in issue["criteria"], revision in (1, 4))
                self.assertEqual(pinned["analysis"]["decisions"][0]["status"], "superseded")
                if revision in (2, 3):
                    self.assertIn("permanent-delete", issue["criteria"]["ITEM-002"])
                    self.assertEqual(issue["replan_dispositions"]["ITEM-003"]["label"], "Outside the scope of this run")

    def test_partial_coverage_and_material_withdrawal(self):
        self.mock.use("scenarios/partial-replan/revision-1")
        issue = self.reader.read("DEMO-42")
        self.assertEqual(issue["purifier_blockers"]["B-PRE-001"]["requirements"], ["ITEM-003"])
        self.mock.use("scenarios/material-reanalysis/revision-1")
        adopted = self.reader.read("DEMO-42")
        self.mock.use("scenarios/material-reanalysis/revision-2")
        withdrawn = self.reader.read("DEMO-42", adopted["purifier"])
        self.assertIn("B-PRE-001", withdrawn["purifier_blockers"])
        self.assertIsNone(withdrawn["purifier"]["replan"])

    def test_changed_eligible_comment_and_unrelated_bookkeeping(self):
        self.mock.story["fields"]["updated"] = "2026-12-09"
        self.reader.read("DEMO-42")
        self.mock.comments[1] = read("negative/stale-source/jira-comment-10101-after-edit.json")
        with self.assertRaisesRegex(PublicationError, "DEMO-42/comment/10101"):
            self.reader.read("DEMO-42")

    def test_bad_publisher_ambiguous_record_and_tampered_bytes(self):
        published = self.mock.comments[-1]
        published["author"]["accountId"] = "untrusted"
        with self.assertRaisesRegex(PublicationError, "Untrusted .* author"):
            self.reader.read("DEMO-42")
        self.mock.use("revision-2")
        self.mock.comments[-1]["updateAuthor"] = {"accountId": "untrusted"}
        with self.assertRaisesRegex(PublicationError, "Untrusted .* editor"):
            self.reader.read("DEMO-42")
        self.mock.use("revision-2")
        extra = copy.deepcopy(self.mock.comments[-1])
        extra["id"] = "300000"
        self.mock.comments.append(extra)
        with self.assertRaisesRegex(PublicationError, "exactly one"):
            self.reader.read("DEMO-42")
        self.mock.use("revision-2")
        content = self.mock.contents["30001"]
        self.mock.contents["30001"] = (b" " if content[0] != 32 else b"!") + content[1:]
        with self.assertRaisesRegex(PublicationError, "byte integrity"):
            self.reader.read("DEMO-42")

    def test_negative_producer_cases(self):
        for name in ("adopted-after-publication", "blocker-requirement-mismatch", "both-protocols-active",
                     "compromise-via-blocker-question", "rebound-without-confirmation"):
            with self.subTest(case=name):
                root = HANDOFF / "negative" / name
                replan = yaml.safe_load((root / "run-scope-replan-DEMO-42.yaml").read_bytes())
                analysis_path = root / "purifier-analysis-DEMO-42.yaml"
                analysis = yaml.safe_load((analysis_path if analysis_path.exists() else
                                           HANDOFF / "revision-2/purifier-analysis-DEMO-42.yaml").read_bytes())
                record_path = root / "publication-record.json"
                record = json.loads((record_path if record_path.exists() else
                                     HANDOFF / "revision-2/publication-record.json").read_text())
                record["analysis"]["sha256"] = replan["analysis"]["sha256"]
                with self.assertRaises(PublicationError):
                    validate_replan(record, analysis, replan)

        for file in (HANDOFF / "negative/clarification-provenance").glob("*.yaml"):
            with self.subTest(case=file.name), self.assertRaises(PublicationError):
                validate_analysis(yaml.safe_load(file.read_bytes()), self.mock.comments)

    def test_new_eligible_comment_incomplete_page_and_revision_reuse(self):
        initial = self.reader.read("DEMO-42")
        extra = copy.deepcopy(self.mock.comments[0])
        extra["id"] = "30303"
        self.mock.comments.append(extra)
        with self.assertRaisesRegex(PublicationError, "DEMO-42/comment/30303"):
            self.reader.read("DEMO-42")
        self.mock.use("revision-2")
        def broken(method, path, body):
            result = self.mock(method, path, body)
            if "/comment?" in path and "startAt=2" in path:
                result["comments"] = []
            return result
        with self.assertRaisesRegex(PublicationError, "Incomplete Jira comments"):
            JiraHandoff(broken, ["acct-dev-dan"]).read("DEMO-42")
        record = read("negative/revision-reused/publication-record.json")
        block = self.mock.comments[-1]["body"]["content"][-1]
        block["content"][0]["text"] = json.dumps(record)
        with self.assertRaisesRegex(PublicationError, "reused a revision"):
            self.reader.read("DEMO-42", initial["purifier"])

    def test_open_blocker_with_unknown_scope(self):
        accepted = self.reader.read("DEMO-42")
        record, analysis = (accepted["purifier"][name] for name in ("record", "analysis"))
        analysis["blockers"][0]["affected_requirements"] = []
        revised = effective_issue(record, analysis, None, "Story", {}, {}, b"analysis", None)
        self.assertEqual(revised["purifier_blockers"]["B-PRE-001"]["requirements"], [])
        self.assertTrue(revised["purifier_blockers"]["B-PRE-001"]["unknown_scope"])

    def test_blocker_resolution_requires_a_scoped_clarification(self):
        def unrelated(analysis, _):
            analysis["blockers"].append({"id": "B-UNRELATED", "kind": "requirement_issue",
                "title": "Another blocker", "description": "A separate eligibility rule",
                "affected_requirements": ["ITEM-001"], "status": "resolved", "resolved_by": "CLAR-001"})
        self.mock.rewrite_package(unrelated)
        with self.assertRaisesRegex(PublicationError, "resolution outside its scope"):
            self.reader.read("DEMO-42")

    def test_snapshot_vectors(self):
        for path in (FIXTURES / "source-snapshot").glob("*.json"):
            with self.subTest(path=path.name):
                vector = json.loads(path.read_text())
                inputs = vector["input"]
                comments = [{"id": c["id"], "body": c["body"], "author": {"accountId": c["authorAccountId"]}}
                            for c in inputs["comments"]]
                attachments = {row["id"]: base64.b64decode(row["bytes_base64"]) for row in inputs["attachments"]}
                sources, checksum = jira_snapshot.project(inputs["story"], inputs["epic"], comments, attachments,
                                                          inputs["selection"])
                self.assertEqual(sources, vector["expected"]["sources"])
                self.assertEqual(checksum, vector["expected"]["digest"])
