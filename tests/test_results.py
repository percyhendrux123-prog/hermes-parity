"""Recompute the numbers in README "Results" from the committed evidence under results/."""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from hermes_parity import checkpoint, differ, grouper, report  # noqa: E402

SAME = REPO / "results" / "2026-11-25-v0.23.3-vs-v0.23.4"
SEEDED = REPO / "results" / "2026-11-25-v0.23.3-vs-seeded-copy"


def diffs_on_file(run_dir: Path) -> list[dict]:
    return [json.loads(line) for line in (run_dir / "diffs.jsonl").read_text().splitlines() if line.strip()]


def meta(run_dir: Path) -> dict:
    return json.loads((run_dir / "run.json").read_text())


def results_text() -> str:
    text = (REPO / "README.md").read_text()
    return " ".join(text.split("\n## Results\n", 1)[1].split("\n## ", 1)[0].split())


def recompute(run_dir: Path) -> list[dict]:
    """Run the differ again on the stored checkpoints, and check run.json's per-run counts."""
    out = []
    for run in meta(run_dir)["runs"]:
        sides = {}
        for side in ("old", "new"):
            path = run_dir / "checkpoints" / f"{run['scenario']}.{run['mode']}.{side}.jsonl"
            assert path.exists(), path
            sides[side] = checkpoint.read(path)
            assert len(sides[side]) == run[f"{side}_steps"], path
            assert sum(r["kind"] == "api_request" for r in sides[side]) == run[f"{side}_api_requests"], path
            assert not any(checkpoint.validate(r) for r in sides[side]), path
        found = differ.diff(sides["old"], sides["new"], context={"scenario": run["scenario"], "mode": run["mode"]})
        assert len(found) == run["diffs"], (run["scenario"], run["mode"], len(found))
        out.extend(found)
    return out


def without_offset(diffs: list[dict]) -> list[str]:
    return sorted(json.dumps({k: v for k, v in d.items() if k != "offset"}, sort_keys=True) for d in diffs)


class RecomputeTests(unittest.TestCase):
    def test_diffs_follow_from_the_checkpoints(self):
        for run_dir in (SAME, SEEDED):
            with self.subTest(run_dir.name):
                # Offsets need the raw bytes, which are never stored; everything else must match.
                self.assertEqual(without_offset(recompute(run_dir)), without_offset(diffs_on_file(run_dir)))

    def test_reports_follow_from_run_and_diffs(self):
        for run_dir in (SAME, SEEDED):
            with self.subTest(run_dir.name):
                built = report.build(run_dir)
                self.assertEqual(built, json.loads((run_dir / "report.json").read_text()))
                self.assertEqual(report.markdown(built), (run_dir / "report.md").read_text())

    def test_readme_version_pair(self):
        text = results_text()
        m = meta(SAME)
        self.assertIn(f"OLD `{m['old']['sha']}`", text)
        self.assertIn(f"NEW `{m['new']['sha']}`", text)
        self.assertEqual(m["modes"], ["A", "B"])
        self.assertIn("Modes A and B", text)
        scenarios = {r["scenario"] for r in m["runs"]}
        self.assertEqual(scenarios, {p.name for p in (REPO / "scenarios").iterdir() if p.is_dir()})
        self.assertEqual(len(scenarios), 4)
        self.assertIn("four synthetic scenarios", text)
        self.assertEqual(diffs_on_file(SAME), [])
        self.assertIn("Zero differences", text)
        self.assertTrue(all(r["old_status"] == r["new_status"] == "ok" for r in m["runs"]))

    def test_readme_seeded_numbers(self):
        text = results_text()
        groups = grouper.group(diffs_on_file(SEEDED))
        self.assertEqual(len(groups), 3)
        self.assertIn("Exactly three fingerprints", text)
        counts = {g["count"] for g in groups}
        self.assertEqual(len(counts), 1)
        self.assertIn(f"{counts.pop()} records each", text)
        offsets = [{d["offset"] for d in diffs_on_file(SEEDED) if grouper.fingerprint(d) == g["fingerprint"]}
                   for g in groups]
        self.assertTrue(all(len(o) == 1 for o in offsets), offsets)
        claimed = re.search(r"byte offsets (\d+), (\d+) and (\d+)", text)
        self.assertIsNotNone(claimed)
        self.assertEqual(sorted(map(int, claimed.groups())), sorted(o.pop() for o in offsets))


if __name__ == "__main__":
    unittest.main()
