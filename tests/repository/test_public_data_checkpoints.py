"""Exercise checkpoints with genuine local Git objects and a synthetic upstream."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from tests.repository import test_public_data_guard as guard_tests


class PublicDataCheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = guard_tests.PublicDataGuardTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.scanner = guard_tests.load_scanner()
        self.fixture.policy_data["public_hosts"].append("github.com")
        self.fixture.save_policy()
        self.upstream_refs: dict[str, str] = {}
        self.remote_checkpoints = mock.Mock(return_value=self.upstream_refs)
        self.remote_main = mock.Mock(side_effect=AssertionError("unexpected main lookup"))

    def head(self) -> str:
        return self.fixture.git("rev-parse", "HEAD").decode().strip()

    def commit(self, message: str) -> str:
        self.fixture.git("commit", "--quiet", "--allow-empty", "-m", message)
        return self.head()

    def deleted_violation(self) -> str:
        self.fixture.stage(self.fixture.identifier())
        self.commit("Add synthetic rejected content")
        self.fixture.git("rm", "--quiet", "candidate.txt")
        return self.commit("Remove synthetic rejected content")

    def rules(self) -> str:
        return self.scanner.checkpoint_rules_sha256(self.fixture.policy)

    def tag(self, target: str, *, message: bytes | None = None) -> str:
        rules = self.rules()
        name = self.scanner.checkpoint_name(target, rules)
        annotation = self.fixture.directory / "tag-message"
        annotation.write_bytes(message if message is not None else self.scanner.checkpoint_message(rules))
        self.fixture.git(
            "-c", "tag.gpgsign=false", "tag", "-a", "--cleanup=verbatim", "-F", str(annotation), name, target,
        )
        return name

    def publish(self, name: str) -> None:
        # The upstream reference is simulated; only the synthetic local Git object is read.
        ref = "refs/tags/" + name
        self.upstream_refs[ref] = self.fixture.git("rev-parse", ref).decode().strip()

    def check(self, *arguments: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        argv = ["guard", "--repository", str(self.fixture.repository),
                "--policy", str(self.fixture.policy), *arguments]
        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.fixture.environment, clear=True),
            mock.patch.object(self.scanner, "official_checkpoint_refs", self.remote_checkpoints),
            mock.patch.object(self.scanner, "official_main_oid", self.remote_main),
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
            contextlib.redirect_stdout(output),
        ):
            code = self.scanner.main()
        return subprocess.CompletedProcess(arguments, code, output.getvalue())

    def check_push(self, *, tip: str | None = None) -> subprocess.CompletedProcess[str]:
        update = f"HEAD {tip or self.head()} refs/heads/main {'0' * 40}\n"
        return self.check("--all-history", "--pre-push-refs", "--use-checkpoints", stdin=update)

    def assert_commits(self, result: subprocess.CompletedProcess[str], count: int) -> None:
        self.fixture.outcome(result, 0)
        self.assertRegex(result.stdout, rf"\bcommits={count}\b")

    def test_matching_upstream_object_skips_only_inspected_ancestry(self) -> None:
        self.publish(self.tag(self.fixture.initial_commit))
        self.commit("Add new synthetic commit")
        self.assert_commits(self.check_push(), 1)
        self.remote_checkpoints.assert_called_once_with(self.fixture.repository.resolve(), self.rules())
        self.remote_checkpoints.reset_mock()
        self.assert_commits(self.check("--all-history"), 2)
        self.remote_checkpoints.assert_not_called()

    def test_same_name_and_commit_with_different_tag_object_requires_full_scan(self) -> None:
        target = self.deleted_violation()
        with mock.patch.dict(self.fixture.environment, GIT_COMMITTER_DATE="2025-01-01T00:00:00+00:00"):
            name = self.tag(target)
        self.publish(name)
        self.fixture.git("tag", "-d", name)
        with mock.patch.dict(self.fixture.environment, GIT_COMMITTER_DATE="2025-01-02T00:00:00+00:00"):
            self.assertEqual(self.tag(target), name)
        ref = "refs/tags/" + name
        self.assertNotEqual(self.fixture.git("rev-parse", ref).decode().strip(), self.upstream_refs[ref])
        self.fixture.outcome(self.check_push(), 1, "unknown-uuid")
        self.remote_checkpoints.assert_called_once()

    def test_local_annotation_cannot_be_used_when_upstream_has_no_tag(self) -> None:
        self.tag(self.deleted_violation())
        self.fixture.outcome(self.check_push(), 1, "unknown-uuid")
        self.remote_checkpoints.assert_called_once()

    def test_unavailable_upstream_requires_full_scan(self) -> None:
        self.publish(self.tag(self.deleted_violation()))
        self.remote_checkpoints.side_effect = self.scanner.InspectionError("synthetic-lookup-failure")
        self.fixture.outcome(self.check_push(), 1, "unknown-uuid")
        self.remote_checkpoints.assert_called_once()

    def test_lookup_uses_fixed_https_upstream_and_filters_rule_digest_locally(self) -> None:
        rules = "a" * 64
        ref = "refs/tags/" + self.scanner.checkpoint_name("1" * 40, rules)
        other = "refs/tags/" + self.scanner.checkpoint_name("2" * 40, "b" * 64)
        oid = "3" * 40
        remote = self.scanner.CHECKPOINT_REPOSITORY + ".git"
        response = f"{oid}\t{ref}\n{'4' * 40}\t{other}\n".encode("ascii")
        with mock.patch.object(self.scanner, "git", side_effect=[remote.encode("ascii"), response]) as git:
            self.assertEqual(self.scanner.official_checkpoint_refs(self.fixture.repository, rules), {ref: oid})
        self.assertEqual(git.call_count, 2)
        lookup = git.call_args
        self.assertEqual(lookup.args[-4:], (
            "ls-remote", "--refs", remote, "refs/tags/public-data-checkpoint-*",
        ))
        self.assertTrue(lookup.kwargs["verify_https"])

    def test_lookup_refuses_rewritten_upstream_and_ambiguous_listing(self) -> None:
        remote = self.scanner.CHECKPOINT_REPOSITORY + ".git"
        with mock.patch.object(self.scanner, "git", return_value=b"https://example.com/synthetic.git") as git:
            with self.assertRaisesRegex(self.scanner.InspectionError, "checkpoint-official-url-rewritten"):
                self.scanner.official_main_oid(self.fixture.repository)
            git.assert_called_once()
        duplicate = f"{'1' * 40}\trefs/heads/main\n".encode("ascii") * 2
        with mock.patch.object(self.scanner, "git", side_effect=[remote.encode("ascii"), duplicate]):
            with self.assertRaisesRegex(self.scanner.InspectionError, "checkpoint-invalid-official-refs"):
                self.scanner.official_main_oid(self.fixture.repository)

    def test_published_noncanonical_branch_requires_full_scan(self) -> None:
        target = self.deleted_violation()
        wrong_ref = self.scanner.checkpoint_message(self.rules()).replace(b"refs/heads/main", b"refs/heads/other")
        self.publish(self.tag(target, message=wrong_ref))
        self.fixture.outcome(self.check_push(), 1, "unknown-uuid")

    def test_checkpoint_annotations_receive_normal_scan(self) -> None:
        message = self.scanner.checkpoint_message(self.rules()) + self.fixture.identifier().encode("ascii")
        self.publish(self.tag(self.fixture.initial_commit, message=message))
        self.fixture.outcome(self.check_push(), 1, "unknown-uuid")

    def test_lightweight_tag_is_not_a_checkpoint(self) -> None:
        target = self.deleted_violation()
        name = self.scanner.checkpoint_name(target, self.rules())
        self.fixture.git("tag", name, target)
        self.publish(name)
        self.fixture.outcome(self.check_push(), 1, "unknown-uuid")

    def test_policy_change_and_local_terms_each_require_a_full_check(self) -> None:
        self.publish(self.tag(self.fixture.initial_commit))
        self.commit("Add new synthetic commit")
        terms = self.fixture.directory / "local-terms"
        terms.write_text("Independent forensic test value\n", encoding="utf-8")
        self.fixture.environment["EGAKUMI_PRIVATE_TERMS_FILE"] = str(terms)
        self.assert_commits(self.check_push(), 2)
        self.remote_checkpoints.assert_not_called()
        del self.fixture.environment["EGAKUMI_PRIVATE_TERMS_FILE"]
        self.fixture.policy_data["public_hosts"].append("synthetic.example.com")
        self.fixture.save_policy()
        self.assert_commits(self.check_push(), 2)
        self.remote_checkpoints.assert_not_called()

    def test_merge_checks_deleted_content_from_new_second_parent(self) -> None:
        self.publish(self.tag(self.fixture.initial_commit))
        self.fixture.git("branch", "side")
        self.commit("Add new synthetic main content")
        self.fixture.git("checkout", "--quiet", "side")
        self.deleted_violation()
        self.fixture.git("checkout", "--quiet", "main")
        self.fixture.git("merge", "--quiet", "--no-edit", "side")
        self.fixture.git("branch", "-d", "side")
        self.fixture.outcome(self.check_push(), 1, "unknown-uuid")

    def test_checkpoint_still_checks_fresh_refs_and_unreferenced_push_tip(self) -> None:
        self.publish(self.tag(self.fixture.initial_commit))
        self.fixture.git("tag", "-a", "-m", self.fixture.identifier(), "synthetic-release")
        self.fixture.outcome(self.check_push(), 1, "unknown-uuid")
        self.fixture.git("tag", "-d", "synthetic-release")
        detached_tip = self.deleted_violation()
        self.fixture.git("reset", "--hard", self.fixture.initial_commit)
        self.fixture.outcome(self.check_push(tip=detached_tip), 1, "unknown-uuid")

    def install_rules(self) -> str:
        policy_file = guard_tests.SCANNER.with_name("public-data-policy.json")
        shipped_policy = json.loads(policy_file.read_text(encoding="utf-8"))
        self.fixture.policy_data["literal_exceptions"] = [
            entry for entry in shipped_policy["literal_exceptions"]
            if self.scanner.SCANNER_PATH in entry.get("paths", [entry.get("path")])
        ]
        self.fixture.save_policy()
        self.fixture.stage(guard_tests.SCANNER.read_bytes(), self.scanner.SCANNER_PATH)
        self.fixture.stage(self.fixture.policy.read_bytes(), self.scanner.POLICY_PATH)
        return self.commit("Install synthetic fixture inspection rules")

    def test_issuer_is_idempotent_and_only_trusted_after_publication(self) -> None:
        commit = self.install_rules()
        self.remote_main.side_effect = None
        self.remote_main.return_value = commit
        result = self.check("--issue-checkpoint")
        self.assert_commits(result, 2)
        name = self.scanner.checkpoint_name(commit, self.rules())
        self.assertIn(f"public-data-guard: CHECKPOINT {name}", result.stdout)
        original = self.fixture.git("rev-parse", "refs/tags/" + name)
        self.assert_commits(self.check("--issue-checkpoint"), 2)
        self.assertEqual(self.fixture.git("rev-parse", "refs/tags/" + name), original)
        self.assert_commits(self.check_push(), 2)
        self.publish(name)
        self.assert_commits(self.check_push(), 0)
        self.assert_commits(self.check("--issue-checkpoint"), 0)
        self.assertEqual(self.fixture.git("rev-parse", "refs/tags/" + name), original)

    def test_issuer_does_not_overwrite_existing_different_tag(self) -> None:
        commit = self.install_rules()
        self.remote_main.side_effect = None
        self.remote_main.return_value = commit
        name = self.tag(commit, message=b"Different synthetic annotation\n")
        ref = "refs/tags/" + name
        original = self.fixture.git("rev-parse", ref)
        self.fixture.outcome(self.check("--issue-checkpoint"), 2)
        self.assertEqual(self.fixture.git("rev-parse", ref), original)

    def test_issuer_requires_local_main_and_revalidates_remote_tip(self) -> None:
        commit = self.install_rules()
        initial = self.fixture.initial_commit
        self.remote_main.side_effect = (initial, commit, initial)
        self.fixture.git("checkout", "--quiet", "-b", "contribution")
        self.fixture.outcome(self.check("--issue-checkpoint"), 2, "checkpoint-requires-local-main")
        self.remote_main.assert_not_called()
        self.fixture.git("checkout", "--quiet", "main")
        self.fixture.outcome(self.check("--issue-checkpoint"), 2, "checkpoint-local-main-does-not-match")
        self.fixture.outcome(self.check("--issue-checkpoint"), 2, "checkpoint-input-changed-during-inspection")
        self.assertEqual(self.fixture.git("tag", "--list"), b"")


if __name__ == "__main__":
    unittest.main()
