import copy
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from factory import ui_store
from factory.engine_stages import handle_pr_opening, handle_verifying
from factory.scm.github import EvidenceUploadError
from factory.states import State
from tests import test_ui_flow, ui_fixtures
from tests.test_engine_e2e import StubSCM


class TestDelivery(unittest.TestCase):
    def setUp(self):
        test_ui_flow.TestUIFlow.setUp(self)
        self.cfg.ui_evidence.embed_in_pr_body = True
        self.state = handle_verifying(self.ctx, self.state)
        self.state.state = State.PR_OPENING
        self.ctx.scm = StubSCM(Path(self.state.worktree_path))
        self.manifest = self.base + "/approved.json"
        self.picture = self.root / ui_store.read_json(self.root, self.manifest)["files"][0]["path"]

    def reject_before_push(self):
        with patch("factory.git_ops.push_branch") as push:
            result = handle_pr_opening(self.ctx, self.state)
            self.assertEqual(result.state, State.ESCALATED)
            push.assert_not_called()
            return result

    def test_swap_image(self):
        self.picture.write_bytes(ui_fixtures.png(99))
        self.assertIn("--reverify", self.reject_before_push().escalation.reason)
        self.assertEqual(self.ctx.scm.gist_uploads, [])

    def test_swap_parent(self):
        folder = self.picture.parent
        moved = folder.with_name("other")
        folder.rename(moved)
        folder.symlink_to(moved)
        self.reject_before_push()
        self.assertEqual(self.ctx.scm.gist_uploads, [])

    def test_swap_manifest(self):
        (self.root / self.manifest).write_text("{}")
        self.reject_before_push()
        self.assertEqual(self.ctx.scm.gist_uploads, [])

    def test_wrong_receipts(self):
        upload = self.ctx.scm.upload_evidence
        self.state.ui_evidence_gist_id = "known"
        for change in (
            lambda a: a[:-1],
            lambda a: [*a, a[0]],
            lambda a: [*a[:-1], a[0]],
            lambda a: [*a[:-1], replace(a[-1], commit_sha="a" * 40)],
            lambda a: [*a[:-1], replace(a[-1], gist_id="other")],
            lambda a: [*a[:-1], replace(a[-1], raw_url="https://example.com/x")],
            lambda a: [*a[:-1], replace(a[-1], raw_url=a[-1].raw_url.replace(a[-1].commit_sha, "main"))],
        ):
            with self.subTest(change=change):
                self.ctx.scm.upload_evidence = lambda *a, change=change, **kw: ("known", change(upload(*a, **kw)[1]))
                self.reject_before_push()
        self.ctx.scm.upload_evidence = lambda *a, **kw: ("other", upload(*a, **kw)[1])
        self.reject_before_push()
        self.assertEqual(self.state.ui_evidence_gist_id, "known")
        self.ctx.scm.upload_evidence = upload
        self.ctx.scm.upload_error_once = EvidenceUploadError("error", gist_id="other")
        self.reject_before_push()
        self.assertEqual(self.state.ui_evidence_gist_id, "known")

    def test_reordered_and_retry(self):
        from factory.ui_delivery import prepare_ui_section
        original = copy.deepcopy(self.state)
        ordered = prepare_ui_section(self.ctx, self.state)
        self.assertIn("<!-- factory-ui:start -->", ordered)
        self.assertEqual(ordered.count("<img "), 6)
        self.assertNotIn("panel pass", ordered)
        self.assertEqual(prepare_ui_section(self.ctx, self.store.load_state()), ordered)
        self.assertEqual(len(self.ctx.scm.gist_uploads), 1)
        self.ctx.scm = StubSCM(Path(self.state.worktree_path))
        upload = self.ctx.scm.upload_evidence

        def reverse(paths, **kwargs):
            self.assertEqual([p.read_bytes() for p in paths], [ui_fixtures.png(i) for i in range(6)])
            gid, assets = upload(paths, **kwargs)
            return gid, assets[::-1]

        self.ctx.scm.upload_evidence = reverse
        self.assertEqual(prepare_ui_section(self.ctx, original), ordered)

    def test_replace(self):
        from factory.ui_delivery import replace_ui_section
        old = "<!-- factory-ui:start -->\nold\n<!-- factory-ui:end -->"
        self.assertEqual(replace_ui_section("intro\n" + old + "\nnotes", ""), "intro\n\nnotes")
        legacy = '## UI 视觉验证证据\n\n### `image.png`\n<img src="url" alt="image.png" />\n'
        self.assertEqual(replace_ui_section("intro\n" + legacy, ""), "intro\n")

    def test_no_longer_triggered_cleans_old_section_from_checkpoint(self):
        from factory.engine_stages import handle_reverifying
        from factory.states import ReverifyOrigin
        with patch("factory.git_ops.push_branch"):
            state = handle_pr_opening(self.ctx, self.state)
            pr = self.ctx.scm.prs[state.pr_number]
            pr.body += "\nuser note"
            state.ui_evidence_gist_id = None
            state.state = State.REVERIFYING
            state.reverify_origin = ReverifyOrigin.RESOLVING
            self.ctx.intake.ui_touched = False
            state.ui_checkpoint["head_sha"] = "previous"
            with patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)), \
                    patch("factory.engine_stages._run_gates_and_redlines", return_value=(True, "", [], None)):
                out = handle_reverifying(self.ctx, state)
            self.assertEqual(out.state, State.REVIEWING)
            body = self.ctx.scm.prs[state.pr_number].body
            self.assertNotIn("<img ", body)
            self.assertTrue(body.endswith("user note"))
            self.assertEqual(len(self.ctx.scm.gist_uploads), 1)

    def test_disabled_still_checks_approval(self):
        from factory.ui_delivery import prepare_ui_section
        self.cfg.ui_evidence.embed_in_pr_body = False
        self.assertEqual(prepare_ui_section(self.ctx, self.state), "")
        self.stamp.unlink()
        self.reject_before_push()
        self.assertEqual(self.ctx.scm.gist_uploads, [])

    def test_multiple_old_sections(self):
        from factory.ui_delivery import replace_ui_section
        old = "<!-- factory-ui:start -->\nold\n<!-- factory-ui:end -->"
        self.assertEqual(replace_ui_section(old + "\nnotes\n" + old, ""), "\nnotes\n")

    def test_no_ui_does_not_query_pr_twice(self):
        self.ctx.intake.ui_touched = False
        self.state.ui_checkpoint = None
        with patch("factory.git_ops.push_branch"), patch.object(self.ctx.scm, "find_open_pr", return_value=None) as find:
            result = handle_pr_opening(self.ctx, self.state)
        self.assertEqual(result.state, State.REVIEWING)
        self.assertEqual(find.call_count, 1)

    def test_mixed_and_repeated_legacy_sections(self):
        from factory.ui_delivery import replace_ui_section
        marked = "<!-- factory-ui:start -->\nold\n<!-- factory-ui:end -->"
        legacy = '## UI 视觉验证证据\n\n### `image.png`\n<img src="url" alt="image.png" />\n'
        for first, second in [(legacy, legacy), (legacy, marked), (marked, legacy)]:
            body = "intro\n" + first + "\nnotes\n" + second + "\nend"
            self.assertEqual(replace_ui_section(body, ""), "intro\n\nnotes\n\nend")
            updated = replace_ui_section(body, "fresh")
            self.assertEqual(updated.count("fresh"), 1)
            self.assertNotIn("image.png", updated)
            self.assertNotIn("old", updated)

    def test_unexpected_update_receipt_blocks_resolve(self):
        from factory.engine_stages import handle_reverifying
        from factory.states import ReverifyOrigin
        with patch("factory.git_ops.push_branch"):
            state = handle_pr_opening(self.ctx, self.state)
            pr = self.ctx.scm.prs[state.pr_number]
            state.state = State.REVERIFYING
            state.reverify_origin = ReverifyOrigin.RESOLVING
            state.csr_post_push_resolve = {"id": "pending"}
            self.cfg.ui_evidence.embed_in_pr_body = False
            with patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)), \
                    patch("factory.engine_stages._run_gates_and_redlines", return_value=(True, "", [], None)), \
                    patch.object(self.ctx.scm, "create_or_update_pr", return_value=replace(pr, number=999)) as edit, \
                    patch("factory.engine_stages.run_csr_resolve_comments", return_value=(True, "", "")) as resolve:
                out = handle_reverifying(self.ctx, state)
            self.assertEqual(out.state, State.ESCALATED)
            resolve.assert_not_called()
            self.assertEqual(edit.call_args.kwargs["expected_pr"].number, pr.number)

    def test_open_retry_rejects_changed_head_or_body(self):
        with patch("factory.git_ops.push_branch"):
            opened = handle_pr_opening(self.ctx, self.state)
            pr = self.ctx.scm.prs[opened.pr_number]
            with patch.object(self.ctx.scm, "find_open_pr", return_value=replace(pr, head_sha="other")):
                stale = handle_pr_opening(self.ctx, self.state)
            self.assertEqual(stale.state, State.ESCALATED)
            self.assertEqual(self.ctx.scm.pr_update_calls, 0)
            edited = replace(pr, body="user edit")
            self.ctx.scm.prs[pr.number] = edited
            with patch.object(self.ctx.scm, "find_open_pr", side_effect=[pr, edited]):
                raced = handle_pr_opening(self.ctx, self.state)
            self.assertEqual(raced.state, State.ESCALATED)
            self.assertEqual(self.ctx.scm.prs[pr.number].body, "user edit")

    def test_receipt_must_match_head_and_body(self):
        with patch("factory.git_ops.push_branch"):
            opened = handle_pr_opening(self.ctx, self.state)
            pr = self.ctx.scm.prs[opened.pr_number]
            for changed in (replace(pr, body="stale"), replace(pr, head_sha="stale")):
                with self.subTest(changed=changed), patch.object(self.ctx.scm, "create_or_update_pr", return_value=changed):
                    out = handle_pr_opening(self.ctx, self.state)
                    self.assertEqual(out.state, State.ESCALATED)

    def test_new_pr_race_never_edits_unobserved_body(self):
        with patch("factory.git_ops.push_branch"):
            opened = handle_pr_opening(self.ctx, self.state)
            pr = self.ctx.scm.prs[opened.pr_number]
            pr.body = "new user note"
            with patch.object(self.ctx.scm, "find_open_pr", side_effect=[None, pr]):
                raced = handle_pr_opening(self.ctx, self.state)
            self.assertEqual(raced.state, State.ESCALATED)
            self.assertEqual(self.ctx.scm.prs[pr.number].body, "new user note")

    def test_reverify_without_original_number_never_creates(self):
        from factory.engine_stages import handle_reverifying
        from factory.states import ReverifyOrigin
        self.state.state = State.REVERIFYING
        self.state.reverify_origin = ReverifyOrigin.RESOLVING
        with patch("factory.git_ops.push_branch"), \
                patch("factory.engine_stages.commit_and_verify", return_value=(True, "title", "", [], None)), \
                patch("factory.engine_stages._run_gates_and_redlines", return_value=(True, "", [], None)):
            out = handle_reverifying(self.ctx, self.state)
        self.assertEqual(out.state, State.ESCALATED)
        self.assertEqual(self.ctx.scm.pr_create_calls, 0)

    def test_retry_pins_original_before_edit(self):
        from factory import machine
        from factory.scm.base import SCMError
        with patch("factory.git_ops.push_branch"):
            opened = handle_pr_opening(self.ctx, self.state)
            pr = self.ctx.scm.prs[opened.pr_number]
            pr.body = "manual"
            with patch.object(self.ctx.scm, "create_or_update_pr", side_effect=SCMError("offline")):
                paused = handle_pr_opening(self.ctx, self.state)
            self.assertEqual(paused.state, State.ESCALATED)
            self.assertEqual(machine.apply_resume(paused, self.cfg, reverify=True).state, State.VERIFYING)
            pr.state = "CLOSED"
            retry = self.store.load_state()
            self.assertEqual(handle_pr_opening(self.ctx, retry).state, State.ESCALATED)
            self.ctx.scm.prs[999] = replace(pr, state="OPEN", number=999)
            self.assertEqual(handle_pr_opening(self.ctx, machine.apply_resume(paused, self.cfg)).state, State.ESCALATED)
            self.assertEqual(self.ctx.scm.pr_update_calls, 0)

    def test_local_only_retry_preserves_notes_and_checks_version(self):
        self.cfg.ui_evidence.embed_in_pr_body = False
        with patch("factory.git_ops.push_branch"):
            opened = handle_pr_opening(self.ctx, self.state)
            pr = self.ctx.scm.prs[opened.pr_number]
            pr.body = "manual"
            self.assertEqual(handle_pr_opening(self.ctx, self.state).state, State.REVIEWING)
            self.assertEqual(self.ctx.scm.prs[pr.number].body, "manual")
            self.assertEqual(self.ctx.scm.pr_update_calls, 0)
            with patch.object(self.ctx.scm, "find_open_pr", return_value=replace(pr, head_sha="other")):
                self.assertEqual(handle_pr_opening(self.ctx, self.state).state, State.ESCALATED)

    def test_marker_quote_and_unpaired_markers(self):
        from factory.ui_delivery import replace_ui_section
        start, end = "<!-- factory-ui:start -->", "<!-- factory-ui:end -->"
        notes = f"引用 `{start}`\nmanual\n"
        self.assertEqual(replace_ui_section(notes + f"{start}\r\nold\r\n{end}", "new"), notes + "new")
        with patch("factory.git_ops.push_branch"):
            opened = handle_pr_opening(self.ctx, self.state)
            pr = self.ctx.scm.prs[opened.pr_number]
            for bad in [start, end, end+"\n"+start, f"{start}\n{start}\n{end}"]:
                pr.body = bad
                self.assertEqual(handle_pr_opening(self.ctx, self.state).state, State.ESCALATED)
            self.assertEqual(self.ctx.scm.pr_update_calls, 0)

    def test_changed_merge_base_blocks_upload(self):
        with patch("factory.git_ops.change_scope", return_value=("b"*40, [])):
            self.assertIn("--reverify", self.reject_before_push().escalation.reason)
        self.assertFalse(self.ctx.scm.gist_uploads)

    def test_create_receipt_rechecks_base(self):
        create = self.ctx.scm.create_or_update_pr

        def retarget(*args, **kwargs):
            return replace(create(*args, **kwargs), base_branch="other")

        with patch("factory.git_ops.push_branch"), patch.object(self.ctx.scm, "create_or_update_pr", retarget):
            out = handle_pr_opening(self.ctx, self.state)
        self.assertEqual(out.state, State.ESCALATED)
        self.assertEqual(out.escalation.code, "PR_BASE_MISMATCH")
        self.assertIsNone(out.pending_ui_pr_number)

    def test_create_body_mismatch_pins_number_before_retry(self):
        create = self.ctx.scm.create_or_update_pr

        def stale(*args, **kwargs):
            return replace(create(*args, **kwargs), body="stale")

        with patch("factory.git_ops.push_branch"):
            with patch.object(self.ctx.scm, "create_or_update_pr", stale):
                paused = handle_pr_opening(self.ctx, self.state)
            self.assertEqual(paused.state, State.ESCALATED)
            pr, = self.ctx.scm.prs.values()
            saved = self.store.load_state()
            self.assertEqual(saved.pending_ui_pr_number, pr.number)
            self.assertIsNone(saved.pr_number)
            pr.state = "CLOSED"
            retry = handle_pr_opening(self.ctx, saved)
            self.assertEqual(retry.escalation.code, "PR_QUERY_FAILED")
            self.assertEqual(len(self.ctx.scm.prs), 1)
