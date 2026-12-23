"""Protocol grammar and authority tests without network or Git."""

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import unittest

from tests._support import add_src_to_path

add_src_to_path()

from agent_squad.conventions import (  # noqa: E402
    DEFERRED_LINE,
    MERGE_INSTRUCTION,
    MERGE_WITHDRAWAL,
    allocate_id,
    approved_review_head,
    closes_issue,
    copied_task,
    decision_record,
    derive,
    is_deferred,
    is_note,
    parse_line,
    pr_footer,
    refuse_closing_reference,
    refuse_partial_closing,
    render_line,
    render_record,
    replace_section,
    review_findings,
    section,
    task_from_issue,
    unanchored_section,
    unanchored_text,
    validate_pr_body,
    validate_review_body,
    validate_section,
    with_submitted,
)
from agent_squad.forge import (  # noqa: E402
    Comment,
    Evidence,
    PullRequest,
    Review,
    ReviewState,
    Snapshot,
    ThreadState,
)
from agent_squad.initialization import (  # noqa: E402
    AgentSquadError,
    Configuration,
    Worktree,
)
from tests.forge_support import (  # noqa: E402
    TASK,
    REPORT,
    REVIEW,
    FINDING_BODY,
)

A, H, J = "a" * 40, "b" * 40, "c" * 40


def config() -> Configuration:
    return Configuration.from_dict(
        {
            "schema_version": 2,
            "forge": {"kind": "github", "owner": "org", "repo": "repo"},
            "implementer": {
                "agent_name": "implementer",
                "kind": "codex",
                "forge_account": "dev",
            },
            "reviewer": {
                "kind": "claude",
                "start_args": [],
                "forge_account": "reviewer",
            },
            "developer_accounts": ["human"],
            "base_branch": "main",
            "max_review_passes": 3,
            "merge_method": "merge",
            "worktree_root": ".agent-squad/worktrees",
            "scratch_root": ".agent-squad/review-scratch",
        }
    )


def evidence(ident: int, body: str, author: str = "reviewer") -> Evidence:
    return Evidence(
        ident,
        author,
        f"2026-01-01T00:{ident // 60:02d}:{ident % 60:02d}Z",
        body,
    )


def review(
    ident: int,
    verdict: str = "approved",
    *,
    head: str = H,
    state: str | None = None,
    findings: str = "none",
    author: str = "reviewer",
    fallback: str = "",
) -> Review:
    body = (
        render_line("review", pr=1, head=head, base=A, verdict=verdict)
        + "\n\n"
    )
    body += REVIEW.replace("## Findings\n\nnone", "## Findings\n\n" + findings)
    if fallback:
        body += "\n## Unanchored findings\n\n" + fallback
    return Review(
        evidence(ident, body, author),
        head,
        state
        or {
            "approved": ReviewState.APPROVED,
            "changes_requested": ReviewState.CHANGES_REQUESTED,
            "needs_human": ReviewState.COMMENTED,
        }[verdict],
    )


def root(
    ident: int = 11,
    *,
    fid: str = "REV-1",
    severity: str = "blocking",
    author: str = "reviewer",
) -> Comment:
    return Comment(
        evidence(
            ident,
            f"[{fid}][{severity}][tests] Finding\n\n" + FINDING_BODY,
            author,
        ),
        10,
        None,
        "example.py",
        2,
        None,
        "RIGHT",
    )


def reply(
    ident: int, body: str, *, author: str = "dev", root_id: int = 11
) -> Comment:
    return Comment(
        evidence(ident, body, author), 10, root_id, None, None, None, None
    )


def decision(
    ident: int,
    *,
    finding: str = "none",
    budget: int | None = None,
    body: str = "Scripted decision",
    author: str = "dev",
) -> Evidence:
    return evidence(
        ident,
        render_line("decision", finding=finding, budget=budget)
        + "\n\n"
        + body,
        author,
    )


def snapshot(
    *,
    reviews: tuple = (),
    comments: tuple = (),
    conversation: tuple = (),
    head: str = H,
    body: str = TASK + "\n" + REPORT,
    merged: bool = False,
    closed: bool = False,
) -> Snapshot:
    pr = PullRequest(
        evidence(1, body, "dev"),
        1,
        "Fixture",
        head,
        "issue-1",
        A,
        "main",
        "closed" if closed or merged else "open",
        merged,
        head if merged else None,
        "clean",
    )
    return Snapshot(
        pr, reviews, comments, conversation, (ThreadState(11, "T-11", True),),
        can_resolve_threads=True, can_read_thread_resolution=True,
        can_read_branch_rules=True,
    )


def derive_state(
    s: Snapshot,
    *,
    configuration: Configuration | None = None,
    local_head: str | None = None,
    missing_worktree: bool = False,
) -> dict:
    worktrees = (
        ()
        if missing_worktree
        else (
            Worktree(
                Path("/repo/issue"),
                local_head or s.pr.head,
                "refs/heads/issue-1",
            ),
        )
    )
    return derive(
        s,
        configuration or config(),
        worktrees,
        A,
        lambda a, b: a == b or a == A or (a == H and b == J),
        base_tip=A,
    )


class IssueTaskTests(unittest.TestCase):
    def issue(self, body: str, **overrides) -> dict:
        return dict(number=74, title="Keep exact wording", body=body,
                    state="open", is_pull_request=False) | overrides

    def test_heading_levels_and_line_endings_preserve_other_wording(
        self,
    ) -> None:
        body = "\r\n".join("#" * n + f" Heading {n}" for n in range(1, 7))
        task = task_from_issue(self.issue(body + "\r\nPlain text.\r\n"))
        expected = (
            '## Task\n\nThis Task is issue #74, "Keep exact wording", '
            'copied without rewording.\n\n'
            '### Heading 1\n### Heading 2\n#### Heading 3\n'
            '##### Heading 4\n###### Heading 5\n###### Heading 6\n'
            'Plain text.\n'
        )
        self.assertEqual(task, expected)
        self.assertEqual(validate_section(task, "Task"), task.strip())

    def test_fenced_headings_and_non_headings_are_copied_exactly(self) -> None:
        for marker in ("```", "~~~", "````", "~~~~"):
            with self.subTest(marker=marker):
                body = (
                    f"{marker}markdown\n# Literal\n## Literal\n"
                    f"{marker} not a closing fence\n## Still literal\n"
                    f"{marker}\n  ## Nested\n#\n#not-heading\n"
                    "####### not-heading\n    ## indented code\n"
                )
                task = task_from_issue(self.issue(body))
                self.assertTrue(task.endswith(body.replace(
                    "  ## Nested\n#\n", "  ### Nested\n###\n"
                )))
                validate_section(task, "Task")

    def test_fences_close_only_on_their_own_marker(self) -> None:
        for body, copied in (
            ("```\n~~~\n# inside\n```\n# after\n",
             "```\n~~~\n# inside\n```\n### after\n"),
            ("````\n```\n# inside\n````\n",
             "````\n```\n# inside\n````\n"),
            ("```x``` prose\n## Real\n", "```x``` prose\n### Real\n"),
        ):
            with self.subTest(body=body):
                task = task_from_issue(self.issue(body))
                self.assertTrue(task.endswith(copied))
                self.assertEqual(
                    section("## A\n\n" + body + "\n## B\n\nb\n", "B"),
                    "## B\n\nb",
                )

    def test_unclosed_fence_ends_with_the_copied_issue(self) -> None:
        for body, copied in (
            ("Logs:\n```\n## boom\n", "Logs:\n```\n## boom\n```\n"),
            ("~~~~\n# boom", "~~~~\n# boom\n~~~~\n"),
            ("```", "```\n```\n"),
        ):
            with self.subTest(body=body):
                task = task_from_issue(self.issue(body))
                self.assertTrue(task.endswith(copied))
                validate_pr_body(task + "\n\n" + REPORT)
                self.assertEqual(
                    section(task + "\n\n" + REPORT, "Implementation report"),
                    REPORT.strip(),
                )

    def test_closed_pull_request_and_empty_body_are_refused(self) -> None:
        for overrides, message in (
            ({"state": "closed"}, "open issue"),
            ({"is_pull_request": True}, "not a pull request"),
            ({"body": " \r\n"}, "must not be empty"),
        ):
            with self.subTest(overrides=overrides):
                issue = self.issue("Requirements") | overrides
                with self.assertRaisesRegex(AgentSquadError, message):
                    task_from_issue(issue)


class PartialDeliveryTests(unittest.TestCase):
    """#146: Closes or Ref after the report, and the closing-keyword guard."""

    UPDATED = REPORT.replace("Scripted fixture.", "Updated.")

    def body(self, footer: str, report: str = REPORT) -> str:
        return TASK + "\n" + report + "\n" + footer

    def test_replacements_keep_either_footer_and_never_swap_it(self) -> None:
        for word, other in (("Closes", "Ref"), ("Ref", "Closes")):
            for tail in ("", "\n## Notes\n\nKeep this.\n"):
                with self.subTest(word=word, tail=bool(tail)):
                    body = self.body(f"{word} #42\n" + tail)
                    replaced = replace_section(
                        body, "Implementation report", self.UPDATED
                    )
                    self.assertEqual(
                        replaced,
                        TASK + "\n" + self.UPDATED.strip()
                        + f"\n\n{word} #42\n" + tail,
                    )
                    self.assertNotIn(f"{other} #42", replaced)
                    task = replace_section(
                        body, "Task", TASK.replace("Exercise", "Amend")
                    )
                    self.assertTrue(task.endswith(f"\n{word} #42\n" + tail))
                    self.assertNotIn(f"{other} #42", task)

    def test_footer_is_the_last_reference_line_after_the_report(self) -> None:
        # A reference line inside the report is content, not the footer.
        report = REPORT.replace(
            "### Scope\n\nScripted fixture.",
            "### Scope\n\nClosing another issue:\n\nCloses #12\n\nRef #7",
        )
        body = self.body("Ref #42\n", report)
        footer = pr_footer(body)
        self.assertEqual((footer["word"], footer["issue"]), ("Ref", "42"))
        self.assertFalse(closes_issue(body))
        replaced = replace_section(body, "Implementation report", REPORT)
        self.assertEqual(replaced, self.body("Ref #42\n"))
        # A reference line in the Task is not a footer.
        task = TASK + "\nCloses #42\n"
        self.assertIsNone(pr_footer(task + "\n" + REPORT))

    def test_closes_issue_is_true_false_or_null_from_the_footer(self) -> None:
        for body, expected in (
            (self.body("Closes #42\n"), True),
            (self.body("Ref #42\n"), False),
            (self.body("Ref #42  \n\n"), False),
            (self.body(""), None),
            (self.body("Fixes #42\n"), None),
            (self.body("closes #42\n"), None),
            (self.body("Closes #042\n"), None),
            (TASK + "\nCloses #42\n\n" + REPORT, None),
            (TASK + REPORT + "\nCloses #42\n" + REPORT, None),
        ):
            with self.subTest(body=body[-40:]):
                self.assertIs(closes_issue(body), expected)
                self.assertIs(
                    derive_state(snapshot(body=body))["closes_issue"],
                    expected,
                )

    def test_closing_keyword_before_the_own_issue_is_refused(self) -> None:
        for text in (
            "Closes #42", "closes #42", "CLOSES #42", "Closes: #42",
            "close #42", "closed #42", "Fix #42", "fixes: #42",
            "FIXED #42", "resolve #42", "Resolves #42", "rEsOlVeD:#42",
            "Fixes  #42.", "This PR fixes #42 in part.", "(fixes #42)",
            "Closes #042", "Closes:\n#42", "Closes : #42",
            # Broader than the forges, which need a separator after #42.
            "Closes #42a1",
        ):
            with self.subTest(text=text):
                with self.assertRaisesRegex(
                    AgentSquadError, "must not close issue #42"
                ):
                    refuse_closing_reference(
                        "## Task\n\nPrefix.\n" + text + "\n", 42, "Task"
                    )
        for text in (
            "Closes #43", "Closes #421", "Closes #4", "Ref #42",
            "Part of #42", "closing #42", "Closes issue #42",
            "prefix #42", "unfixed #42", "fixture #42",
        ):
            with self.subTest(text=text):
                refuse_closing_reference(text, 42, "Task")
        with self.assertRaisesRegex(
            AgentSquadError,
            r"the Implementation report names it after a closing keyword"
            r' on line 3 \("Fixes: #42"\)',
        ):
            refuse_closing_reference(
                "One\nTwo\nThe change Fixes:\n  #42.", 42,
                "Implementation report",
            )

    def test_guard_applies_only_while_the_footer_is_ref(self) -> None:
        text = "## Task\n\nThis fixes #42 for now.\n"
        with self.assertRaisesRegex(AgentSquadError, "issue #42"):
            refuse_partial_closing(self.body("Ref #42\n"), text, "Task")
        refuse_partial_closing(self.body("Closes #42\n"), text, "Task")
        refuse_partial_closing(self.body(""), text, "Task")
        # The guard reads the issue number from the footer itself.
        refuse_partial_closing(self.body("Ref #43\n"), text, "Task")


class StandingMergeTests(unittest.TestCase):
    def test_merge_requires_current_approval_and_no_active_stop(self) -> None:
        instruction = decision(11, body=MERGE_INSTRUCTION)
        stop = evidence(5, render_line("stop", head=H, reason="scope"))
        for reviews, conversation, expected in (
            ((), (instruction,), "launch_review"),
            ((review(10, head=J),), (instruction,), "launch_review"),
            ((review(10),), (stop, instruction), "approved"),
        ):
            with self.subTest(expected=expected, reviews=reviews):
                state = derive_state(snapshot(
                    reviews=reviews, conversation=conversation))
                self.assertIsNotNone(state["merge_instruction"])
                self.assertEqual(state["next_action"], expected)
                if stop in conversation:
                    self.assertTrue(state["gates"]["stopped"])
                    self.assertTrue(state["approval"]["approved"])

    def test_record_withdraw_and_record_again(self) -> None:
        recorded = decision(2, body=MERGE_INSTRUCTION + '\n\n> Start #1.')
        withdrawn = decision(11, body=MERGE_WITHDRAWAL)
        for conversation, expected in (
            ((), "approved"),
            ((recorded,), "merge"),
            ((recorded, withdrawn), "approved"),
            ((recorded, withdrawn, decision(12, body=MERGE_INSTRUCTION)),
             "merge"),
        ):
            with self.subTest(expected=expected, count=len(conversation)):
                state = derive_state(snapshot(
                    reviews=(review(10),), conversation=conversation))
                self.assertEqual(state["next_action"], expected)
                self.assertEqual(state["general_decisions"], [])
                if expected == "merge":
                    self.assertEqual(state["merge_instruction"], {
                        "id": conversation[-1].id, "author": "dev",
                        "created_at": conversation[-1].created_at,
                    })
                else:
                    self.assertIsNone(state["merge_instruction"])

    def test_stop_and_amendment_cancel_until_recorded_again(self) -> None:
        stop = evidence(12, render_line("stop", head=H, reason="design"))
        amendment = decision(12, body="Amend.\n\n## Task\n\nNew task.")
        for event in (stop, amendment):
            with self.subTest(event=event.body):
                conversation = (decision(2, body=MERGE_INSTRUCTION), event,
                                decision(13, body="Continue as decided."))
                state = derive_state(snapshot(
                    reviews=(review(10), review(14)),
                    conversation=conversation))
                self.assertIsNone(state["merge_instruction"])
                self.assertEqual(state["next_action"], "approved")
                state = derive_state(snapshot(
                    reviews=(review(10), review(14)),
                    conversation=(*conversation,
                                  decision(15, body=MERGE_INSTRUCTION))))
                self.assertEqual(state["next_action"], "merge")

    def test_neither_directive_lifts_stop_or_resolves_human_decision(
        self,
    ) -> None:
        for directive in (MERGE_INSTRUCTION, MERGE_WITHDRAWAL):
            with self.subTest(directive=directive):
                stopped = derive_state(snapshot(
                    reviews=(review(10),), conversation=(
                        evidence(11, render_line(
                            "stop", head=H, reason="judgement")),
                        decision(12, body=directive))))
                self.assertTrue(stopped["gates"]["stopped"])
                self.assertEqual(stopped["next_action"], "stopped")
                needs = derive_state(snapshot(
                    reviews=(review(10, "needs_human"),),
                    conversation=(decision(12, body=directive),)))
                self.assertTrue(needs["gates"]["needs_decision"])
                self.assertEqual(needs["next_action"], "needs_decision")
                thread = derive_state(snapshot(
                    reviews=(review(10, findings="REV-1 [optional] Finding"),),
                    comments=(root(severity="optional"), reply(
                        12, "DISPOSITION needs-human\nChoose.")),
                    conversation=(decision(13, body=directive),)))
                self.assertTrue(thread["gates"]["needs_decision"])
                self.assertNotEqual(thread["next_action"], "merge")

    def test_unauthorized_and_combined_decisions_have_no_effect(self) -> None:
        for directive in (MERGE_INSTRUCTION, MERGE_WITHDRAWAL):
            for kwargs in (
                {"author": "stranger"}, {"budget": 9},
                {"body": directive + "\n\n## Task\n\nSneaky task."},
                {"body": directive + "\nbudget=9"},
                {"finding": "REV-1"},
            ):
                with self.subTest(directive=directive, kwargs=kwargs):
                    invalid = decision(11, **({"body": directive} | kwargs))
                    state = derive_state(snapshot(
                        reviews=(review(10),), conversation=(invalid,)))
                    self.assertEqual(state["next_action"], "approved")
                    self.assertIsNone(state["merge_instruction"])
                    self.assertEqual(state["decisions"], [])
                    self.assertEqual(state["budget"]["effective"], 3)
                    self.assertEqual(state["effective_task"], TASK.strip())
                    self.assertIn(state["diagnostics"][0]["kind"],
                                  ("malformed", "unauthorized"))

    def test_developer_can_record_and_only_latest_review_hold_applies(
        self,
    ) -> None:
        held = review(10)
        held = replace(held, evidence=replace(
            held.evidence, body=held.evidence.body +
            "\n## Merge hold\n\nItem 3: changes merge authority.\n"))
        instruction = decision(2, body=MERGE_INSTRUCTION, author="human")
        state = derive_state(snapshot(
            reviews=(held,), conversation=(instruction,)))
        self.assertEqual(state["next_action"], "approved")
        self.assertTrue(state["approval"]["approved"])
        self.assertEqual(state["merge_hold"], {
            "review_id": 10, "text": "Item 3: changes merge authority.",
            "released": False, "release": None})
        state = derive_state(snapshot(
            reviews=(held, review(11)), conversation=(instruction,)))
        self.assertEqual(state["next_action"], "merge")
        self.assertIsNone(state["merge_hold"])

    def test_optional_dispositions_come_before_merge(self) -> None:
        state = derive_state(snapshot(
            reviews=(review(10, findings="REV-1 [optional] Finding"),),
            comments=(root(severity="optional"),),
            conversation=(decision(2, body=MERGE_INSTRUCTION),)))
        self.assertEqual(state["next_action"], "address_findings")
        self.assertTrue(state["approval"]["approved"])

    def test_pr92_disposition_then_developer_withdrawal(self) -> None:
        # Notifications are not Snapshot authority. This history tests the
        # recorded protocol events, not who actually requested a decision.
        history = snapshot(
            reviews=(review(10, findings="REV-1 [optional] Finding"),),
            comments=(root(severity="optional"),),
            conversation=(decision(2, body=MERGE_INSTRUCTION),))
        state = derive_state(history)
        self.assertEqual(state["next_action"], "address_findings")
        self.assertTrue(state["approval"]["approved"])
        self.assertIsNone(state["merge_hold"])
        instruction = state["merge_instruction"]
        self.assertIsNotNone(instruction)

        history = replace(history, comments=(*history.comments, reply(
            12, "DISPOSITION rejected\nNot pursued: optional polish.")))
        state = derive_state(history)
        self.assertEqual(state["next_action"], "merge")
        self.assertTrue(state["approval"]["approved"])
        self.assertIsNone(state["merge_hold"])
        self.assertEqual(state["merge_instruction"], instruction)

        # Model a separate Developer request recorded by the Implementer.
        history = replace(history, conversation=(
            *history.conversation, decision(
                13, body=MERGE_WITHDRAWAL +
                '\n\nThe Developer instructed:\n'
                '> Withdraw merge authority.')))
        state = derive_state(history)
        self.assertEqual(state["next_action"], "approved")
        self.assertTrue(state["approval"]["approved"])
        self.assertIsNone(state["merge_hold"])
        self.assertIsNone(state["merge_instruction"])

    def test_merge_hold_section_requires_content_and_correct_position(
        self,
    ) -> None:
        hold = "## Merge hold\n\nTask: Developer review required.\n\n"
        self.assertEqual(validate_review_body(REVIEW + "\n" + hold), [])
        self.assertEqual(validate_review_body(
            REVIEW + "\n" + hold + "## Standards\n\nok\n"), [])
        for body in (
            hold + REVIEW,
            REVIEW.replace("## Findings", hold + "## Findings"),
            REVIEW + "\n## Merge hold\n\n",
            REVIEW + "\n## Standards\n\nok\n\n" + hold,
            REVIEW + "\n## Evidence\n\nProof.\n\n" + hold,
        ):
            with self.subTest(body=body):
                with self.assertRaises(AgentSquadError):
                    validate_review_body(body)


def record(kind: str, recommendation: str = "followed") -> str:
    return f"Decision record: kind={kind} recommendation={recommendation}"


def held(ident: int) -> Review:
    value = review(ident)
    return replace(value, evidence=replace(
        value.evidence, body=value.evidence.body +
        "\n## Merge hold\n\nItem 3: changes merge authority.\n"))


class DecisionRecordTests(unittest.TestCase):
    """#147: the record line under the unchanged DECISION header."""

    def test_each_kind_reads_back_and_other_prose_is_unknown(self) -> None:
        for kind, finding, budget, task in (
            ("finding", "REV-1", None, None),
            ("task-approval", "none", None, None),
            ("task-amendment", "none", None, "## Task\n\nNew."),
            ("continuation", "none", 4, None),
            ("continuation", "none", None, None),
            ("budget", "none", 4, None),
            ("hold-release", "none", None, None),
            ("answer", "none", 4, None),
            ("answer", "none", None, None),
            ("closing-pass", "none", 5, None),
        ):
            for recommendation in ("followed", "changed", "none"):
                with self.subTest(kind=kind, budget=budget,
                                  recommendation=recommendation):
                    line = render_record(kind, recommendation)
                    self.assertEqual(line, record(kind, recommendation))
                    self.assertEqual(
                        decision_record(line + "\n\nWhy.", finding, budget,
                                        task),
                        (kind, recommendation, None))
        for prose in ("Hand-written decision.", "", "Decided: kind=answer",
                      "> Decision record: kind=answer recommendation=none"):
            with self.subTest(prose=prose):
                self.assertEqual(decision_record(prose, "none", None, None),
                                 ("unknown", "unknown", None))
        for prose in (MERGE_INSTRUCTION, MERGE_WITHDRAWAL + "\n\n> Stop."):
            with self.subTest(prose=prose):
                self.assertEqual(decision_record(prose, "none", None, None),
                                 ("merge-instruction", None, None))
        for kind, recommendation in (("approach", "followed"),
                                     ("answer", "unknown"), ("", "none")):
            with self.subTest(kind=kind, recommendation=recommendation):
                with self.assertRaises(AgentSquadError):
                    render_record(kind, recommendation)

    def test_malformed_or_contradicting_lines_are_unknown_with_a_reason(
        self,
    ) -> None:
        for prose in (
            "Decision record: kind=approach recommendation=followed",
            "Decision record: kind=answer recommendation=agreed",
            "Decision record: kind=answer",
            "Decision record: kind=answer recommendation=none ",
            "Decision record:  kind=answer recommendation=none",
            "Decision record kind=answer recommendation=none",
            "Decision record: recommendation=none kind=answer",
            "**Decision record: kind=answer recommendation=none**",
            "`Decision record: kind=answer recommendation=none`",
        ):
            with self.subTest(prose=prose):
                kind, recommendation, problem = decision_record(
                    prose + "\n\nWhy.", "none", None, None)
                self.assertEqual((kind, recommendation),
                                 ("unknown", "unknown"))
                self.assertIn("malformed decision record line", problem)
        for kind, finding, budget, task, reason in (
            ("finding", "none", None, None, "requires a specific finding"),
            ("answer", "REV-1", None, None, "is kind finding, not answer"),
            ("task-amendment", "none", None, None,
             "requires the amended Task"),
            ("answer", "none", None, "## Task\n\nNew.",
             "is kind task-amendment, not answer"),
            ("hold-release", "none", None, "## Task\n\nNew.",
             "is kind task-amendment, not hold-release"),
            ("budget", "none", None, None, "requires budget="),
            ("hold-release", "none", 4, None, "carries no budget="),
            ("task-approval", "none", 4, None, "carries no budget="),
            # A closing pass carries budget=, is general, and amends
            # nothing (#197).
            ("closing-pass", "none", None, None,
             "kind closing-pass requires budget="),
            ("closing-pass", "REV-1", 5, None,
             "is kind finding, not closing-pass"),
            ("closing-pass", "none", 5, "## Task\n\nNew.",
             "is kind task-amendment, not closing-pass"),
        ):
            with self.subTest(kind=kind, finding=finding, budget=budget):
                self.assertEqual(
                    decision_record(record(kind), finding, budget, task)[:2],
                    ("unknown", "unknown"))
                self.assertIn(reason, decision_record(
                    record(kind), finding, budget, task)[2])

    def test_unanchored_findings_are_bounded_by_markers(self) -> None:
        # REV-1 of PR #204: an entry is the exact text between its marker
        # and the next, whatever the text holds.
        first = "[REV-1][optional][spec] First"
        second = "[REV-2][blocking][spec] Second"
        separators = "\x0b\x0c\r\x1c\x1d\x1e\x85  "
        roots = [
            ("REV-1", first + "\n\nBody" + "".join(
                f" a{c}b" for c in separators
            ) + "\n\n```\n" + second + "\n```\n\nAfter.  \n\n"
             "## Unanchored findings\n\n"
             "<!-- agent-squad entry=REV-2 key=7 -->\n\n```\nleft open"),
            ("REV-2", second + "\n\n## Merge hold\n\nNot one.\n\n"
             + first + "\n\n## Summary\n\nStill text."),
        ]
        formal = (
            "## Summary\n\nS.\n\n## Verified dispositions\n\nnone\n\n"
            "## Findings\n\nREV-1 [optional] First\n"
            "REV-2 [blocking] Second\n\n"
        )
        body = formal + unanchored_section(roots)
        self.assertIn("<!-- agent-squad entry=REV-1 key=1 -->\n", body)
        self.assertTrue(body.endswith("\n\n<!-- agent-squad end key=1 -->"))
        self.assertEqual(
            [f["finding"] for f in validate_review_body(body)],
            ["REV-1", "REV-2"])
        self.assertIsNone(section(body, "Merge hold", "Unanchored findings"))
        self.assertEqual(unanchored_text(body), dict(roots))
        # A root holding a marker line of a key moves the markers to the
        # next key, and the marker line stays entry text.
        for marker in ("<!-- agent-squad end key=1 -->\r",
                       "<!-- agent-squad entry=REV-1 key=1 -->"):
            quoting = [
                roots[0], ("REV-2", roots[1][1] + "\n" + marker + "\nTail.")
            ]
            body = formal + unanchored_section(quoting)
            self.assertIn("<!-- agent-squad end key=2 -->", body)
            self.assertEqual(unanchored_text(body), dict(quoting))
        # A carriage return the forge drops before a line feed still makes
        # a marker line.
        quoting = [roots[0], ("REV-2", roots[1][1] + "\n"
                              "<!-- agent-squad end key=1 -->\r\r\nTail.")]
        body = formal + unanchored_section(quoting)
        self.assertIn("<!-- agent-squad end key=2 -->", body)
        self.assertEqual(unanchored_text(body.replace("\r\n", "\n")),
                         {k: v.replace("\r\n", "\n") for k, v in quoting})
        self.assertEqual(unanchored_section([]), "## Unanchored findings\n\n")
        body = formal + unanchored_section(roots)
        for broken in (
            body.replace("entry=REV-2", "entry=REV-1"),
            body.replace("entry=REV-2", "entry=REV-3"),
            body + "\n\nMore.",
            body.replace("<!-- agent-squad end key=1 -->", ""),
        ):
            with self.assertRaises(AgentSquadError):
                unanchored_text(broken)
        # Before that section the formal sections are validated as before.
        with self.assertRaisesRegex(AgentSquadError, "out of order"):
            validate_review_body(body.replace(
                "## Unanchored findings", "## Unknown\n\nX.\n\n"
                "## Unanchored findings"))

    def test_unanchored_findings_without_markers_read_as_before(
        self,
    ) -> None:
        # Sections that releases before 0.10.0 wrote are read as they read
        # them, so roots copied from them still match (REV-1 of PR #204).
        first = "[REV-1][optional][spec] First"
        second = "[REV-2][blocking][spec] Second"
        body = (
            "## Summary\n\nS.\n\n## Verified dispositions\n\nnone\n\n"
            "## Findings\n\nREV-1 [optional] First\n"
            "REV-2 [blocking] Second\n\n## Unanchored findings\n\n"
            + first + "\n\nOne two.\n\n```\n" + second + "\n```\n\n"
            "Rest.\n\n## Merge hold\n\nText.\n\n"
            "[REV-9][optional][spec] Other\n\nMore.\n"
        )
        self.assertIsNone(section(body, "Merge hold", "Unanchored findings"))
        self.assertEqual(unanchored_text(body), {
            "REV-1": first + "\n\nOne\ntwo.\n\n```",
            "REV-2": second + "\n```\n\nRest.\n\n## Merge hold\n\nText.",
            "REV-9": "[REV-9][optional][spec] Other\n\nMore.",
        })
        with self.assertRaisesRegex(AgentSquadError, "duplicate Unanchored"):
            unanchored_text(body + "\n" + first + "\n\nAgain.\n")

    def test_a_deferred_finding_has_the_fixed_line_first(self) -> None:
        # #197: the first non-empty line after the finding line, exactly.
        line = "[REV-4][optional][tests] Title"
        for severity, text, expected in (
            ("optional", f"{line}\n\n{DEFERRED_LINE}\n\nBody.", True),
            ("optional", f"{line}\r\n\r\n{DEFERRED_LINE}\r\n\r\nBody.",
             True),
            ("optional", f"{line}\n{DEFERRED_LINE}", True),
            ("optional", f"{line}\n \n\t\n{DEFERRED_LINE}\nBody.", True),
            ("blocking", f"{line}\n\n{DEFERRED_LINE}\n\nBody.", False),
            ("optional", f"{line}\n\nBody.\n\n{DEFERRED_LINE}", False),
            ("optional", f"{line}\n\n**{DEFERRED_LINE}**\n\nBody.", False),
            ("optional", f"{line}\n\n {DEFERRED_LINE}\n\nBody.", False),
            ("optional", f"{line}\n\n{DEFERRED_LINE} Really.", False),
            ("optional", f"{DEFERRED_LINE}\n\nBody.", False),
            ("optional", line, False),
            ("optional", "", False),
            ("optional", None, False),
        ):
            with self.subTest(severity=severity, text=text):
                self.assertIs(is_deferred(severity, text), expected)

    def test_only_pr_creates_issue_copy_counts_as_copied(self) -> None:
        issue = dict(number=74, title="Keep {exact} wording", body="Build.",
                     state="open", is_pull_request=False)
        self.assertTrue(copied_task(task_from_issue(issue)))
        two_lines = task_from_issue(issue | {"title": "First\r\nsecond"})
        self.assertTrue(copied_task(two_lines))
        self.assertFalse(copied_task(TASK))
        self.assertFalse(copied_task(
            "## Task\n\nThis Task is issue #74, drafted from it.\n"))

    def test_records_lift_no_gate_and_are_no_design_decision(self) -> None:
        stop = evidence(11, render_line("stop", head=H, reason="judgement"))
        for kind in ("task-approval", "hold-release"):
            with self.subTest(kind=kind):
                entry = decision(12, body=record(kind) + "\n\n> Released.")
                stopped = derive_state(snapshot(
                    reviews=(held(10),), conversation=(stop, entry)))
                self.assertTrue(stopped["gates"]["stopped"])
                self.assertEqual(stopped["next_action"], "stopped")
                self.assertEqual(stopped["general_decisions"], [])
                self.assertEqual(stopped["decisions"][0]["kind"], kind)
                needs = derive_state(snapshot(
                    reviews=(review(10, "needs_human"),),
                    conversation=(entry,)))
                self.assertTrue(needs["gates"]["needs_decision"])
                self.assertEqual(needs["next_action"], "needs_decision")
        for body in (record("continuation") + "\n\nGo on.",
                     "Written by hand: go on.",
                     "Decision record: kind=go recommendation=none\n\nOn."):
            with self.subTest(body=body):
                state = derive_state(snapshot(
                    reviews=(review(10),),
                    conversation=(stop, decision(12, body=body))))
                self.assertFalse(state["gates"]["stopped"])
                self.assertEqual(
                    [d["id"] for d in state["general_decisions"]], [12])
                malformed = [d for d in state["diagnostics"]
                             if d["kind"] == "malformed_decision_record"]
                self.assertEqual(len(malformed), "kind=go" in body)
        state = derive_state(snapshot(
            reviews=(review(10, "needs_human"),),
            conversation=(decision(12, body=record("answer") + "\n\nA."),)))
        self.assertFalse(state["gates"]["needs_decision"])

    def test_stale_task_repair_repeats_the_amendment_options(self) -> None:
        for body, recommendation in (
            (record("task-amendment", "changed") + "\n\n> Amend.",
             "changed"),
            ("Written by hand: amend.", "<followed|changed|none>"),
        ):
            with self.subTest(recommendation=recommendation):
                state = derive_state(snapshot(conversation=(decision(
                    12, body=body + "\n\n## Task\n\nAmended objective."),)))
                self.assertTrue(state["task_body_stale"])
                [stale] = [d for d in state["diagnostics"]
                           if d["kind"] == "task_body_stale"]
                self.assertEqual(
                    stale["repair"],
                    "agent-squad decision post --as implementer --pr 1"
                    " --finding none --kind task-amendment"
                    f" --recommendation {recommendation}"
                    " --task <same-task-file> --body <decision-file>")

    def test_hold_is_released_only_by_a_newer_release(self) -> None:
        release = decision(12, body=record("hold-release") + "\n\n> Merge.")
        state = derive_state(snapshot(
            reviews=(held(10),), conversation=(release,)))
        self.assertEqual(state["merge_hold"], {
            "review_id": 10, "text": "Item 3: changes merge authority.",
            "released": True, "release": {
                "id": 12, "author": "dev", "created_at": release.created_at,
            }})
        self.assertEqual(state["next_action"], "approved")
        for conversation in (
            (decision(9, body=record("hold-release") + "\n\nEarly."),),
            (decision(12, body="Hold released, written by hand."),),
            (decision(12, body=record("answer") + "\n\nMerge it."),),
            (decision(12, body=MERGE_INSTRUCTION),),
            (decision(12, budget=4, body=record("hold-release") + "\n\nM."),),
        ):
            with self.subTest(body=conversation[0].body):
                hold = derive_state(snapshot(
                    reviews=(held(10),), conversation=conversation,
                ))["merge_hold"]
                self.assertEqual((hold["released"], hold["release"]),
                                 (False, None))
        later = derive_state(snapshot(
            reviews=(held(10), held(13)), conversation=(release,)))
        self.assertEqual(later["merge_hold"]["review_id"], 13)
        self.assertFalse(later["merge_hold"]["released"])
        self.assertIsNone(derive_state(snapshot(
            reviews=(held(10), review(13)), conversation=(release,)
        ))["merge_hold"])


STOPPED_REASON = "STOPPED is newer than the latest ordinary general DECISION"


def on_finding(ident: int, *, author: str = "dev", line: bool = True,
               fid: str = "REV-1") -> Evidence:
    """A decision on one finding, with or without its record line."""
    text = "> Developer: leave it out of this PR."
    return decision(ident, finding=fid, author=author,
                    body=record("finding") + "\n\n" + text if line else text)


def general(ident: int, kind: str) -> Evidence:
    """An ordinary general decision of ``kind``; ``hand`` has no line."""
    quote = "\n\n> Developer: go on."
    if kind == "hand":
        return decision(ident, body="Written by hand: go on.")
    if kind == "task-amendment":
        return decision(ident, body=record(kind) + quote
                        + "\n\n## Task\n\nNew task.")
    budget = 5 if kind in ("closing-pass", "budget") else None
    return decision(ident, budget=budget, body=record(kind) + quote)


class FindingDecisionStopTests(unittest.TestCase):
    """#214: only an ordinary general decision lifts a stop."""

    def stop(self, ident: int, reason: str = "budget") -> Evidence:
        return evidence(ident, render_line("stop", head=H, reason=reason))

    def state(self, *conversation: Evidence, reviews: tuple = ()) -> dict:
        return derive_state(snapshot(
            reviews=reviews or (review(
                10, "changes_requested",
                findings="REV-1 [blocking] Finding"),),
            comments=(root(9),), conversation=conversation))

    def test_a_decision_on_a_finding_lifts_no_stop(self) -> None:
        for name, decisions, kinds in (
            ("record line", (on_finding(12),), ["finding"]),
            ("no line, Implementer account",
             (on_finding(12, line=False),), ["unknown"]),
            ("no line, Developer account",
             (on_finding(12, author="human", line=False),), ["unknown"]),
            ("two findings",
             (on_finding(12), on_finding(13, fid="REV-2", line=False)),
             ["finding", "unknown"]),
        ):
            with self.subTest(name=name):
                state = self.state(self.stop(11), *decisions)
                # Each decision is read and listed, not dropped.
                self.assertEqual(
                    [(d["id"], d["kind"]) for d in state["decisions"]],
                    [(d.id, k) for d, k in zip(decisions, kinds)])
                self.assertEqual(state["general_decisions"], [])
                self.assertEqual(state["diagnostics"], [])
                self.assertTrue(state["gates"]["stopped"])
                self.assertEqual(state["next_action"], "stopped")
                self.assertEqual(state["reasons"], [STOPPED_REASON])

    def test_an_older_general_decision_lifts_no_newer_stop(self) -> None:
        for kind in ("continuation", "closing-pass", "hand"):
            for name, conversation in (
                ("before the stop",
                 (general(11, kind), self.stop(12), on_finding(13))),
                ("before an earlier stop",
                 (self.stop(11, "repeat"), general(12, kind),
                  self.stop(13), on_finding(14),
                  on_finding(15, author="human", line=False))),
            ):
                with self.subTest(kind=kind, name=name):
                    state = self.state(*conversation)
                    self.assertEqual(len(state["general_decisions"]), 1)
                    self.assertTrue(state["gates"]["stopped"])
                    self.assertEqual(state["next_action"], "stopped")

    def test_each_general_decision_lifts_it_in_either_order(self) -> None:
        for kind in ("continuation", "closing-pass", "task-amendment",
                     "hand", "budget", "answer"):
            for order in ("finding first", "finding last"):
                with self.subTest(kind=kind, order=order):
                    pair = (on_finding(12), general(13, kind))
                    if order == "finding last":
                        pair = (general(12, kind), on_finding(13))
                    state = self.state(self.stop(11), *pair)
                    self.assertEqual(
                        [d["kind"] for d in state["general_decisions"]],
                        ["unknown" if kind == "hand" else kind])
                    self.assertEqual(
                        [d for d in state["diagnostics"]
                         if d["kind"] == "malformed_decision_record"], [])
                    self.assertFalse(state["gates"]["stopped"])
                    self.assertNotEqual(state["next_action"], "stopped")

    def test_records_and_standing_lines_still_lift_no_stop(self) -> None:
        for body in (MERGE_INSTRUCTION, MERGE_WITHDRAWAL,
                     record("task-approval") + "\n\n> Approved.",
                     record("hold-release") + "\n\n> Released."):
            for order in ("finding first", "finding last"):
                with self.subTest(body=body, order=order):
                    pair = (on_finding(12), decision(13, body=body))
                    if order == "finding last":
                        pair = (decision(12, body=body), on_finding(13))
                    state = self.state(self.stop(11), *pair)
                    self.assertEqual(len(state["decisions"]), 2)
                    self.assertTrue(state["gates"]["stopped"])
                    self.assertEqual(state["next_action"], "stopped")

    def test_a_finding_decision_still_settles_its_question(self) -> None:
        # needs_decision is unchanged: the decision on REV-1 answers the
        # needs-human disposition, and the stop stays.
        asked = reply(12, "DISPOSITION needs-human\nChoose.", root_id=9)
        for decisions, needs in (((), True), ((on_finding(14),), False)):
            with self.subTest(decided=bool(decisions)):
                state = derive_state(snapshot(
                    reviews=(review(10, "changes_requested",
                                    findings="REV-1 [blocking] Finding"),),
                    comments=(root(9), asked),
                    conversation=(self.stop(13, "judgement"), *decisions)))
                self.assertIs(state["gates"]["needs_decision"], needs)
                self.assertTrue(state["gates"]["stopped"])
                self.assertEqual(state["next_action"], "stopped")

    def test_merge_needs_the_general_decision(self) -> None:
        conversation = [self.stop(11, "scope"), on_finding(12),
                        decision(13, body=MERGE_INSTRUCTION)]
        for continued, expected in ((False, "approved"), (True, "merge")):
            with self.subTest(continued=continued):
                if continued:
                    conversation.append(general(14, "continuation"))
                state = self.state(*conversation, reviews=(review(15),))
                self.assertIsNotNone(state["merge_instruction"])
                self.assertTrue(state["approval"]["approved"])
                self.assertIs(state["gates"]["stopped"], not continued)
                self.assertEqual(state["next_action"], expected)


class GrammarTests(unittest.TestCase):
    def test_all_tagged_lines_round_trip(self) -> None:
        lines = [
            render_line("review", pr=1, head=H, base=A, verdict="approved"),
            render_line("decision", finding="REV-1", budget=4),
            render_line("stop", head=H, reason="design"),
            render_line(
                "finding",
                finding="REV-1",
                severity="blocking",
                category="tests",
                title="Finding",
            ),
            f"DISPOSITION fixed {J}",
            "DISPOSITION rejected",
            "DISPOSITION needs-human",
            "VERIFIED fixed",
            "VERIFIED rejection accepted",
            "NOT FIXED",
        ]
        # thread reply options render exactly the hand-written lines.
        self.assertEqual(
            [
                render_line("disposition", disposition="fixed", sha=J),
                render_line("disposition", disposition="rejected"),
                render_line("disposition", disposition="needs-human"),
                render_line("verification", verification="fixed"),
                render_line(
                    "verification", verification="rejection-accepted"
                ),
                render_line("verification", verification="not-fixed"),
            ],
            lines[4:],
        )
        for kind, fields in (
            ("disposition", {"disposition": "fixed"}),
            ("disposition", {"disposition": "rejected", "sha": J}),
            ("disposition", {"disposition": "accepted"}),
            ("verification", {"verification": "rejected"}),
        ):
            with (
                self.subTest(kind=kind, fields=fields),
                self.assertRaises(AgentSquadError),
            ):
                render_line(kind, **fields)
        for line in lines:
            with self.subTest(line=line):
                self.assertIsNotNone(parse_line(line))
                for malformed in [
                    line + " extra",
                    " " + line,
                    line + " ",
                    line.replace(" ", "  ", 1),
                ]:
                    # Finding titles legitimately accept arbitrary additional
                    # words/spaces.
                    if line.startswith("[REV-") and malformed in [
                        line + " extra",
                        line + " ",
                        line.replace(" ", "  ", 1),
                    ]:
                        continue
                    if malformed == "NOT  FIXED":
                        self.assertIsNone(parse_line(malformed))
                        continue
                    with self.assertRaises(AgentSquadError):
                        parse_line(malformed)

    def test_evidence_and_decided_lines(self) -> None:
        # #225: the dispositions and verifications that change no code.
        for options, line, fields in (
            ({"disposition": "evidence"}, "DISPOSITION evidence",
             {"evidence": "evidence"}),
            ({"disposition": "decided", "decision": 7604564576},
             "DISPOSITION decided 7604564576",
             {"decided": "decided", "decision": "7604564576"}),
            ({"verification": "evidence-accepted"},
             "VERIFIED evidence accepted",
             {"verification": "VERIFIED evidence accepted"}),
            ({"verification": "decision-applied"},
             "VERIFIED decision applied",
             {"verification": "VERIFIED decision applied"}),
        ):
            kind = next(iter(options))
            with self.subTest(line=line):
                self.assertEqual(render_line(kind, **options), line)
                parsed = parse_line(line)
                self.assertEqual((parsed.kind, parsed.fields),
                                 (kind, fields))
        for line in (
            "DISPOSITION decided", "DISPOSITION decided ",
            "DISPOSITION decided 07", "DISPOSITION decided 0",
            "DISPOSITION decided +7", "DISPOSITION decided -7",
            "DISPOSITION decided 7a", "DISPOSITION decided REV-7",
            "DISPOSITION decided 7 8", "DISPOSITION decided 7 ",
            "DISPOSITION decided  7", "DISPOSITION decided \u0667",
            "DISPOSITION evidence 7", "DISPOSITION evidence supplied",
            f"DISPOSITION evidence {J}", "DISPOSITION evidence ",
            "DISPOSITION Evidence", "DISPOSITION EVIDENCE",
            "DISPOSITION Decided 7", "DISPOSITION DECIDED 7",
            "VERIFIED Evidence accepted", "VERIFIED decision Applied",
            "VERIFIED evidence", "VERIFIED decision",
            "VERIFIED evidence accepted 7", "VERIFIED decision applied 7",
            "VERIFIED evidence applied", "VERIFIED decision accepted",
        ):
            with (
                self.subTest(malformed=line),
                self.assertRaisesRegex(AgentSquadError, "malformed"),
            ):
                parse_line(line)
        for options in (
            {"disposition": "decided"},
            {"disposition": "decided", "sha": J},
            {"disposition": "evidence", "decision": 7},
            {"disposition": "rejected", "decision": 7},
            {"disposition": "fixed", "sha": J, "decision": 7},
        ):
            with (
                self.subTest(options=options),
                self.assertRaises(AgentSquadError),
            ):
                render_line("disposition", **options)

    def test_malformed_tag_variants(self) -> None:
        line = render_line("review", pr=1, head=H, base=A, verdict="approved")
        for invalid in [
            line.replace("0.5.0", "0.4.4"),
            line.replace("pr=1", "pr=01"),
            line.replace(H, H[:7]),
            line.replace(H, H.upper()),
            line.replace(" base=" + A, ""),
            "DISPOSITION fixed " + J[:12],
            "VERIFIED rejected",
            "NOT FIXED yet",
            "[REV-01][blocking][tests] Finding",
            "[REV-1][blocking][Tests] Finding",
        ]:
            with (
                self.subTest(invalid=invalid),
                self.assertRaises(AgentSquadError),
            ):
                parse_line(invalid)
        self.assertIsNone(parse_line("Ordinary prose."))
        self.assertIsNotNone(
            parse_line(
                render_line(
                    "review",
                    pr=1,
                    head="a" * 64,
                    base="b" * 64,
                    verdict="needs_human",
                )
            )
        )

    def test_note_line_grammar_and_detection(self) -> None:
        line = render_line("note", role="implementer")
        self.assertEqual(line, "AGENT_SQUAD/0.5.0 NOTE role=implementer")
        self.assertEqual(parse_line(line).kind, "note")
        self.assertEqual(parse_line(line).fields, {"role": "implementer"})
        with self.assertRaises(AgentSquadError):
            render_line("note", role="reviewer")
        for invalid in (
            line.replace("0.5.0", "0.4.4"),
            line.replace("implementer", "reviewer"),
            line.replace("implementer", "Implementer"),
            line.replace("NOTE", "Note"),
            "AGENT_SQUAD/0.5.0 NOTE",
            line + " extra",
            line + " ",
            " " + line,
            line.replace(" ", "  ", 1),
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(AgentSquadError):
                    parse_line(invalid)
                self.assertFalse(is_note(invalid + "\n\nProse."))
        self.assertTrue(is_note(line))
        self.assertTrue(is_note(line + "\n\nRoot cause: a race."))
        for body in (
            "", "Ordinary prose.", "**" + line + "**", line.lower(),
            "Prose first.\n" + line,
            render_line("decision", finding="none") + "\n\nDecided.",
            "[REV-1][blocking][tests]",
        ):
            with self.subTest(body=body):
                self.assertFalse(is_note(body))

    def test_pr_sections_and_report_replacement_preserve_task_and_footer(
        self,
    ) -> None:
        body = (
            TASK + "\n" + REPORT + "\nCloses #42\n\n## Notes\n\nKeep this.\n"
        )
        replaced = replace_section(
            body,
            "Implementation report",
            REPORT.replace("Scripted fixture.", "Updated."),
        )
        self.assertTrue(replaced.startswith(TASK))
        self.assertIn("Closes #42", replaced)
        self.assertTrue(replaced.endswith("## Notes\n\nKeep this.\n"))
        for invalid in [REPORT + TASK, TASK, TASK + TASK + REPORT, REPORT]:
            with self.assertRaises(AgentSquadError):
                validate_pr_body(invalid)
        with self.assertRaises(AgentSquadError):
            validate_section("## Task\n\nOne\n\n## Extra\nTwo\n", "Task")

    def test_section_validators_reject_duplicate_empty_and_wrong_report(
        self,
    ) -> None:
        with self.assertRaisesRegex(AgentSquadError, "duplicate ## Task"):
            section(TASK + TASK, "Task")
        with self.assertRaisesRegex(AgentSquadError, "must not be empty"):
            validate_section("## Task\n\n", "Task")
        with self.assertRaisesRegex(AgentSquadError, "seven prescribed"):
            validate_section(
                "## Implementation report\n\nIncomplete.",
                "Implementation report",
            )
        with self.assertRaisesRegex(AgentSquadError, "list findings or say"):
            review_findings("## Findings\n\n")
        for listing in (
            "REV-1 [blocking] Finding\nREV-1 [blocking] Finding",
            "REV-1 [blocking]   ",
            "Not a finding",
        ):
            with self.subTest(listing=listing), self.assertRaisesRegex(
                AgentSquadError, "invalid or duplicate"
            ):
                review_findings("## Findings\n\n" + listing)


class SubmittedDraftTests(unittest.TestCase):
    """The read as it will be once stranded drafts are submitted (#187)."""

    def test_drafts_are_commented_and_ordered_after_every_record(
        self,
    ) -> None:
        # Times compare as instants: 00:59-02:00 is the latest record,
        # though the review's 01:00Z sorts later as text.
        later = replace(review(10), evidence=replace(
            review(10).evidence, created_at="2026-01-01T01:00:00Z"))
        late = replace(decision(30), created_at="2026-01-01T00:59:00-02:00")
        drafts = (
            review(7, "needs_human", state=ReviewState.PENDING),
            replace(review(5, state=ReviewState.PENDING),
                    display_state="PENDING"),
        )
        s = snapshot(reviews=(drafts[1], later, drafts[0]),
                     comments=(root(),), conversation=(late,))
        self.assertIs(with_submitted(s, ()), s)
        result = with_submitted(s, (7, 5))
        self.assertEqual(result.comments, s.comments)
        self.assertEqual(result.conversation, s.conversation)
        self.assertEqual(result.pr, s.pr)
        submitted = {r.evidence.id: r for r in result.reviews}
        self.assertEqual(list(submitted), [5, 10, 7])
        self.assertIs(submitted[10], later)
        for ident, second in ((7, 1), (5, 2)):
            with self.subTest(draft=ident):
                draft = submitted[ident]
                self.assertEqual(draft.state, ReviewState.COMMENTED)
                self.assertIsNone(draft.display_state)
                self.assertEqual(draft.state_label, "commented")
                self.assertEqual(
                    datetime.fromisoformat(draft.evidence.created_at),
                    datetime(2026, 1, 1, 2, 59, second, tzinfo=timezone.utc))
                original = next(r for r in s.reviews
                                if r.evidence.id == ident)
                self.assertEqual(
                    replace(draft.evidence, created_at="x"),
                    replace(original.evidence, created_at="x"))
                self.assertEqual(draft.commit_id, original.commit_id)
                self.assertFalse(draft.dismissed)

    def test_derive_counts_a_submitted_draft_as_the_latest_review(
        self,
    ) -> None:
        draft = review(5, "changes_requested", state=ReviewState.PENDING,
                       findings="REV-1 [blocking] Finding")
        s = snapshot(reviews=(draft, review(10)))
        self.assertEqual(
            [r["id"] for r in derive_state(s)["reviews"]], [10])
        state = derive_state(with_submitted(s, (5,)))
        self.assertEqual(
            [(r["id"], r["state"]) for r in state["reviews"]],
            [(10, "approved"), (5, "commented")])
        self.assertEqual(
            [(f["finding"], f["settled"]) for f in state["findings"]],
            [("REV-1", False)])
        # A draft that lists an earlier review's finding does not count.
        listed = review(10, "changes_requested",
                        findings="REV-1 [blocking] Finding")
        s = snapshot(reviews=(draft, listed), comments=(root(),))
        state = derive_state(with_submitted(s, (5,)))
        self.assertEqual([r["id"] for r in state["reviews"]], [10])
        self.assertIn("listed by more than one tagged review",
                      " ".join(d["detail"] for d in state["diagnostics"]))


class DerivedStateTests(unittest.TestCase):
    def test_optional_disposition_gates_readiness_but_not_approval(
        self,
    ) -> None:
        for budget in (1, 3):
            with self.subTest(budget=budget):
                configuration = replace(config(), max_review_passes=budget)
                s = snapshot(
                    reviews=(review(10, findings="REV-1 [optional] Finding"),),
                    comments=(root(severity="optional"),),
                )
                state = derive_state(s, configuration=configuration)
                self.assertTrue(state["approval"]["approved"])
                self.assertEqual(state["next_action"], "address_findings")
                self.assertEqual(state["unaddressed_findings"], ["REV-1"])
                self.assertIn("REV-1", " ".join(state["reasons"]))
                # Forge resolution is not a disposition.
                self.assertTrue(state["findings"][0]["resolved"])
                self.assertIsNone(
                    state["optional_findings"][0]["disposition"]
                )
                body = "DISPOSITION rejected\n\nNot pursued: outside scope."
                s = replace(s, comments=(*s.comments, reply(12, body)))
                state = derive_state(s, configuration=configuration)
                self.assertEqual(state["next_action"], "approved")
                self.assertFalse(state["gates"]["unaddressed_findings"])
                optional = state["optional_findings"][0]
                self.assertEqual(optional["title"], "Finding")
                self.assertEqual(optional["disposition"]["body"], body)
                for verification, action, settled in (
                    ("VERIFIED rejection accepted", "approved", True),
                    ("NOT FIXED", "address_findings", False),
                ):
                    verified = replace(s, comments=(
                        *s.comments, reply(13, verification, author="reviewer")
                    ))
                    state = derive_state(verified, configuration=configuration)
                    self.assertEqual(state["next_action"], action)
                    self.assertEqual(state["findings"][0]["settled"], settled)
                    self.assertTrue(state["approval"]["approved"])

    def test_notes_carry_no_authority_wherever_they_appear(self) -> None:
        note = render_line("note", role="implementer")
        bodies = (
            note + "\n\nRoot cause: a race in the merge cleanup.",
            note + "\n\n" + MERGE_INSTRUCTION,
            note + "\n\nThe Developer decided: continue.\n\n## Task\n\nNew.",
            note + "\nbudget=9",
        )
        for s in (
            snapshot(reviews=(review(10),)),
            snapshot(
                reviews=(review(10, "needs_human",
                                findings="REV-1 [optional] Finding"),),
                comments=(root(severity="optional"),
                          reply(12, "DISPOSITION needs-human")),
                conversation=(decision(13),),
            ),
        ):
            baseline = derive_state(s)
            for author in ("dev", "human", "stranger"):
                with self.subTest(next_action=baseline["next_action"],
                                  author=author):
                    noted = replace(
                        s,
                        comments=(*s.comments, reply(30, bodies[0],
                                                     author=author)),
                        conversation=(*s.conversation, *(
                            evidence(31 + i, body, author)
                            for i, body in enumerate(bodies)
                        )),
                    )
                    state = derive_state(noted)
                    for key in (
                        "next_action", "reasons", "gates", "decisions",
                        "general_decisions", "stops", "budget",
                        "effective_task", "merge_instruction", "diagnostics",
                        "optional_findings",
                    ):
                        self.assertEqual(state[key], baseline[key], key)
                    self.assertEqual(state["diagnostics"], [])

    def test_optional_needs_human_requires_a_finding_decision(self) -> None:
        s = snapshot(
            reviews=(review(10, "needs_human",
                            findings="REV-1 [optional] Finding"),),
            comments=(root(severity="optional"),
                      reply(12, "DISPOSITION needs-human")),
            conversation=(decision(13),),
        )
        self.assertTrue(derive_state(s)["gates"]["needs_decision"])
        s = replace(s, conversation=(*s.conversation,
                                     decision(14, finding="REV-1")))
        self.assertFalse(derive_state(s)["gates"]["needs_decision"])

    def test_review_verdict_gates_are_rederived_from_untrusted_forge(
        self,
    ) -> None:
        opened = review(
            10, "changes_requested", findings="REV-1 [blocking] Finding"
        )
        cases = [
            (
                (review(10, findings="REV-1 [blocking] Finding"),),
                (),
                "unsettled blocking",
            ),
            ((opened, review(12)), (root(),), "unsettled blocking"),
            ((review(10, "changes_requested"),), (), "no blocking finding"),
            (
                (
                    review(
                        10,
                        "changes_requested",
                        findings="REV-1 [optional] Finding",
                    ),
                ),
                (),
                "no blocking finding",
            ),
            (
                (
                    opened,
                    review(
                        12,
                        "changes_requested",
                        findings="REV-1 [blocking] Finding",
                    ),
                ),
                (root(),),
                "listed by more than one",
            ),
        ]
        for reviews, comments, detail in cases:
            with self.subTest(detail=detail, reviews=reviews):
                state = derive_state(
                    snapshot(reviews=reviews, comments=comments)
                )
                self.assertEqual(state["budget"]["used"], len(reviews) - 1)
                self.assertFalse(state["approval"]["approved"])
                self.assertTrue(
                    any(
                        d["kind"] == "malformed_review"
                        and detail in d["detail"]
                        for d in state["diagnostics"]
                    )
                )

    def test_changes_requested_needs_verification_during_this_pass(
        self,
    ) -> None:
        opened = review(
            10, "changes_requested", findings="REV-1 [blocking] Finding"
        )
        verify = reply(12, "NOT FIXED", author="reviewer")
        s = snapshot(
            reviews=(opened, review(13, "changes_requested")),
            comments=(root(), verify),
        )
        self.assertEqual(derive_state(s)["budget"]["used"], 2)
        for ident in (9, 14):
            with self.subTest(verification_time=ident):
                state = derive_state(
                    replace(
                        s,
                        comments=(
                            root(),
                            reply(ident, "NOT FIXED", author="reviewer"),
                        ),
                    )
                )
                self.assertEqual(state["budget"]["used"], 1)
                self.assertEqual(
                    state["diagnostics"][0]["kind"], "malformed_review"
                )

    def approved_ids(self, s: Snapshot) -> list[int]:
        """The approvals that derive() accepts, as ``status`` reports."""
        return [r["id"] for r in derive_state(s)["reviews"]
                if r["verdict"] == "approved"]

    def test_approved_head_reader_checks_changes_requested_like_derive(
        self,
    ) -> None:
        """#175: a changes_requested review that lists only an optional
        finding is valid after an in-pass NOT FIXED, and then reserves its
        ID, so a later approval repeating that ID is not approved_head."""
        opened = review(
            10, "changes_requested", findings="REV-1 [blocking] Finding"
        )
        optional = review(
            13, "changes_requested", findings="REV-2 [optional] Finding"
        )
        # REV-1 is settled before the approval, so only REV-2 decides.
        settled = reply(16, "VERIFIED fixed", author="reviewer")
        repeated = review(20, findings="REV-2 [optional] Finding")
        cases = [
            (reply(12, "NOT FIXED", author="reviewer"), None, 2),
            (reply(9, "NOT FIXED", author="reviewer"), H, 1),
            (reply(14, "NOT FIXED", author="reviewer"), H, 1),
            (reply(12, "NOT FIXED", author="dev"), H, 1),
        ]
        for verify, head, valid in cases:
            with self.subTest(at=verify.evidence.id,
                              author=verify.evidence.author):
                s = snapshot(
                    reviews=(opened, optional, repeated),
                    comments=(root(), verify, settled),
                )
                self.assertEqual(approved_review_head(s, config()), head)
                state = derive_state(s)
                self.assertEqual(
                    [r["id"] for r in state["reviews"]
                     if r["verdict"] == "changes_requested"],
                    [10, 13][:valid],
                )
                self.assertEqual(self.approved_ids(s), [20] if head else [])

    def test_approved_head_reader_needs_earlier_blocking_findings_settled(
        self,
    ) -> None:
        """#175: an approval posted while a blocking finding of an earlier
        accepted review was unsettled is not approved_head, as in status."""
        opened = review(
            10, "changes_requested", findings="REV-1 [blocking] Finding"
        )
        approval = review(15)

        def verified(ident: int, text: str = "VERIFIED fixed",
                     author: str = "reviewer") -> Comment:
            return reply(ident, text, author=author)

        cases = {
            "unsettled": ((root(),), None),
            "settled before the approval": ((root(), verified(12)), H),
            "verified after the approval": ((root(), verified(16)), None),
            "rejection accepted": (
                (root(), verified(12, "VERIFIED rejection accepted")), H),
            "not fixed": ((root(), verified(12, "NOT FIXED")), None),
            "not fixed after fixed": (
                (root(), verified(12), verified(13, "NOT FIXED")), None),
            "fixed after not fixed": (
                (root(), verified(12, "NOT FIXED"), verified(13)), H),
            "verification by another author": (
                (root(), verified(12, author="dev")), None),
            "no root comment": ((verified(12),), None),
            "two root comments": (
                (root(), root(21), verified(12)), None),
            "root differs from the list": (
                (root(severity="optional"), verified(12)), None),
        }
        for name, (comments, head) in cases.items():
            with self.subTest(name):
                s = snapshot(reviews=(opened, approval), comments=comments)
                self.assertEqual(approved_review_head(s, config()), head)
                self.assertEqual(self.approved_ids(s), [15] if head else [])

    def test_approved_head_reader_keeps_an_older_valid_approval(
        self,
    ) -> None:
        """#175: a later approval that status rejects does not hide an
        earlier valid one, and the forge's state still decides."""
        first = review(5)
        opened = review(10, "changes_requested", head=J,
                        findings="REV-1 [blocking] Finding")
        unsettled = review(15, head=J)
        s = snapshot(
            reviews=(first, opened, unsettled), comments=(root(),), head=J,
        )
        self.assertEqual(approved_review_head(s, config()), H)
        self.assertEqual(self.approved_ids(s), [5])
        commented = replace(first, state=ReviewState.COMMENTED)
        s = replace(s, reviews=(commented, opened, unsettled))
        self.assertIsNone(approved_review_head(s, config()))
        # Git ancestry is the one check the reader leaves out: with no
        # commit an ancestor of another, derive() rejects the review.
        s = snapshot(reviews=(first,))
        self.assertEqual(approved_review_head(s, config()), H)
        unrelated = derive(
            s, config(), (), A, lambda a, b: False, base_tip=A,
        )
        self.assertEqual(unrelated["reviews"], [])
        # A decision in the PR conversation decides nothing about a review.
        s = replace(s, conversation=(decision(30, finding="REV-1"),))
        self.assertEqual(approved_review_head(s, config()), H)

    def test_review_target_and_submission_validity(self) -> None:
        good = review(10)
        cases = [
            replace(good, state=ReviewState.PENDING),
            replace(good, commit_id=J),
            replace(
                good,
                evidence=replace(
                    good.evidence,
                    body=good.evidence.body.replace("pr=1", "pr=2"),
                ),
            ),
            replace(
                good,
                evidence=replace(
                    good.evidence,
                    body=good.evidence.body.replace("base=" + A, "base=" + J),
                ),
            ),
            replace(
                good,
                evidence=replace(
                    good.evidence,
                    body=good.evidence.body.replace("base=" + A, "base=" + H),
                ),
            ),
        ]
        for invalid in cases:
            with self.subTest(review=invalid):
                state = derive_state(snapshot(reviews=(invalid,)))
                self.assertEqual(state["budget"]["used"], 0)
                self.assertEqual(
                    state["diagnostics"][0]["kind"], "malformed_review"
                )

    def test_duplicate_roots_and_implementer_recovery_text_are_not_authority(
        self,
    ):
        opening = root()
        reviewed = review(
            10,
            "changes_requested",
            findings="REV-1 [blocking] Finding",
            fallback=opening.evidence.body,
        )
        wrong_copy = replace(
            opening,
            evidence=replace(
                opening.evidence,
                author="dev",
                body=opening.evidence.body + " Edit.",
            ),
        )
        duplicate = replace(opening, evidence=replace(opening.evidence, id=12))
        wrong_title = replace(
            opening,
            evidence=replace(
                opening.evidence,
                body=opening.evidence.body.replace("Finding", "Other", 1),
            ),
        )
        for comments, diagnostic in [
            ((wrong_copy,), "unauthorized"),
            ((opening, duplicate), "duplicate_finding"),
            ((wrong_title,), "malformed_finding"),
        ]:
            with self.subTest(diagnostic=diagnostic):
                state = derive_state(
                    snapshot(reviews=(reviewed,), comments=comments)
                )
                self.assertEqual(state["next_action"], "open_threads")
                self.assertIsNone(state["findings"][0]["root"])
                self.assertIn(
                    diagnostic, [d["kind"] for d in state["diagnostics"]]
                )

    def test_specific_decision_cannot_amend_task_or_budget(self) -> None:
        invalid = decision(
            11,
            finding="REV-1",
            budget=5,
            body="Decided.\n\n## Task\n\nUnapproved objective.",
        )
        state = derive_state(snapshot(conversation=(invalid,)))
        self.assertEqual(state["decisions"], [])
        self.assertEqual(state["budget"]["effective"], 3)
        self.assertNotIn("Unapproved", state["effective_task"])
        self.assertEqual(state["diagnostics"][0]["kind"], "malformed")

    def test_approval_precedes_budget_gates_at_each_limit(self) -> None:
        for count in (1, 3, 4):
            with self.subTest(count=count):
                c = replace(config(), max_review_passes=min(count, 3))
                decisions = (decision(2, budget=4),) if count == 4 else ()
                s = snapshot(
                    reviews=tuple(review(10 + i) for i in range(count)),
                    conversation=decisions,
                )
                result = derive_state(s, configuration=c)
                self.assertEqual(result["next_action"], "approved")
                self.assertEqual(result["budget"]["remaining"], 0)

    def test_budget_exhaustion_with_and_without_stop(self) -> None:
        reviews = (
            review(8),
            review(9),
            review(
                10, "changes_requested", findings="REV-1 [blocking] Finding"
            ),
        )
        s = snapshot(reviews=reviews, comments=(root(),))
        self.assertEqual(derive_state(s)["next_action"], "needs_decision")
        stop = evidence(
            12, render_line("stop", head=H, reason="budget"), "dev"
        )
        self.assertEqual(
            derive_state(replace(s, conversation=(stop,)))["next_action"],
            "stopped",
        )
        result = derive_state(
            replace(s, conversation=(stop, decision(13, budget=4)))
        )
        self.assertEqual(result["next_action"], "address_findings")
        self.assertEqual(result["budget"]["remaining"], 1)

    def test_task_amendment_and_fresh_same_head_approval(
        self,
    ) -> None:
        s = snapshot(reviews=(review(10),))
        report_change = replace(
            s,
            pr=replace(
                s.pr,
                evidence=replace(
                    s.pr.evidence,
                    body=TASK + REPORT.replace("Scripted", "Updated"),
                ),
            ),
        )
        self.assertEqual(
            derive_state(report_change)["next_action"], "approved"
        )
        amendment = decision(
            11,
            body=(
                "Task approved by Developer.\n\n## Task\n\nAmended objective."
            ),
        )
        s = replace(s, conversation=(amendment,))
        result = derive_state(s)
        self.assertEqual(result["next_action"], "launch_review")
        self.assertTrue(result["task_body_stale"])
        self.assertIn("Amended objective.", result["effective_task"])
        self.assertEqual(
            derive_state(replace(s, reviews=(review(10), review(12))))[
                "next_action"
            ],
            "approved",
        )

    def test_authors_general_decisions_and_equal_timestamp_order(self) -> None:
        stop = evidence(10, render_line("stop", head=H, reason="design"))
        decisions = [
            decision(11, body="Choose approach A."),
            decision(12, body="Retain requirement B.", author="human"),
            decision(13, budget=4),
            decision(
                14, body="Revise approach A only; supersedes #issuecomment-11."
            ),
        ]
        ignored = decision(
            15, budget=50, body="## Task\n\nMalicious task", author="bot"
        )
        s = snapshot(conversation=(stop, *decisions, ignored))
        result = derive_state(s)
        self.assertEqual(len(result["general_decisions"]), 4)
        self.assertEqual(result["budget"]["effective"], 4)
        self.assertNotIn("Malicious", result["effective_task"])
        self.assertFalse(result["gates"]["stopped"])
        tied = replace(decisions[0], created_at=stop.created_at)
        self.assertFalse(
            derive_state(snapshot(conversation=(stop, tied)))["gates"][
                "stopped"
            ]
        )
        self.assertTrue(
            derive_state(snapshot(conversation=(stop, replace(tied, id=9))))[
                "gates"
            ]["stopped"]
        )
        self.assertTrue(
            any(d["kind"] == "unauthorized" for d in result["diagnostics"])
        )

    def test_invalid_reviews_do_not_count_and_old_heads_do(self) -> None:
        valid = review(10, head=H)
        wrong_author = review(11, author="bot")
        malformed = replace(
            review(12), evidence=evidence(12, "AGENT_SQUAD/0.5.0 REVIEW bad")
        )
        wrong_commit = replace(review(13), commit_id=J)
        result = derive_state(
            snapshot(
                reviews=(valid, wrong_author, malformed, wrong_commit), head=J
            )
        )
        self.assertEqual(result["budget"]["used"], 1)
        self.assertEqual(result["next_action"], "launch_review")
        self.assertFalse(result["reviews"][0]["current"])

    def test_thread_dispositions_not_fixed_and_reconsideration(self) -> None:
        s = snapshot(
            reviews=(
                review(
                    10,
                    "changes_requested",
                    findings="REV-1 [blocking] Finding",
                ),
            ),
            comments=(root(),),
        )
        result = derive_state(s)
        self.assertEqual(result["next_action"], "address_findings")
        self.assertTrue(result["current_review_unacted"])
        rejected = reply(12, "DISPOSITION rejected\n\nEvidence.")
        s = replace(s, comments=(*s.comments, rejected))
        self.assertEqual(derive_state(s)["next_action"], "launch_review")
        not_fixed = reply(13, "NOT FIXED\n\nProbe failed.", author="reviewer")
        s = replace(s, comments=(*s.comments, not_fixed))
        self.assertEqual(derive_state(s)["next_action"], "address_findings")
        s = replace(
            s, comments=(*s.comments, reply(14, "DISPOSITION rejected"))
        )
        self.assertEqual(derive_state(s)["next_action"], "launch_review")
        s = replace(
            s,
            comments=(
                *s.comments,
                reply(15, "VERIFIED rejection accepted", author="reviewer"),
            ),
        )
        self.assertTrue(derive_state(s)["findings"][0]["settled"])
        approved = replace(s, reviews=(*s.reviews, review(16)))
        self.assertEqual(derive_state(approved)["next_action"], "approved")

    def test_answers_without_a_fix_allow_a_review_of_the_same_head(
        self,
    ) -> None:
        # #225, for every pair of answers on two open blocking findings. They
        # were raised at H and the latest review is at J, so that a valid
        # `fixed J` can still stand at the reviewed head.
        gate = "same_head_requires_no_fix"
        s = snapshot(
            reviews=(
                review(10, "changes_requested", findings=(
                    "REV-1 [blocking] Finding\nREV-2 [blocking] Finding")),
                review(14, "changes_requested", head=J),
            ),
            conversation=(decision(15, body=TASK),),
            head=J,
        )
        roots = (root(11), root(12, fid="REV-2"),
                 reply(13, "NOT FIXED", author="reviewer"))
        answers = {
            "fixed": f"DISPOSITION fixed {J}",
            "rejected": "DISPOSITION rejected",
            "evidence": "DISPOSITION evidence",
            "decided": "DISPOSITION decided 15",
            "needs-human": "DISPOSITION needs-human",
            None: None,
        }
        for first, one in answers.items():
            for second, two in answers.items():
                replies = [
                    reply(ident, body, root_id=root_id)
                    for ident, body, root_id in ((16, one, 11), (17, two, 12))
                    if body is not None
                ]
                state = derive_state(
                    replace(s, comments=(*roots, *replies)))
                with self.subTest(first=first, second=second):
                    self.assertEqual(state["diagnostics"], [])
                    self.assertEqual(
                        [f["latest_disposition"]
                         and f["latest_disposition"]["value"]
                         for f in state["findings"]], [first, second])
                    self.assertEqual(
                        state["gates"][gate],
                        bool({first, second}
                             & {"fixed", "needs-human", None}))

    def test_a_decided_line_cites_a_qualifying_decision(self) -> None:
        # #225: newer than the opening review, from an account with
        # authority, and on this finding or a Task amendment.
        reviews = (review(10, "changes_requested",
                          findings="REV-1 [blocking] Finding"),)
        for cited, comment, message in (
            (13, decision(13, finding="REV-1"), None),
            (13, decision(13, finding="REV-1", author="human"), None),
            (13, decision(13, body=TASK), None),
            (12, decision(13, finding="REV-1"), "12 names no valid DECISION"),
            (13, decision(13, finding="REV-1", author="reviewer"),
             "13 names no valid DECISION"),
            (13, evidence(13, "DECISION finding=REV-1", "dev"),
             "13 names no valid DECISION"),
            # A Task heading in a decision on a finding is malformed (§7.9).
            (13, decision(13, finding="REV-1", body=TASK),
             "13 names no valid DECISION"),
            (13, decision(13, finding="REV-2"),
             "decision 13 is on REV-2, not REV-1"),
            (13, decision(13), "decision 13 is a general decision"),
            (13, decision(13, body=MERGE_INSTRUCTION),
             "decision 13 is a general decision"),
            (9, decision(9, finding="REV-1"), "decision 9 is not newer"),
            (9, decision(9, body=TASK), "decision 9 is not newer"),
        ):
            answer = reply(20, f"DISPOSITION decided {cited}\n\nSettled.")
            state = derive_state(snapshot(
                reviews=reviews, comments=(root(), answer),
                conversation=(comment,)))
            [item] = state["findings"]
            details = [d["detail"] for d in state["diagnostics"]
                       if d["kind"] == "invalid_disposition"]
            with self.subTest(cited=cited, message=message):
                if message is None:
                    self.assertEqual(details, [])
                    self.assertEqual(
                        (item["latest_disposition"]["value"],
                         item["latest_disposition"]["decision"]),
                        ("decided", cited))
                    # The decision settles nothing without a verification.
                    self.assertFalse(item["settled"])
                else:
                    self.assertEqual(len(details), 1)
                    self.assertIn(message, details[0])
                    self.assertIsNone(item["latest_disposition"])
                    self.assertEqual(state["unaddressed_findings"], ["REV-1"])

    def test_an_ignored_decided_line_leaves_the_earlier_answer(self) -> None:
        state = derive_state(snapshot(
            reviews=(review(10, "changes_requested",
                            findings="REV-1 [blocking] Finding"),),
            comments=(root(), reply(12, "DISPOSITION rejected"),
                      reply(13, "DISPOSITION decided 99")),
        ))
        self.assertEqual(
            state["findings"][0]["latest_disposition"]["value"], "rejected")

    def test_an_ignored_decided_line_is_reported_once(self) -> None:
        # An approval looks at the threads as they were when it was posted;
        # that look repeats no diagnostic.
        state = derive_state(snapshot(
            reviews=(review(10, "changes_requested",
                            findings="REV-1 [blocking] Finding"),
                     review(16)),
            comments=(root(), reply(12, "DISPOSITION rejected"),
                      reply(13, "DISPOSITION decided 99"),
                      reply(14, "VERIFIED rejection accepted",
                            author="reviewer")),
        ))
        self.assertEqual(
            [d["id"] for d in state["diagnostics"]
             if d["kind"] == "invalid_disposition"], [13])

    def test_equal_instants_order_a_cited_decision_by_id(self) -> None:
        # §7.1: equal instants are ordered by ascending forge ID.
        opening = review(10, "changes_requested",
                         findings="REV-1 [blocking] Finding")
        for ident, accepted in ((9, False), (13, True)):
            same = replace(decision(ident, finding="REV-1"),
                           created_at=opening.evidence.created_at)
            state = derive_state(snapshot(
                reviews=(opening,), conversation=(same,),
                comments=(root(), reply(20, f"DISPOSITION decided {ident}")),
            ))
            with self.subTest(ident=ident):
                self.assertEqual(
                    state["findings"][0]["latest_disposition"] is not None,
                    accepted)

    def test_each_verification_but_not_fixed_settles_a_finding(self) -> None:
        for line, settled in (
            ("VERIFIED fixed", True),
            ("VERIFIED rejection accepted", True),
            ("VERIFIED evidence accepted", True),
            ("VERIFIED decision applied", True),
            ("NOT FIXED", False),
        ):
            state = derive_state(snapshot(
                reviews=(review(10, "changes_requested",
                                findings="REV-1 [blocking] Finding"),
                         review(14)),
                comments=(root(), reply(12, "DISPOSITION evidence"),
                          reply(13, line, author="reviewer")),
            ))
            with self.subTest(line=line):
                self.assertEqual(state["findings"][0]["settled"], settled)
                self.assertEqual(state["approval"]["approved"], settled)

    def test_fixed_commit_ancestry_and_authorship(self) -> None:
        base = snapshot(
            reviews=(
                review(
                    10,
                    "changes_requested",
                    findings="REV-1 [blocking] Finding",
                ),
            ),
            comments=(root(),),
            head=J,
        )
        for body, author in [
            (f"DISPOSITION fixed {H}", "dev"),
            (f'DISPOSITION fixed {"d" * 40}', "dev"),
            (f"DISPOSITION fixed {J}", "bot"),
        ]:
            with self.subTest(body=body, author=author):
                self.assertEqual(
                    derive_state(
                        replace(
                            base,
                            comments=(root(), reply(12, body, author=author)),
                        )
                    )["next_action"],
                    "address_findings",
                )
        result = derive_state(
            replace(
                base, comments=(root(), reply(12, f"DISPOSITION fixed {J}"))
            )
        )
        self.assertEqual(result["next_action"], "launch_review")

    def test_needs_human_disposition_requires_a_newer_specific_decision(
        self,
    ) -> None:
        s = snapshot(
            reviews=(
                review(
                    10,
                    "changes_requested",
                    findings="REV-1 [blocking] Finding",
                ),
            ),
            comments=(root(), reply(12, "DISPOSITION needs-human")),
        )
        self.assertEqual(derive_state(s)["next_action"], "needs_decision")
        self.assertTrue(
            derive_state(replace(s, conversation=(decision(13),)))["gates"][
                "needs_decision"
            ]
        )
        self.assertFalse(
            derive_state(
                replace(s, conversation=(decision(13, finding="REV-1"),))
            )["gates"]["needs_decision"]
        )
        self.assertTrue(
            derive_state(
                replace(s, conversation=(decision(11, finding="REV-1"),))
            )["gates"]["needs_decision"]
        )

    def test_needs_human_review_requires_a_newer_decision(self) -> None:
        s = snapshot(reviews=(review(10, "needs_human"),))
        self.assertEqual(derive_state(s)["next_action"], "needs_decision")
        self.assertFalse(
            derive_state(replace(s, conversation=(decision(11),)))["gates"][
                "needs_decision"
            ]
        )

    def test_decided_needs_human_review_can_repeat_without_a_commit(
        self,
    ) -> None:
        s = snapshot(
            reviews=(review(10, "needs_human"),),
            conversation=(decision(11),),
        )
        state = derive_state(s)
        self.assertFalse(state["gates"]["same_head_requires_no_fix"])
        self.assertEqual(state["next_action"], "launch_review")

    def test_fallback_association_unanchored_and_optional(self) -> None:
        blocking = root()
        s = snapshot(
            reviews=(
                review(
                    10,
                    "changes_requested",
                    findings="REV-1 [blocking] Finding",
                    fallback=blocking.evidence.body,
                ),
            )
        )
        result = derive_state(s)
        self.assertEqual(result["next_action"], "open_threads")
        self.assertEqual(result["budget"]["used"], 1)
        self.assertIn(FINDING_BODY, result["findings"][0]["unanchored_body"])
        recovered = replace(
            blocking,
            review_id=99,
            evidence=replace(blocking.evidence, author="dev"),
        )
        result = derive_state(replace(s, comments=(recovered,)))
        self.assertEqual(result["next_action"], "address_findings")
        self.assertEqual(result["findings"][0]["opening_review"], 10)
        optional = snapshot(
            reviews=(
                review(
                    10,
                    findings="REV-1 [optional] Finding",
                    fallback=root(severity="optional").evidence.body,
                ),
            )
        )
        result = derive_state(optional)
        self.assertEqual(result["next_action"], "approved")
        self.assertFalse(result["gates"]["unanchored_findings"])

    def test_approval_conditions_fail_independently(self) -> None:
        s = snapshot(reviews=(review(10),))
        cases = [
            derive_state(replace(s, reviews=(review(10, "needs_human"),))),
            derive_state(replace(s, pr=replace(s.pr, head=J))),
            derive_state(s, local_head=J),
            derive_state(s, missing_worktree=True),
            derive_state(
                replace(
                    s,
                    conversation=(
                        evidence(
                            11, render_line("stop", head=H, reason="design")
                        ),
                    ),
                )
            ),
            derive_state(replace(
                s, reviews=(review(10, state=ReviewState.COMMENTED),),
            )),
            derive_state(
                replace(
                    s, conversation=(decision(11, body="## Task\n\nChanged."),)
                )
            ),
        ]
        for result in cases:
            self.assertFalse(result["approval"]["approved"])
            self.assertTrue(result["approval"]["reasons"])
        self.assertTrue(
            any(
                d["kind"] == "forge_state_mismatch"
                for d in cases[-2]["diagnostics"]
            )
        )

    def test_settled_blocking_findings_are_required_at_approval_time(
        self,
    ) -> None:
        s = snapshot(
            reviews=(
                review(
                    10,
                    "changes_requested",
                    findings="REV-1 [blocking] Finding",
                ),
                review(12),
            ),
            comments=(root(), reply(13, "VERIFIED fixed", author="reviewer")),
        )
        result = derive_state(s)
        self.assertEqual(result["budget"]["used"], 1)
        self.assertFalse(result["approval"]["approved"])

    def test_dismissal_of_a_mirroring_review_is_not_a_state_mismatch(
        self,
    ) -> None:
        # Forgejo dismisses pass 1 when the same Reviewer approves pass 2.
        passes = (
            review(10, "changes_requested",
                   findings="REV-1 [blocking] Finding"),
            review(14, head=J),
        )
        s = snapshot(
            reviews=(replace(passes[0], dismissed=True), passes[1]),
            comments=(root(), reply(12, f"DISPOSITION fixed {J}"),
                      reply(13, "VERIFIED fixed", author="reviewer")),
            head=J,
        )
        result = derive_state(s)
        self.assertEqual(result["next_action"], "approved")
        self.assertTrue(result["approval"]["approved"])
        self.assertEqual(result["diagnostics"], [])
        latest = replace(s, reviews=(
            s.reviews[0], replace(passes[1], dismissed=True),
        ))
        result = derive_state(latest)
        self.assertFalse(result["approval"]["approved"])
        self.assertEqual(result["approval"]["reasons"],
                         ["latest review was dismissed on the forge"])
        self.assertEqual(result["next_action"], "launch_review")
        self.assertEqual(result["diagnostics"], [])

    def test_differing_review_state_keeps_mismatch_and_reason(self) -> None:
        github = replace(review(10, state=ReviewState.COMMENTED),
                         dismissed=True, display_state="DISMISSED")
        for latest, label in (
            (review(10, state=ReviewState.COMMENTED), "commented"),
            (review(10, state=ReviewState.CHANGES_REQUESTED),
             "changes_requested"),
            (replace(review(10, state=ReviewState.CHANGES_REQUESTED),
                     dismissed=True), "changes_requested"),
            (github, "DISMISSED"),
        ):
            with self.subTest(latest=latest):
                result = derive_state(snapshot(reviews=(latest,)))
                self.assertFalse(result["approval"]["approved"])
                self.assertEqual(result["approval"]["reasons"],
                                 ["forge review state is not approved"])
                self.assertEqual(
                    [(d["kind"], d["id"], d["detail"])
                     for d in result["diagnostics"]],
                    [("forge_state_mismatch", 10,
                      f"{label} does not mirror approved")],
                )
        earlier = replace(
            review(10, "changes_requested",
                   findings="REV-1 [blocking] Finding",
                   state=ReviewState.COMMENTED),
            dismissed=True, display_state="DISMISSED",
        )
        s = snapshot(
            reviews=(earlier, review(14, head=J)),
            comments=(root(), reply(12, f"DISPOSITION fixed {J}"),
                      reply(13, "VERIFIED fixed", author="reviewer")),
            head=J,
        )
        result = derive_state(s)
        self.assertEqual(result["next_action"], "approved")
        self.assertEqual(
            [(d["kind"], d["detail"]) for d in result["diagnostics"]],
            [("forge_state_mismatch",
              "DISMISSED does not mirror changes_requested")],
        )

    def test_id_allocation_uses_other_authors_and_resolved_threads(
        self,
    ) -> None:
        s = snapshot(
            reviews=(
                review(10, findings="REV-8 [optional] Other", author="bot"),
            ),
            comments=(root(fid="REV-6", author="bot"),),
        )
        self.assertEqual(allocate_id(s), 9)
        s = replace(
            s,
            reviews=(
                review(
                    10,
                    findings="none",
                    fallback="[REV-12][optional][tests] Orphan",
                    author="bot",
                ),
            ),
        )
        self.assertEqual(allocate_id(s), 13)

    def test_merged_and_closed_precede_all_gates(self) -> None:
        stop = evidence(12, render_line("stop", head=H, reason="design"))
        self.assertEqual(
            derive_state(snapshot(merged=True, conversation=(stop,)))[
                "next_action"
            ],
            "merged",
        )
        self.assertEqual(
            derive_state(snapshot(closed=True, conversation=(stop,)))[
                "next_action"
            ],
            "closed",
        )
        self.assertEqual(
            derive_state(snapshot(), local_head=J)["next_action"], "push"
        )

    def test_evidence_contains_full_bodies_and_metadata(self) -> None:
        s = snapshot(
            reviews=(
                review(
                    10,
                    "changes_requested",
                    findings="REV-1 [blocking] Finding",
                ),
            ),
            comments=(
                root(),
                reply(
                    12, "DISPOSITION rejected\n\nDetailed execution evidence."
                ),
            ),
            conversation=(decision(13, body="Detailed Developer decision."),),
        )
        result = derive_state(s)
        for item in (
            result["pr"]["evidence"],
            result["reviews"][0],
            result["findings"][0]["root"],
            result["findings"][0]["replies"][0],
            result["decisions"][0],
        ):
            self.assertTrue(
                all(k in item for k in ("id", "author", "created_at", "body"))
            )
        self.assertIn(
            "Detailed execution", result["findings"][0]["replies"][0]["body"]
        )
