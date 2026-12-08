"""The committed case records of the Reviewer evaluation set (#201)."""

import copy
import json
from pathlib import Path
import unittest

from tests._support import PROJECT_ROOT

CASES = PROJECT_ROOT / "tests/fixtures/reviewer-cases"
CLASSES = ("first-pass", "first-pass-miss", "skill-text", "later")
REQUIRED = {
    "": ("name", "pull_request", "issue", "base", "head", "cut", "accounts",
         "at_cut", "findings"),
    "accounts": ("implementer", "reviewer"),
    "at_cut": ("pull_request", "issue", "check_runs"),
    "at_cut.pull_request": ("number", "title", "head_ref", "author",
                            "created_at", "body", "body_edited_at",
                            "comments"),
    "at_cut.issue": ("number", "title", "state", "labels", "milestone",
                     "author", "created_at", "body", "body_edited_at",
                     "comments"),
}
# Each comment and check run, as the fake forge's model is built from it.
COMMENT = ("author", "created_at", "body")
CHECK_RUN = ("name", "conclusion", "completed_at")
FINDING = ("id", "severity", "first_line", "path", "line", "start_line",
           "commit", "pass", "class")
# Part 1 of #201: the class of every real finding, by case.
TABLE = {
    "pr181-pass1": {
        "first-pass": [1, 2, 3, 5],
        "first-pass-miss": [6, 7, 9, 10, 12, 13, 16],
        "skill-text": [4], "later": [8, 11, 14, 15]},
    "pr190-pass1": {
        "first-pass": [1, 3, 4, 5], "first-pass-miss": [7, 9],
        "skill-text": [2], "later": [6, 8]},
    "pr191-pass1": {
        "first-pass": [1, 2], "first-pass-miss": [3],
        "skill-text": [], "later": []},
}
CUTS = {
    "pr181-pass1": (181, 176, "49ac90dfb9c14b32857ad7f903b9b7724a5dfd3b",
                    "25228c45c428b8de3f7155cf10a77e7820dd685c",
                    "2026-11-26T03:35:13Z"),
    "pr190-pass1": (190, 180, "dbe0cb3095e8dcae2f21ed887cb8d6806756ca78",
                    "7b7521810641f625d8bb61abdad42029908a55a3",
                    "2026-12-01T05:38:52Z"),
    "pr191-pass1": (191, 186, "8bdeb9a45fd14a47f386f722e4c62d064a9c961e",
                    "4299f2037101455b17b95184e79cede6b8d8455b",
                    "2026-12-01T14:18:00Z"),
}


def problems(record: dict) -> list[str]:
    """The four faults a case record must not have: a missing part, an
    entry at or after the cut, a finding without a class, and an author
    who is not one of the case's two accounts."""
    found = []
    for where, keys in REQUIRED.items():
        part = record
        for name in filter(None, where.split(".")):
            part = part.get(name, {}) if isinstance(part, dict) else {}
        for key in keys:
            if not isinstance(part, dict) or key not in part:
                found.append(f"missing {where or 'record'}.{key}")
    rows = [(f"at_cut.{name}.comments", COMMENT,
             record.get("at_cut", {}).get(name, {}).get("comments", []))
            for name in ("pull_request", "issue")]
    rows += [("at_cut.check_runs", CHECK_RUN,
              record.get("at_cut", {}).get("check_runs", [])),
             ("findings", FINDING, record.get("findings", []))]
    for where, keys, entries in rows:
        for index, entry in enumerate(entries):
            for key in keys:
                if not isinstance(entry, dict) or key not in entry:
                    found.append(f"missing {where}[{index}].{key}")
    if found:
        return found
    cut = record["cut"]
    accounts = set(record["accounts"].values())
    at_cut = record["at_cut"]
    entries = []
    for name in ("pull_request", "issue"):
        part = at_cut[name]
        entries.append((f"{name}", part["author"], part["created_at"]))
        entries.append((f"{name} body", None, part["body_edited_at"]))
        entries += [(f"{name} comment {i}", c.get("author"),
                     c.get("created_at"))
                    for i, c in enumerate(part["comments"])]
    entries += [(f"check run {r.get('name')}", None, r.get("completed_at"))
                for r in at_cut["check_runs"]]
    for label, author, moment in entries:
        if not isinstance(moment, str) or moment >= cut:
            found.append(f"{label} is not before the cut: {moment}")
        if author is not None and author not in accounts:
            found.append(f"{label} is by {author}, not a case account")
        if label.endswith(("pull_request", "issue")) or "comment" in label:
            if author is None:
                found.append(f"{label} has no author")
    for finding in record["findings"]:
        if finding.get("class") not in CLASSES:
            found.append(f"{finding.get('id')} has no class")
    return found


def committed() -> dict[str, dict]:
    return {path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(CASES.glob("*.json"))}


class CaseRecordTests(unittest.TestCase):
    def test_every_committed_record_is_complete_and_before_its_cut(
        self,
    ) -> None:
        records = committed()
        self.assertEqual(sorted(records), sorted(TABLE))
        for name, record in records.items():
            with self.subTest(case=name):
                self.assertEqual(problems(record), [])
                self.assertEqual(record["name"], name)

    def test_the_records_hold_the_commits_and_cuts_of_the_issue(
        self,
    ) -> None:
        for name, record in committed().items():
            with self.subTest(case=name):
                self.assertEqual(
                    (record["pull_request"], record["issue"],
                     record["base"], record["head"], record["cut"]),
                    CUTS[name])

    def test_every_real_finding_carries_the_class_of_the_issue(
        self,
    ) -> None:
        counted = misses = 0
        for name, record in committed().items():
            with self.subTest(case=name):
                classes = {name: [] for name in CLASSES}
                for finding in record["findings"]:
                    classes[finding["class"]].append(
                        int(finding["id"].removeprefix("REV-")))
                self.assertEqual(classes, TABLE[name])
                counted += len(classes["first-pass"]) + len(
                    classes["first-pass-miss"])
                misses += len(classes["first-pass-miss"])
        self.assertEqual((counted, misses), (20, 10))

    def test_a_finding_keeps_only_its_first_line(self) -> None:
        for name, record in committed().items():
            for finding in record["findings"]:
                with self.subTest(case=name, finding=finding["id"]):
                    self.assertEqual(sorted(finding), sorted(FINDING))
                    self.assertNotIn("\n", finding["first_line"])
                    self.assertTrue(finding["first_line"].startswith(
                        f"[{finding['id']}][{finding['severity']}]"))

    def test_the_check_names_each_fault(self) -> None:
        record = committed()["pr190-pass1"]

        def broken(change) -> list[str]:
            copied = copy.deepcopy(record)
            change(copied)
            return problems(copied)

        cases = {
            "missing at_cut.check_runs":
                lambda r: r["at_cut"].pop("check_runs"),
            "missing at_cut.issue.body":
                lambda r: r["at_cut"]["issue"].pop("body"),
            "missing findings[0].class":
                lambda r: r["findings"][0].pop("class"),
            "missing at_cut.issue.comments[1].body":
                lambda r: r["at_cut"]["issue"]["comments"][1].pop("body"),
            "missing at_cut.check_runs[0].name":
                lambda r: r["at_cut"]["check_runs"][0].pop("name"),
            "missing at_cut.check_runs[2].conclusion":
                lambda r: r["at_cut"]["check_runs"][2].pop("conclusion"),
            "issue comment 1 is not before the cut":
                lambda r: r["at_cut"]["issue"]["comments"][1].update(
                    created_at=r["cut"]),
            "pull_request body is not before the cut":
                lambda r: r["at_cut"]["pull_request"].update(
                    body_edited_at="2026-12-02T00:00:00Z"),
            "check run lint is not before the cut":
                lambda r: next(c for c in r["at_cut"]["check_runs"]
                               if c["name"] == "lint").update(
                    completed_at="2026-12-01T06:00:00Z"),
            "REV-3 has no class":
                lambda r: r["findings"][2].update({"class": "unknown"}),
            "issue comment 0 is by outsider, not a case account":
                lambda r: r["at_cut"]["issue"]["comments"][0].update(
                    author="outsider"),
            "pull_request is by reviewer-bot, not a case account":
                lambda r: r["at_cut"]["pull_request"].update(
                    author="reviewer-bot"),
        }
        for expected, change in cases.items():
            with self.subTest(fault=expected):
                found = broken(change)
                self.assertEqual(len(found), 1, found)
                self.assertTrue(found[0].startswith(expected), found)
        # Only #181's record holds a pull request comment.
        pull = copy.deepcopy(committed()["pr181-pass1"])
        pull["at_cut"]["pull_request"]["comments"][0].pop("body")
        self.assertEqual(problems(pull),
                         ["missing at_cut.pull_request.comments[0].body"])


if __name__ == "__main__":
    unittest.main()
