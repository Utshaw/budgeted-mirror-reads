#!/usr/bin/env python3
"""Local pure-Python verification of summarize(), loser distribution, SingleR solver,
and bootstrap statistics against existing real data and synthetic fixtures."""
import csv
import os
from pathlib import Path
import tempfile
import time
import unittest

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


if __name__ == "__main__":
    unittest.main()
