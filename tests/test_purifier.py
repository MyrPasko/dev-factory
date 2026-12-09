import base64
import copy
import json
import tempfile
import unittest

import yaml
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from devfactory import jira_snapshot
from devfactory.contracts import digest
from devfactory.purifier import JiraHandoff, PublicationError, effective_issue, validate_analysis, validate_replan
from devfactory.requirements_sources import EvidenceAccess, stage, unavailable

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

        previous_analysis_sha = record["analysis"]["sha256"]
        publish(record["analysis"], analysis_data)
        if replan_data:
            analysis_sha = record["analysis"]["sha256"]
            replan_data["analysis"]["sha256"] = analysis_sha
            adoption = replan_data["adoption"]["adopted_against"]
            if adoption["analysis_sha256"] == previous_analysis_sha:
                adoption["analysis_sha256"] = analysis_sha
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

    def test_verified_jira_fields_and_comments_are_readable_planning_evidence(self):
        issue = self.reader.read("DEMO-42")
        documents = issue["purifier"]["source_documents"]
        pinned = copy.deepcopy(issue)
        pinned["purifier"].pop("source_documents")
        self.assertEqual(pinned.pop("fingerprint"), digest(pinned))
        refs = {source["reference"]: identity for identity, source in issue["requirement_sources"].items()}
        field = refs["DEMO-42/field/customfield_10028"]
        comment = refs["DEMO-42/comment/10101"]
        expected = {row["id"]: row["digest"] for row in issue["purifier"]["analysis"]["source_snapshot"]["sources"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            role = root / "planner"
            staged, problem = stage(issue, role, root / "cache", figma_enabled=False)
            self.assertIsNone(problem)
            self.assertEqual(set(staged), set(documents))
            for identity in (field, comment):
                source = staged[identity]
                file = role / source["path"]
                contents = file.read_bytes()
                self.assertEqual(jira_snapshot.json_digest(json.loads(contents)), expected[source["reference"]])
                self.assertEqual(jira_snapshot.sha256(contents), source["file_sha256"])
                self.assertTrue(source["required"])

            access = EvidenceAccess(staged, role)
            self.assertIsNotNone(unavailable(staged, access.observed))
            for identity, source in staged.items():
                access.observe({"type": "tool_use", "id": identity, "name": "Read",
                                "input": {"file_path": source["path"]}})
                access.observe({"type": "tool_result", "tool_use_id": identity})
            self.assertIsNone(unavailable(staged, access.observed))

            documents[field] = base64.b64encode(b'{"changed":true}').decode()
            _, problem = stage(issue, root / "evaluator", root / "cache", figma_enabled=False)
            self.assertEqual(problem, {"source": field, "reason": "artifact_digest_mismatch"})

    def test_team_lead_and_designer_apply_scoped_product_supersession(self):
        baseline = self.reader.read("DEMO-42")
        for authority in ("tlm", "designer"):
            with self.subTest(authority=authority):
                self.mock.use("revision-1")

                def clarify(analysis, _):
                    analysis["authorities"][0]["authority"] = authority
                    clarification = analysis["clarifications"][0]
                    clarification["authority"] = authority
                    clarification["supersedes"].append({"kind": "requirement", "id": "ITEM-002"})
                    requirement = next(row for row in analysis["requirements"] if row["id"] == "ITEM-002")
                    requirement.update(description="Permanently delete the answers.",
                                       expected_outcome="No answers remain stored.")

                self.mock.rewrite_package(clarify)
                issue = self.reader.read("DEMO-42")
                analysis = issue["purifier"]["analysis"]
                clarification = analysis["clarifications"][0]
                self.assertEqual(analysis["decisions"][0]["status"], "superseded")
                self.assertEqual(issue["criteria"]["ITEM-001"], baseline["criteria"]["ITEM-001"])
                self.assertIn(clarification["statement"], issue["criteria"]["ITEM-002"])
                self.assertNotIn("No answers remain stored", issue["criteria"]["ITEM-002"])
                answer = next(row for row in issue["answers"] if row["criterion"] == "ITEM-002")
                self.assertEqual((answer["id"], answer["authority"]), (clarification["id"], authority))
                self.assertEqual(issue["purifier_blockers"], baseline["purifier_blockers"])

                self.mock.use("revision-2")
                self.mock.rewrite_package(clarify)
                replanned = self.reader.read("DEMO-42", issue["purifier"])
                self.assertIn("permanent-delete", replanned["criteria"]["ITEM-002"])
                self.assertEqual(replanned["purifier"]["analysis"]["clarifications"][0], clarification)
                self.assertEqual(replanned["purifier_blockers"], {})

    def test_new_authorities_still_require_the_declared_role_comment_author_and_scope(self):
        cases = {
            "declaration": "no verified product authority",
            "provenance": "invalid Jira comment provenance",
            "scope": "supersedes a requirement outside its scope",
        }
        for authority in ("tlm", "designer"):
            for case, message in cases.items():
                with self.subTest(authority=authority, case=case):
                    self.mock.use("revision-1")

                    def clarify(analysis, _):
                        clarification = analysis["clarifications"][0]
                        clarification["authority"] = authority
                        if case != "declaration":
                            analysis["authorities"][0]["authority"] = authority
                        if case == "provenance":
                            clarification["sources"] = [{"source": "DEMO-42/comment/10100"}]
                        elif case == "scope":
                            clarification["supersedes"].append({"kind": "requirement", "id": "ITEM-001"})

                    self.mock.rewrite_package(clarify)
                    with self.assertRaisesRegex(PublicationError, message):
                        self.reader.read("DEMO-42")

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
