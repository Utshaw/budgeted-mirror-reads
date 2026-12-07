#!/usr/bin/env python3
"""Local pure-Python verification of summarize(), loser distribution, SingleR solver,
and bootstrap statistics against existing real data and synthetic fixtures."""
import csv
import os
from pathlib import Path
import tempfile
import time
import unittest

from analyze_conference import bootstrap_median_ci, fit_overload_analytic_model, paired_pct_ci
from export_linux_results import window_timeseries
from solve_singler import load_samples_us, solve_singler
from study_suite import TimedNoise
from tools import BLOCK, convert_msr_trace, generate_locality_trace, loser_distribution, prepare, read_rows, summarize


class ConferenceToolsTest(unittest.TestCase):
    def test_loser_distribution_exact(self):
        # 0..10ms: L=0; 10..20ms: L=1; 20..30ms: L=2; 30..100ms: L=0
        events = [
            (10_000_000, 1),
            (20_000_000, 1),
            (30_000_000, -1),
            (30_000_000, -1),
        ]
        dist = loser_distribution(events, 100_000_000)
        self.assertEqual(dist["peak"], 2)
        self.assertAlmostEqual(dist["nonzero_pct"], 20.0, places=3)
        self.assertAlmostEqual(dist["mean"], 0.30, places=3)
        self.assertEqual(dist["p95"], 2)
        self.assertEqual(dist["p99"], 2)

    def test_legacy_real_log_compatibility(self):
        legacy = Path("results/m4-unified-10s-r5/runs/rate120-a-r0-budget-9566-2-1/run")
        if Path(f"{legacy}-logical.csv").is_file():
            m = summarize(legacy)
            self.assertEqual(m["logical_reads"], 1200)
            self.assertEqual(m["failed_logical"], 0)
            self.assertEqual(m["peak_outstanding_losers"], 2)
            self.assertGreater(m["p999_us"], m["p99_us"])

    def test_synthetic_rw_and_cancel_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            pre = Path(tmp) / "run"
            with open(f"{pre}-logical.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["id", "offset", "start_ns", "end_ns", "drained_ns", "winner",
                            "issued", "permit", "admitted_ns", "is_write", "delay_us"])
                # Read 0 hedged + canceled loser
                w.writerow([0, 0, 0, 2_000_000, 2_500_000, 1, 2, 1, 0, 0, 1000])
                # Write 1 mirrored across both disks
                w.writerow([1, 4096, 3_000_000, 8_000_000, 8_000_000, 1, 2, 0, 3_000_000, 1, 0])
            with open(f"{pre}-replica.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["id", "attempt", "disk", "start_ns", "end_ns", "result", "valid",
                            "winner", "permits_at_submit", "permits_after_completion", "canceled"])
                w.writerow([0, 1, 0, 0, 2_500_000, -125, 0, 0, 0, 0, 1])  # -ECANCELED loser
                w.writerow([0, 2, 1, 1_000_000, 2_000_000, BLOCK, 1, 1, 1, 1, 0])
                w.writerow([1, 1, 0, 3_000_000, 7_000_000, BLOCK, 1, 0, 0, 0, 0])
                w.writerow([1, 2, 1, 3_000_000, 8_000_000, BLOCK, 1, 1, 0, 0, 0])

            m = summarize(pre)
            self.assertEqual(m["logical_read_ops"], 1)
            self.assertEqual(m["logical_write_ops"], 1)
            self.assertEqual(m["hedges_issued"], 1)
            self.assertEqual(m["hedges_won"], 1)
            self.assertEqual(m["ecanceled_replicas"], 1)
            self.assertEqual(m["invalid_replicas"], 0)
            self.assertAlmostEqual(m["replicas_per_success"], 2.0, places=3)

    def test_singler_solver(self):
        # Heavy-tailed bimodal synthetic samples: 90% @ 5ms, 10% @ 50ms
        samples = [5000.0] * 900 + [50000.0] * 100
        d, q, pred_p99, extra = solve_singler(samples, budget_beta=0.10, target_pct=0.99)
        self.assertGreaterEqual(d, 4000)
        self.assertLessEqual(extra, 0.101)
        self.assertLess(pred_p99, 50000.0)

        cal_csv = Path("results/m4-unified-10s-r5/calibration/paced-moderate-logical.csv")
        if cal_csv.is_file():
            real_samples = load_samples_us([cal_csv])
            d_r, q_r, _, extra_r = solve_singler(real_samples, budget_beta=0.15, target_pct=0.99)
            self.assertGreater(d_r, 0)
            self.assertLessEqual(q_r, 1.0)
            self.assertLessEqual(extra_r, 0.16)

    def test_timed_noise_on_linux(self):
        if not hasattr(os, "O_DIRECT"):
            self.skipTest("O_DIRECT requires Linux")
        with tempfile.TemporaryDirectory(dir="/var/tmp") as tmp:
            p = Path(tmp) / "noise.dat"
            prepare([p], 1)
            try:
                with TimedNoise(p, 2, 720) as n:
                    time.sleep(0.15)
            except OSError as exc:
                self.skipTest(f"O_DIRECT not supported on temp fs: {exc}")
            # On WSL/tmpfs O_DIRECT may raise EINVAL inside worker, skip gracefully if tmpfs
            if any("EINVAL" in r.get("error", "") for r in n.records):
                self.skipTest("O_DIRECT rejected on temp filesystem")
            n.check()

    def test_trace_generators(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "loc.csv"
            generate_locality_trace(out, 200, 16, 200, write_pct=25, seed=720)
            lines = out.read_text().splitlines()
            self.assertEqual(len(lines), 201)
            msr = Path(tmp) / "msr.csv"
            msr.write_text("1000000,hm,0,Read,8192,4096,100\n2000000,hm,0,Write,16384,4096,100\n")
            conv = Path(tmp) / "conv.csv"
            convert_msr_trace(msr, conv, target_mib=16)
            self.assertEqual(conv.read_text().splitlines()[1], "0,0,8192")
            self.assertEqual(conv.read_text().splitlines()[2], "100000000,1,16384")

    def test_window_timeseries(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "runs" / "r422-stall-burst-rep0-fix-p90"
            rdir.mkdir(parents=True)
            with open(rdir / "run-logical.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["id", "offset", "start_ns", "end_ns", "drained_ns", "winner",
                            "issued", "permit", "admitted_ns", "is_write", "delay_us"])
                # Bin 0: request finishes at 10ms, loser drains at 210ms (200ms loser span in 1s bin -> l_mean=0.2)
                w.writerow([0, 0, 0, 10_000_000, 210_000_000, 1, 2, 0, 0, 0, 5000])
                w.writerow([1, 4096, 1_100_000_000, 1_105_000_000, 1_105_000_000, 0, 1, 0, 1_100_000_000, 0, 5000])
            ts = window_timeseries(Path(tmp) / "runs", bin_s=1.0, max_s=3.0)
            self.assertEqual(len(ts), 2)
            self.assertAlmostEqual(ts[0]["l_mean_med"], 0.2, places=3)
            self.assertEqual(ts[0]["l_max_max"], 1)
            self.assertAlmostEqual(ts[1]["p99_med_ms"], 5.0, places=3)

    def test_bootstrap_and_analytic_model(self):
        ci = bootstrap_median_ci([10, 11, 12, 13, 14, 15, 16, 17, 18, 19])
        self.assertAlmostEqual(ci["med"], 14.5)
        self.assertLessEqual(ci["lo"], ci["med"])
        self.assertGreaterEqual(ci["hi"], ci["med"])

        fake_ov = [
            {"scenario": "none", "rate": "456", "label": "lb", "repeat": "0",
             "useful_reads_per_sec": "454.5", "replicas_per_success": "1.000", "p99_us": "133820"},
            {"scenario": "none", "rate": "526", "label": "lb", "repeat": "0",
             "useful_reads_per_sec": "492.2", "replicas_per_success": "1.000", "p99_us": "820500"},
            {"scenario": "none", "rate": "456", "label": "fix-p90", "repeat": "0",
             "useful_reads_per_sec": "375.0", "replicas_per_success": "1.678", "p99_us": "2507020"},
            {"scenario": "none", "rate": "456", "label": "ratecap-20", "repeat": "0",
             "useful_reads_per_sec": "440.5", "replicas_per_success": "1.200", "p99_us": "445670"},
        ]
        m = fit_overload_analytic_model(fake_ov)
        self.assertGreater(m["goodput_r2"], 0.90)
        self.assertLess(m["goodput_rmse"], 15.0)

    def test_step2_ablation_and_nvme_audit_plans(self):
        from types import SimpleNamespace
        from study_suite import suite_plan

        cal = {"combined_lb_iops": 496, "p75_us": 16600, "p90_us": 23356, "p95_us": 28596}
        ab_args = SimpleNamespace(suite="ablation", rates=None, scenarios=None, base_rate=350, p90_us=9566)
        rates, scens, cfgs = suite_plan(ab_args, cal)
        self.assertEqual(rates, [round(496 * 0.92), round(496 * 1.06)])
        self.assertEqual(scens, ["none"])
        by_name = {c["name"]: c for c in cfgs}
        for name in ("bud-4-4-p90", "early-4-4-p90", "bud-4-0-p90", "early-4-0-p90", "t-only-4-p90"):
            self.assertEqual(by_name[name]["delay_us"], 23356)
        self.assertEqual(by_name["t-only-4-p90"]["permits"], 4096)
        self.assertEqual(by_name["t-only-4-p90"]["threshold"], 4)
        for name in ("bud-4-4-d13", "early-4-4-d13", "t-only-4-d13"):
            self.assertEqual(by_name[name]["delay_us"], round(23356 * 1.30))

        nv_cal = {"combined_lb_iops": 202282, "p75_us": 68, "p90_us": 85, "p95_us": 91}
        nv_args = SimpleNamespace(suite="nvme-audit", rates=None, scenarios=None, base_rate=202282, p90_us=85)
        n_rates, n_scens, n_cfgs = suite_plan(nv_args, nv_cal)
        self.assertEqual(n_rates, [round(202282 * 0.65), round(202282 * 0.98)])
        self.assertEqual(n_scens, ["none", "a"])
        nv_names = {c["name"]: c for c in n_cfgs}
        self.assertEqual(nv_names["fix-d13-nvme"]["delay_us"], nv_names["bud-4-4-nvme"]["delay_us"])
        self.assertEqual(nv_names["early-4-4-nvme"]["delay_us"], nv_names["bud-4-4-nvme"]["delay_us"])

    def test_step3_primary_cdf_and_matched_cost(self):
        from types import SimpleNamespace
        from analyze_conference import interp_frontier, matched_cost_summary
        from solve_singler import load_primary_samples_us
        from study_suite import suite_plan

        with tempfile.TemporaryDirectory() as tmp:
            pre = Path(tmp) / "sr"
            with open(f"{pre}-logical.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["id", "offset", "start_ns", "end_ns", "drained_ns", "winner",
                            "issued", "permit", "admitted_ns", "is_write", "delay_us"])
                w.writerow([0, 0, 0, 10_000_000, 30_000_000, 1, 2, 0, 0, 0, 5000])
                w.writerow([1, 4096, 1_000_000, 9_000_000, 9_000_000, 0, 2, 0, 1_000_000, 1, 0])
            with open(f"{pre}-replica.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["id", "attempt", "disk", "start_ns", "end_ns", "result", "valid",
                            "winner", "permits_at_submit", "permits_after_completion", "canceled"])
                w.writerow([0, 1, 0, 0, 30_000_000, BLOCK, 1, 0, 0, 0, 0])
                w.writerow([0, 2, 1, 5_000_000, 10_000_000, BLOCK, 1, 1, 0, 0, 0])
                w.writerow([1, 1, 0, 1_000_000, 8_000_000, BLOCK, 1, 0, 0, 0, 0])
                w.writerow([1, 2, 1, 1_000_000, 9_000_000, BLOCK, 1, 1, 0, 0, 0])
            pri = load_primary_samples_us([pre])
            self.assertEqual(pri, [30000.0])

        self.assertAlmostEqual(interp_frontier([(1.0, 100.0, "lb"), (1.2, 60.0, "fx")], 1.1), 80.0)
        self.assertIsNone(interp_frontier([(1.0, 100.0, "lb"), (1.1, 80.0, "fx")], 1.25))

        cal = {"combined_lb_iops": 496, "p75_us": 16600, "p90_us": 23356, "p95_us": 28596}
        sr_args = SimpleNamespace(suite="singler-audit", rates=None, scenarios=None, base_rate=350, p90_us=9566)
        rates, scens, cfgs = suite_plan(sr_args, cal)
        self.assertEqual(rates, [round(496 * 0.40), round(496 * 0.72)])
        self.assertEqual(scens, ["a", "both"])
        self.assertEqual([c["name"] for c in cfgs], ["singler-iter-10", "singler-iter-20", "singler-iter-35"])

        rep = matched_cost_summary([
            {"scenario": "both", "rate": "198", "label": "lb", "repeat": "0", "replicas_per_success": "1.0", "p99_us": "100000"},
            {"scenario": "both", "rate": "198", "label": "ratecap-20", "repeat": "0", "replicas_per_success": "1.20", "p99_us": "103400"},
            {"scenario": "both", "rate": "198", "label": "fix-d17", "repeat": "0", "replicas_per_success": "1.198", "p99_us": "79800"},
        ])
        self.assertEqual(rep["both|198"]["matches"]["ratecap-20"]["within_tol"]["fixed"]["label"], "fix-d17")


if __name__ == "__main__":
    unittest.main()
