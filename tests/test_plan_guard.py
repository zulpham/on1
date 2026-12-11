"""Eval cases for plan_guard. Run: python3 -m unittest discover -s tests -v"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "plan_guard.py"
EXAMPLES = ROOT / "examples"


def run_guard(baseline, current, *extra):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(baseline), str(current), *extra],
        capture_output=True, text=True,
    )


def write(tmp, name, data):
    path = Path(tmp) / name
    path.write_text(json.dumps(data))
    return path


def plan(node, cost, time=None):
    node_dict = {"Node Type": node, "Total Cost": cost, "Relation Name": "orders"}
    if node == "Index Scan":
        node_dict["Index Name"] = "orders_customer_idx"
    if time is not None:
        node_dict["Actual Total Time"] = time
    return [{"Plan": node_dict}]


class PlanGuardEval(unittest.TestCase):
    def test_1_identical_plan_passes(self):
        result = run_guard(EXAMPLES / "baseline.json", EXAMPLES / "baseline.json")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_2_index_to_seq_scan_regression_fails(self):
        result = run_guard(EXAMPLES / "baseline.json", EXAMPLES / "current-regressed.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("orders_by_customer", result.stdout)
        self.assertIn("sequential scan", result.stdout)

    def test_3_benign_cost_drift_same_shape_passes(self):
        result = run_guard(EXAMPLES / "baseline.json", EXAMPLES / "current-benign.json")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_4_missing_guarded_query_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            baseline = write(tmp, "b.json", {"q1": plan("Index Scan", 8.0), "q2": plan("Index Scan", 9.0)})
            current = write(tmp, "c.json", {"q1": plan("Index Scan", 8.0)})
            result = run_guard(baseline, current)
            self.assertEqual(result.returncode, 1)
            self.assertIn("missing from current capture", result.stdout)

    def test_5_small_time_wobble_does_not_block(self):
        # 0.05ms -> 0.4ms is 8x but noise; the absolute-delta floor must hold.
        with tempfile.TemporaryDirectory() as tmp:
            baseline = write(tmp, "b.json", {"q": plan("Index Scan", 8.0, time=0.05)})
            current = write(tmp, "c.json", {"q": plan("Index Scan", 8.4, time=0.4)})
            result = run_guard(baseline, current)
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_6_different_parameter_literal_is_same_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_plan = plan("Index Scan", 8.0); base_plan[0]["Plan"]["Index Cond"] = "(customer_id = 42)"
            cur_plan = plan("Index Scan", 8.2); cur_plan[0]["Plan"]["Index Cond"] = "(customer_id = 98765)"
            baseline = write(tmp, "b.json", {"q": base_plan})
            current = write(tmp, "c.json", {"q": cur_plan})
            result = run_guard(baseline, current)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("shape changed", result.stdout)

    def test_7_malformed_input_is_an_error_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("not json")
            result = run_guard(bad, EXAMPLES / "baseline.json")
            self.assertEqual(result.returncode, 2)


    def test_8_empty_baseline_is_an_error_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            baseline = write(tmp, "b.json", {})
            current = write(tmp, "c.json", {"q": plan("Seq Scan", 1840.0)})
            self.assertEqual(run_guard(baseline, current).returncode, 2)

    def test_9_shape_change_without_cost_is_an_error_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            no_cost = [{"Plan": {"Node Type": "Seq Scan", "Relation Name": "orders"}}]
            baseline = write(tmp, "b.json", {"q": plan("Index Scan", 8.0)})
            current = write(tmp, "c.json", {"q": no_cost})
            self.assertEqual(run_guard(baseline, current).returncode, 2)

    def test_10_malformed_plan_node_is_an_error_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            baseline = write(tmp, "b.json", {"q": [{"Plan": "Seq Scan"}]})
            current = write(tmp, "c.json", {"q": plan("Seq Scan", 1840.0)})
            result = run_guard(baseline, current)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
