import json
import re
import subprocess
import unittest
from unittest import mock

import image_drift as drift

POSTGRES, _, HAPPYVIEW, _ = drift.IMAGES


def gh_result(payload: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, json.dumps(payload), "")


def pull_request(number: int, login: str = drift.BOT, cross_repository: bool = False) -> dict[str, object]:
    return {"number": number, "isCrossRepository": cross_repository, "author": {"login": login}}


class StubRegistry(drift.RegistryClient):
    def token(self, registry: drift.Registry, repository: str) -> str:
        return "token"

    def tags(self, registry: drift.Registry, repository: str) -> list[str]:
        return ["17", "17.12", "17.12\n", "1٧.12"]


class OwnershipTest(unittest.TestCase):
    def test_ignores_pull_requests_from_forks_and_other_authors(self) -> None:
        found = [pull_request(1, cross_repository=True), pull_request(2, login="someone")]
        with mock.patch.object(drift, "run", return_value=gh_result(found)):
            self.assertIsNone(drift.open_pr("image-drift/postgres"))

    def test_finds_its_own_pull_request(self) -> None:
        found = [pull_request(1, cross_repository=True), pull_request(3)]
        with mock.patch.object(drift, "run", return_value=gh_result(found)):
            self.assertEqual(drift.open_pr("image-drift/postgres"), "3")

    def test_leaves_a_fork_pull_request_open(self) -> None:
        finding = drift.Finding(POSTGRES, None, None, ())
        with mock.patch.object(drift, "run", return_value=gh_result([pull_request(1, cross_repository=True)])) as run:
            drift.close_stale_pr(finding)
        self.assertNotIn("close", [arg for call in run.call_args_list for arg in call.args])

    def test_ignores_issues_by_other_authors(self) -> None:
        issues = [{"number": 4, "title": drift.ISSUE_TITLE, "author": {"login": "someone"}}]
        with mock.patch.object(drift, "run", return_value=gh_result(issues)):
            self.assertIsNone(drift.open_issue())


class SafetyTest(unittest.TestCase):
    def test_never_proposes_a_workflow_file_change(self) -> None:
        workflow = HAPPYVIEW.sources[1]
        finding = drift.Finding(
            HAPPYVIEW,
            drift.InUse(workflow, "2.17.5", None),
            drift.Update(drift.Change.PATCH, "2.17.15", None, "2.17.15"),
            (),
        )
        self.assertFalse(workflow.bumpable)
        self.assertIsNone(finding.proposal)

    def test_refuses_to_rewrite_a_workflow_file(self) -> None:
        source = drift.Source((".github/workflows/deploy-appview.yml",), re.compile("x"))
        finding = drift.Finding(
            POSTGRES,
            drift.InUse(source, "17", None),
            drift.Update(drift.Change.PATCH, "18", None, "18"),
            (),
        )
        with mock.patch.object(drift.Finding, "proposal", finding.update), self.assertRaisesRegex(RuntimeError, "refusing"):
            drift.rewrite(finding)

    def test_skips_when_the_base_branch_value_differs(self) -> None:
        current = drift.InUse(POSTGRES.sources[0], "17", "sha256:" + "a" * 64)
        finding = drift.Finding(POSTGRES, current, None, ())
        moved = drift.InUse(POSTGRES.sources[0], "17", "sha256:" + "b" * 64)
        with mock.patch.object(drift, "locate", return_value=moved), self.assertRaisesRegex(RuntimeError, "differs"):
            drift.ensure_unchanged(finding)

    def test_a_missing_tag_is_an_error(self) -> None:
        with mock.patch.object(drift, "http", return_value=(404, {}, b"")):
            finding = drift.check_isolated(POSTGRES, StubRegistry())
        self.assertIn("404", finding.error or "")

    def test_rejects_a_malformed_digest(self) -> None:
        with mock.patch.object(drift, "http", return_value=(200, {"docker-content-digest": "sha256:XYZ"}, b"")):
            finding = drift.check_isolated(POSTGRES, StubRegistry())
        self.assertIn("unexpected digest", finding.error or "")

    def test_tags_must_match_fully_in_ascii(self) -> None:
        self.assertIsNone(POSTGRES.version_tag.fullmatch("17.12\n"))
        self.assertIsNone(POSTGRES.version_tag.fullmatch("1٧.12"))
        self.assertIsNotNone(POSTGRES.version_tag.fullmatch("17.12"))


if __name__ == "__main__":
    unittest.main()
