import json
import unittest
from io import BytesIO
from unittest.mock import Mock, patch

from devfactory.services import GitHubDelivery, JiraCloud, JiraTransport


class ServiceTests(unittest.TestCase):
    def test_jira_transport_accepts_attachment_media_types_and_keeps_json_requests(self):
        jira = JiraTransport("https://jira.example.invalid", "Bearer synthetic")
        yaml = b"format: purifier-full-analysis/1\n"
        with patch("devfactory.services.request.build_opener") as build_opener:
            opener = build_opener.return_value
            opener.open.side_effect = [BytesIO(yaml), BytesIO(b'{"fields": {}}')]
            self.assertEqual(jira("GET", "/rest/api/3/attachment/content/42?redirect=false", None), yaml)
            self.assertEqual(jira("GET", "/rest/api/3/issue/DEMO-1", None), {"fields": {}})
            attachment, issue = (call.args[0] for call in opener.open.call_args_list)
            self.assertEqual(attachment.get_header("Accept"), "*/*")
            self.assertEqual(issue.get_header("Accept"), "application/json")

    def test_jira_pages_pm_answers_and_reconciles_comments(self):
        comments = [
            {"author": {"accountId": "developer"}, "id": "10", "body": "unapproved suggestion"},
            {"author": {"accountId": "owner"}, "id": "11", "body": "Display all."},
        ]
        posts = []

        def transport(method, path, data):
            if method == "POST":
                self.assertEqual(path, "/rest/api/3/issue/DEMO-1/comment")
                posts.append(data)
                comments.append({"author": {"accountId": "developer"}, "id": "12", **data})
                return {}
            if "/comment?" in path:
                index = int(path.split("startAt=")[1].split("&")[0])
                return {
                    "startAt": index,
                    "total": len(comments),
                    "comments": comments[index : index + 1],
                }
            return {
                "fields": {
                    "summary": "Display items",
                    "issuetype": {"name": "Story"},
                    "description": "List items",
                    "customfield_1": "Display all.",
                }
            }

        worker = Mock()
        worker.run.return_value = {
            "criteria": {"AC1": "Display all."},
            "answers": [{"id": "11", "criterion": "AC1", "outcome": "Display all."}],
            "questions": [],
            "historical_or_unrelated": {},
        }
        jira = JiraCloud(transport, worker, {"owner"}, "customfield_1")
        issue = jira.read("DEMO-1")
        self.assertEqual([c["id"] for c in issue["pm_comments"]], ["11"])
        q = {
            "criterion": "AC1",
            "evidence": "Fixture",
            "request": "Confirm.",
            "impact": "minor",
            "assumption": "Use existing display.",
        }
        jira.clarify("DEMO-1", "operation", q)
        jira.clarify("DEMO-1", "operation", q)
        self.assertEqual(len(posts), 1)
        self.assertEqual(jira.read("DEMO-1")["fingerprint"], issue["fingerprint"])
        self.assertEqual(worker.run.call_count, 1)
        worker.run.return_value["answers"] = []
        with self.assertRaises(ValueError):
            JiraCloud(transport, worker, {"owner"}).read("DEMO-1")

    def test_github_checks_head_and_reuses_matching_pr(self):
        target = {"web": {"base": "main", "repository": "example/web"}}
        delivery = GitHubDelivery(target)
        sha, branch = "a" * 40, "feature/DEMO-1"
        pr = {
            "url": "https://example.invalid/pr/1",
            "headRefName": branch,
            "baseRefName": "main",
            "state": "OPEN",
            "isDraft": False,
            "isCrossRepository": False,
            "headRefOid": sha,
            "statusCheckRollup": [],
        }
        with (
            patch("devfactory.services.git", side_effect=["", "", "", f"{sha} refs/heads/{branch}"]),
            patch.object(delivery, "_gh", side_effect=["[]", "created", json.dumps([pr])]) as gh,
        ):
            result = delivery.publish("web", branch, sha, ".")
            self.assertEqual(result["sha"], sha)
            self.assertEqual([c.args[1][0] for c in gh.call_args_list], ["list", "create", "list"])
        with (
            patch.object(delivery, "push", return_value=result),
            patch.object(delivery, "_gh", return_value=json.dumps([pr])) as gh,
        ):
            self.assertFalse(delivery.publish("web", branch, sha, ".")["draft"])
            self.assertEqual(gh.call_count, 1)
        with (
            patch.object(delivery, "push", return_value=result),
            patch.object(delivery, "_gh", return_value=json.dumps([{**pr, "isDraft": True}])),
        ):
            with self.assertRaises(RuntimeError):
                delivery.publish("web", branch, sha, ".")
