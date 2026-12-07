#!/usr/bin/env python3
"""Prepare test files, validate logs, and run the experiment matrix."""
import argparse
import csv
import math
import os
from pathlib import Path
import random
import signal
import struct
import subprocess
import tempfile
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from statistics import median

BLOCK = 4096
MODES = (
    "round-robin",
    "less-busy",
    "fixed",
    "fixed-cancel",
    "single-r",
    "budget",
    "budget-early",
    "budget-cancel",
    "rate-cap",
    "adaptive",
    "adaptive-budget",
)
INTERFERENCE_ORDER = ("none", "a", "b", "both")


def prepare(paths, mib):
    if mib < 1:
        raise ValueError("file size must be at least 1 MiB")
    if len({path.resolve() for path in paths}) != len(paths) or any(
        path.exists() for path in paths
    ):
        raise ValueError("use distinct output paths that do not already exist")
    created = []
    try:
        with ExitStack() as stack:
            files = []
            for path in paths:
                files.append(stack.enter_context(path.open("xb")))
                created.append(path)
            for block in range(mib * 256):
                record = struct.pack("<Q", block) * (BLOCK // 8)
                for file in files:
                    file.write(record)
            for file in files:
                file.flush()
                os.fsync(file.fileno())
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise


def read_rows(path):
    with path.open(newline="") as stream:
        return [{key: int(value) for key, value in row.items()}
                for row in csv.DictReader(stream)]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def percentile(samples, p):
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, math.ceil(len(ordered) * p) - 1)] if ordered else math.nan


def loser_distribution(loser_events, total_span_ns):
    """Compute time-weighted distribution of concurrently in-flight residual losers L(t)."""
    if not loser_events or total_span_ns <= 0:
        return {"mean": 0.0, "p95": 0, "p99": 0, "peak": 0, "nonzero_pct": 0.0}
    events = sorted(loser_events)
    time_by_level = defaultdict(int)
    active = 0
    peak = 0
    last_t = events[0][0]
    nonzero_ns = 0
    for t, change in events:
        if t > last_t:
            dt = t - last_t
            time_by_level[active] += dt
            if active > 0:
                nonzero_ns += dt
            last_t = t
        active += change
        peak = max(peak, active)
    covered = sum(time_by_level.values())
    if total_span_ns > covered:
        time_by_level[0] += total_span_ns - covered

    weighted_sum = sum(level * dt for level, dt in time_by_level.items())
    mean_l = weighted_sum / total_span_ns

    def weighted_pct(q):
        target = q * total_span_ns
        cum = 0
        for level in sorted(time_by_level):
            cum += time_by_level[level]
            if cum >= target:
                return level
        return peak

    return {
        "mean": mean_l,
        "p95": weighted_pct(0.95),
        "p99": weighted_pct(0.99),
        "peak": peak,
        "nonzero_pct": 100.0 * nonzero_ns / total_span_ns,
    }


def summarize(prefix, verify_payload=True):
    logical = read_rows(Path(f"{prefix}-logical.csv"))
    replicas = read_rows(Path(f"{prefix}-replica.csv"))
    grouped = defaultdict(list)
    for row in replicas:
        grouped[row["id"]].append(row)
    require(logical and len(grouped) == len(logical), "logical/replica ID mismatch")

    latencies, read_latencies, write_latencies, cleanup, loser_events = [], [], [], [], []
    alternate_wins = 0
    duplicates = 0
    read_count = 0
    read_replicas = 0
    read_successes = 0
    write_count = 0

    for expected_id, row in enumerate(logical):
        require(row["id"] == expected_id, "missing or repeated logical ID")
        is_write = bool(row.get("is_write", 0))
        copies = sorted(grouped.get(row["id"], []), key=lambda copy: copy["attempt"])
        expected_issued = (2,) if is_write else (1, 2)
        require(row["issued"] in expected_issued and len(copies) == row["issued"],
                "missing completion or unexpected replica count")
        require([copy["attempt"] for copy in copies] == list(range(1, len(copies) + 1)),
                "duplicate or missing replica ID")
        require(len({copy["disk"] for copy in copies}) == len(copies),
                "both copies targeted the same disk")
        require(all(row["start_ns"] <= copy["start_ns"] <= copy["end_ns"]
                    for copy in copies), "invalid replica timestamps")
        require(all(copy["valid"] == 0 or copy["result"] == BLOCK for copy in copies),
                "an incomplete replica was marked valid")
        drained = max(copy["end_ns"] for copy in copies)
        require(drained == row["drained_ns"], "drain time disagrees with replica log")

        winners = [copy for copy in copies if copy["winner"]]
        valid = [copy for copy in copies if copy["valid"]]
        lat = (row["end_ns"] - row["start_ns"]) / 1000

        if is_write:
            write_count += 1
            require(row["permit"] == 0, "write request held a hedge permit")
            if row["winner"] >= 0:
                require(len(winners) == 1 and len(valid) == 2 and
                        winners[0]["disk"] == row["winner"] and
                        row["end_ns"] == winners[0]["end_ns"] == drained,
                        "invalid mirrored write completion")
                latencies.append(lat)
                write_latencies.append(lat)
            else:
                require(not winners and len(valid) < 2 and row["end_ns"] == drained,
                        "failed write finished early")
        else:
            read_count += 1
            read_replicas += len(copies)
            if row["winner"] >= 0:
                require(len(winners) == 1 and winners[0]["valid"] and
                        winners[0]["disk"] == row["winner"] and
                        row["end_ns"] == winners[0]["end_ns"] ==
                        min(copy["end_ns"] for copy in valid),
                        "invalid first successful read")
                read_successes += 1
                latencies.append(lat)
                read_latencies.append(lat)
                if len(copies) == 2:
                    cleanup.append((drained - row["end_ns"]) / 1000)
                    alternate_wins += winners[0]["attempt"] == 2
                    if drained > row["end_ns"]:
                        loser_events.extend(((row["end_ns"], 1), (drained, -1)))
            else:
                require(not winners and not valid and row["end_ns"] == drained,
                        "failed logical read finished before all attempts failed")
            require(not row["permit"] or len(copies) == 2, "permit without a duplicate")
            duplicates += len(copies) - 1

    span_ns = max(row["drained_ns"] for row in logical) - logical[0]["start_ns"]
    loser_stats = loser_distribution(loser_events, span_ns)
    duration = span_ns / 1e9
    return {
        "logical_reads": len(logical),
        "logical_read_ops": read_count,
        "logical_write_ops": write_count,
        "failed_logical": len(logical) - len(latencies),
        "invalid_replicas": sum(not row["valid"] and not row.get("canceled", 0) for row in replicas),
        "ecanceled_replicas": sum(row.get("canceled", 0) for row in replicas),
        "p50_us": percentile(latencies, .50),
        "p95_us": percentile(latencies, .95),
        "p99_us": percentile(latencies, .99),
        "p999_us": percentile(latencies, .999),
        "read_p99_us": percentile(read_latencies, .99) if read_latencies else math.nan,
        "read_p999_us": percentile(read_latencies, .999) if read_latencies else math.nan,
        "write_p99_us": percentile(write_latencies, .99) if write_latencies else math.nan,
        "useful_reads_per_sec": len(latencies) / duration if duration else math.nan,
        "replica_reads": len(replicas),
        "replica_bytes": sum(max(0, row["result"]) for row in replicas),
        "duplicate_fraction": duplicates / read_count if read_count else 0.0,
        "hedges_issued": duplicates,
        "hedges_won": alternate_wins,
        "replicas_per_success": read_replicas / read_successes if read_successes else math.nan,
        "alternate_wins": alternate_wins,
        "peak_outstanding_losers": loser_stats["peak"],
        "losers_mean": loser_stats["mean"],
        "losers_p95": loser_stats["p95"],
        "losers_p99": loser_stats["p99"],
        "losers_nonzero_pct": loser_stats["nonzero_pct"],
        "peak_active_permits": max(row["permits_at_submit"] for row in replicas),
        "cleanup_p99_us": percentile(cleanup, .99),
    }


def run(binary, a, b, prefix, mode, count, depth, delay, permits, threshold, seed,
        rate=0, extra_args=None):
    cmd = [str(binary.resolve()), str(a), str(b), mode, str(count), str(depth),
           str(delay), str(permits), str(threshold), str(seed), str(prefix)]
    if rate:
        cmd.append(str(rate))
    if extra_args:
        cmd.extend(str(item) for item in extra_args)
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)


def finished(process, expected=0):
    output, _ = process.communicate(timeout=300)
    if process.returncode != expected:
        raise RuntimeError(f"mirror exited with {process.returncode}: {output.strip()}")
    return output


def smoke(binary):
    with tempfile.TemporaryDirectory(prefix="csc720-", dir="/var/tmp") as directory:
        root = Path(directory)
        a, b = root / "a.dat", root / "b.dat"
        prepare([a, b], 1)
        offsets = None
        for mode in MODES:
            prefix = root / mode
            extra = []
            if mode == "single-r":
                extra = ["--hedge-prob", "0.5"]
            elif mode == "rate-cap":
                extra = ["--extra-load", "0.25", "--rate-cap-burst", "4"]
            elif mode in ("adaptive", "adaptive-budget"):
                extra = ["--adapt-quantile", "0.90", "--adapt-mult", "1.0", "--adapt-window", "32"]
            extra += ["--warmup-reads", "16"]
            finished(run(binary, a, b, prefix, mode, 256, 8, 0, 1, 0, 720, extra_args=extra))
            result = summarize(prefix)
            rows = read_rows(Path(f"{prefix}-logical.csv"))
            trace = [row["offset"] for row in rows]
            offsets = trace if offsets is None else offsets
            require(trace == offsets, f"{mode}: policies used different offsets")
            require(result["failed_logical"] == result["invalid_replicas"] == 0, mode)
            if mode in ("round-robin", "less-busy"):
                require(result["replica_reads"] == 256, mode)
            if mode == "round-robin":
                require(all(row["winner"] == row["id"] % 2 for row in rows), mode)
            if mode in ("fixed", "fixed-cancel"):
                require(result["replica_reads"] + result["ecanceled_replicas"] <= 512 and
                        result["peak_active_permits"] == 0, mode)
                if mode == "fixed":
                    require(result["replica_reads"] == 512, mode)
            if mode in ("budget", "budget-early", "budget-cancel"):
                require(result["peak_active_permits"] == 1 and
                        256 <= result["replica_reads"] <= 512, mode)
            if mode == "rate-cap":
                # 0.25 * 256 + burst 4 -> bounded duplicates
                require(result["replica_reads"] <= 256 + int(0.25 * 256) + 5, mode)
            if mode == "single-r":
                dups = result["replica_reads"] - 256
                require(40 < dups < 220, f"unexpected single-r duplicates: {dups}")

        # Verify Poisson and Burst arrival determinism + Mixed R/W
        for arr in ("poisson", "burst"):
            traces_arr = []
            for mode in ("less-busy", "budget"):
                prefix = root / f"arr-{arr}-{mode}"
                finished(run(binary, a, b, prefix, mode, 128, 8, 500, 2, 1, 720,
                             rate=200, extra_args=["--arrival", arr, "--burst-rate", "600"]))
                rows = read_rows(Path(f"{prefix}-logical.csv"))
                traces_arr.append([(r["start_ns"], r["offset"]) for r in rows])
            require(traces_arr[0] == traces_arr[1], f"{arr}: arrival/offset trace mismatch")
            require(any(traces_arr[0][i][0] > 0 for i in range(1, len(traces_arr[0]))), arr)

        # Verify 70/30 mixed R/W keeps files valid and issues dual writes
        prefix = root / "mixed-rw"
        finished(run(binary, a, b, prefix, "budget", 100, 8, 0, 2, 1, 720,
                     extra_args=["--write-pct", "30"]))
        rw_res = summarize(prefix)
        require(rw_res["failed_logical"] == 0 and rw_res["invalid_replicas"] == 0, "mixed R/W")
        require(10 <= rw_res["logical_write_ops"] <= 50, "unexpected write count")
        # Read everything cleanly afterwards
        prefix_chk = root / "post-write-read"
        finished(run(binary, a, b, prefix_chk, "round-robin", 256, 8, 0, 0, 0, 720))
        require(summarize(prefix_chk)["invalid_replicas"] == 0, "writes corrupted payload pattern")

        # Verify trace replay CSV
        trace_csv = root / "sample_trace.csv"
        trace_csv.write_text(
            "start_ns,is_write,offset_bytes\n"
            "0,0,0\n"
            "2000000,1,4096\n"
            "5000000,0,8192\n"
        )
        prefix_tr = root / "trace-replay"
        finished(run(binary, a, b, prefix_tr, "budget", 3, 4, 500, 1, 1, 720,
                     extra_args=["--trace", str(trace_csv)]))
        tr_res = summarize(prefix_tr)
        require(tr_res["failed_logical"] == 0 and tr_res["logical_write_ops"] == 1, "trace write failed")
        tr_rows = read_rows(Path(f"{prefix_tr}-logical.csv"))
        require([(r["start_ns"], r["is_write"], r["offset"]) for r in tr_rows] ==
                [(0, 0, 0), (2000000, 1, 4096), (5000000, 0, 8192)], "trace replay mismatch")

        # Zero-permits boundary
        prefix = root / "zero-permits"
        finished(run(binary, a, b, prefix, "budget", 64, 8, 0, 0, 0, 720))
        require(summarize(prefix)["replica_reads"] == 64, "zero permit cap")

        # Deterministic corrupt/valid release-order checks
        a.write_bytes(bytes(BLOCK))
        b.write_bytes(b"x" * BLOCK)
        prefix = root / "one-invalid"
        finished(run(binary, a, b, prefix, "fixed", 32, 4, 0, 1, 0, 720))
        result = summarize(prefix)
        require(result["failed_logical"] == 0 and result["invalid_replicas"] == 32,
                "failed replica prevented a successful hedge")
        a.write_bytes(b"x" * BLOCK)
        prefix = root / "both-invalid"
        finished(run(binary, a, b, prefix, "budget", 32, 1, 0, 1, 0, 720), expected=2)
        result = summarize(prefix)
        require(result["failed_logical"] == 32 and result["replica_reads"] == 64,
                "both-invalid requests did not drain")
        completions = read_rows(Path(f"{prefix}-replica.csv"))
        require([row["permits_after_completion"] for row in completions] == [1, 0] * 32,
                "the permit must remain held until the second completion")

        a.write_bytes(bytes(BLOCK))
        b.write_bytes(bytes(BLOCK))
        for release_mode, expected_permits in (("budget", [1, 0] * 32), ("budget-early", [0, 0] * 32)):
            prefix = root / f"{release_mode}-release"
            finished(run(binary, a, b, prefix, release_mode, 32, 1, 0, 1, 0, 720))
            rel_result = summarize(prefix)
            require(rel_result["replica_reads"] == 64 and rel_result["peak_active_permits"] == 1,
                    f"{release_mode} release check failed")
            require(all(row["permit"] == 1 for row in read_rows(Path(f"{prefix}-logical.csv"))),
                    f"{release_mode} permit flag was not recorded")
            rel_completions = read_rows(Path(f"{prefix}-replica.csv"))
            require([row["permits_after_completion"] for row in rel_completions] == expected_permits,
                    f"{release_mode} unexpected permit release order")

        prefix = root / "interrupt"
        process = run(binary, a, b, prefix, "fixed", 1000000, 32, 0, 1, 0, 720)
        time.sleep(.2)
        process.send_signal(signal.SIGINT)
        finished(process, expected=130)
        result = summarize(prefix)
        require(0 < result["logical_reads"] < 1000000 and result["failed_logical"] == 0,
                "interrupted run failed to drain cleanly")

        prefix = root / "paced-short-read"
        with run(binary, a, b, prefix, "disk-a", 32, 4, 0, 0, 0, 720, rate=100) as process:
            require(process.stdout.readline().startswith("Origin monotonic ns: "),
                    "paced reader failed to start")
            time.sleep(.05)
            a.write_bytes(b"")
            finished(process, expected=2)
        result = summarize(prefix)
        rows = read_rows(Path(f"{prefix}-logical.csv"))
        require(len(rows) == 32 and 0 < result["failed_logical"] <= 32, "short read did not fail")
        require(all(row["start_ns"] == i * 10_000_000 and
                    row["admitted_ns"] >= row["start_ns"] for i, row in enumerate(rows)),
                "paced starts or admissions do not match the arrival trace")
        require(any(row["result"] == 0 and not row["valid"]
                    for row in read_rows(Path(f"{prefix}-replica.csv"))),
                "short read completion was not logged")
    print("Smoke tests passed for all policies, arrivals, R/W, cancel, traces, and shutdown.")


@contextmanager
def interference(targets, depth, directory):
    processes = []
    with ExitStack() as stack:
        try:
            for index, target in enumerate(targets):
                log = stack.enter_context((directory / f"fio-{index}.txt").open("w"))
                args = ["fio", "--name=interference", f"--filename={target}",
                        "--ioengine=io_uring", "--direct=1", "--rw=randread", "--bs=4k",
                        f"--iodepth={depth}", "--time_based", "--runtime=86400",
                        "--readonly", "--eta=never"]
                processes.append(subprocess.Popen(args, stdout=log, stderr=log))
            if processes:
                time.sleep(.75)
            yield processes
        finally:
            for process in processes:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
            for process in processes:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def experiment(args):
    if not args.smoke_only:
        require(args.a.stat().st_dev != args.b.stat().st_dev,
                "benchmark replicas must be on separate filesystems; use --smoke-only for WSL")
        require(args.repeats >= 3, "use at least three repetitions for benchmark runs")
    if args.interference != ["none"]:
        require(args.noise_a is not None and args.noise_b is not None,
                "provide --noise-a and --noise-b for interference")
        paths = [args.a, args.b, args.noise_a, args.noise_b]
        require(len({(p.stat().st_dev, p.stat().st_ino) for p in paths}) == len(paths),
                "all replica and interference files must be distinct")
        require(args.a.stat().st_dev == args.noise_a.stat().st_dev and
                args.b.stat().st_dev == args.noise_b.stat().st_dev,
                "each noise file must be on the same filesystem as its target replica")

    args.output.mkdir(parents=True, exist_ok=False)
    strategies = [("round-robin", 0, 0, 0), ("less-busy", 0, 0, 0)]
    strategies += [("fixed", delay, 0, 0) for delay in args.delays]
    strategies += [("budget", delay, cap, args.threshold)
                   for delay in args.delays for cap in args.permits]
    columns = None
    with (args.output / "summary.csv").open("w", newline="") as table:
        for load in args.depths:
            for scenario in args.interference:
                targets = {"none": [], "a": [args.noise_a], "b": [args.noise_b],
                           "both": [args.noise_a, args.noise_b]}[scenario]
                for repeat in range(args.repeats):
                    cases = list(strategies)
                    if scenario == "none" and load == args.depths[0] and args.threshold:
                        cases.append(("budget", args.delays[0], args.permits[0], 0))
                    shift = repeat % len(cases)
                    for mode, delay, cap, threshold in cases[shift:] + cases[:shift]:
                        case = f"d{load}-{scenario}-r{repeat}-{mode}-{delay}-{cap}-{threshold}"
                        directory = args.output / case
                        directory.mkdir()
                        prefix = directory / "run"
                        print(case, flush=True)
                        with interference(targets, args.noise_depth, directory) as processes:
                            require(all(p.poll() is None for p in processes),
                                    f"interference startup failed; see {directory}")
                            finished(run(args.binary, args.a, args.b, prefix, mode,
                                         args.count, load, delay, cap, threshold, args.seed))
                            require(all(p.poll() is None for p in processes),
                                    f"interference ended early; see {directory}")
                        summary = summarize(prefix)
                        require(summary["invalid_replicas"] == 0, f"invalid replica in {directory}")
                        row = {"case": case, "environment": "smoke" if args.smoke_only else "benchmark",
                               "mode": mode, "depth": load, "interference": scenario,
                               "repeat": repeat, "seed": args.seed, "delay_us": delay,
                               "permit_limit": cap, "threshold": threshold, **summary}
                        if columns is None:
                            columns = csv.DictWriter(table, fieldnames=row.keys(), lineterminator="\n")
                            columns.writeheader()
                        columns.writerow(row)
                        table.flush()


def generate_locality_trace(out_path, count, total_mib, rate, write_pct=20, seed=720):
    """Generate a realistic block trace with Zipfian hot spots, sequential runs,
    Poisson bursts, and read/write mix: start_ns,is_write,offset_bytes."""
    rng = random.Random(seed)
    blocks = (total_mib * 1024 * 1024) // BLOCK
    hot_blocks = max(256, blocks // 10)  # 10% hot working set receives ~75% accesses
    seq_cursor = 0
    seq_left = 0
    t_ns = 0
    with Path(out_path).open("w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["start_ns", "is_write", "offset_bytes"])
        for i in range(count):
            if i > 0:
                u = max(1e-12, rng.random())
                dt = max(1, round(-math.log(u) * 1e9 / rate))
                t_ns += dt
            is_wr = 1 if rng.randrange(100) < write_pct else 0
            if seq_left > 0:
                blk = seq_cursor % blocks
                seq_cursor += 1
                seq_left -= 1
            elif rng.random() < 0.20:
                # Start a 4..16-block sequential run
                seq_cursor = rng.randrange(blocks)
                blk = seq_cursor
                seq_cursor += 1
                seq_left = rng.randint(3, 15)
            elif rng.random() < 0.75:
                # Hot working set (Pareto/power skew)
                blk = int((rng.random() ** 2.2) * hot_blocks) % blocks
            else:
                blk = rng.randrange(blocks)
            w.writerow([t_ns, is_wr, blk * BLOCK])


def convert_msr_trace(msr_csv, out_path, target_mib, max_rows=50000, rate_scale=1.0):
    """Convert MSR Cambridge CSV (Timestamp,Hostname,Disk,Type,Offset,Size,Response)
    to 4 KiB-aligned start_ns,is_write,offset_bytes."""
    blocks = (target_mib * 1024 * 1024) // BLOCK
    base_ts = None
    rows = []
    with Path(msr_csv).open(newline="") as f:
        reader = csv.reader(f)
        for parts in reader:
            if len(parts) < 5 or not parts[0].strip().lstrip("-").isdigit():
                continue
            ts = int(parts[0])
            op = parts[3].strip().lower()
            off = int(parts[4])
            if base_ts is None:
                base_ts = ts
            # Windows FILETIME = 100 ns units
            t_ns = max(0, round(((ts - base_ts) * 100) / rate_scale))
            is_wr = 1 if op.startswith("w") else 0
            aligned = ((off // BLOCK) % blocks) * BLOCK
            rows.append((t_ns, is_wr, aligned))
            if len(rows) >= max_rows:
                break
    with Path(out_path).open("w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["start_ns", "is_write", "offset_bytes"])
        w.writerows(rows)


def calibration(args):
    args.output.mkdir(parents=True, exist_ok=False)
    prefix = args.output / "calibration"
    finished(run(args.binary, args.a, args.b, prefix, "less-busy",
                 args.count, args.depth, 0, 0, 0, args.seed))
    require(summarize(prefix)["invalid_replicas"] == 0, "calibration read failed")
    rows = read_rows(Path(f"{prefix}-logical.csv"))
    times = [(row["end_ns"] - row["start_ns"]) / 1000 for row in rows]
    for p in (.75, .90, .95):
        print(f"p{int(p * 100)} candidate hedge delay: {max(1, math.ceil(percentile(times, p)))} us")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="command", required=True)
    prep = command.add_parser("prepare")
    prep.add_argument("paths", type=Path, nargs="+")
    prep.add_argument("--mib", type=int, default=16)

    test = command.add_parser("smoke")
    test.add_argument("--binary", type=Path, default=Path("./mirror"))

    stats = command.add_parser("summarize")
    stats.add_argument("prefix", type=Path)

    gtrace = command.add_parser("gen-trace")
    gtrace.add_argument("output", type=Path)
    gtrace.add_argument("--count", type=int, default=10000)
    gtrace.add_argument("--mib", type=int, default=16384)
    gtrace.add_argument("--rate", type=int, default=300)
    gtrace.add_argument("--write-pct", type=int, default=20)
    gtrace.add_argument("--seed", type=int, default=720)

    cmsr = command.add_parser("convert-msr")
    cmsr.add_argument("msr_csv", type=Path)
    cmsr.add_argument("output", type=Path)
    cmsr.add_argument("--mib", type=int, default=16384)
    cmsr.add_argument("--max-rows", type=int, default=50000)
    cmsr.add_argument("--rate-scale", type=float, default=1.0)

    for name in ("calibrate", "experiment"):
        sub = command.add_parser(name)
        sub.add_argument("a", type=Path)
        sub.add_argument("b", type=Path)
        sub.add_argument("output", type=Path)
        sub.add_argument("--binary", type=Path, default=Path("./mirror"))
        sub.add_argument("--count", type=int, default=10000)
        sub.add_argument("--seed", type=int, default=720)
        if name == "calibrate":
            sub.add_argument("--depth", type=int, default=8)
        else:
            sub.add_argument("--depths", type=int, nargs="+", default=[4, 16])
            sub.add_argument("--delays", type=int, nargs="+", default=[2000])
            sub.add_argument("--permits", type=int, nargs="+", default=[1, 2, 4])
            sub.add_argument("--threshold", type=int, default=8)
            sub.add_argument("--repeats", type=int, default=3)
            sub.add_argument("--interference", choices=INTERFERENCE_ORDER, nargs="+",
                             default=list(INTERFERENCE_ORDER))
            sub.add_argument("--noise-a", type=Path)
            sub.add_argument("--noise-b", type=Path)
            sub.add_argument("--noise-depth", type=int, default=4)
            sub.add_argument("--smoke-only", action="store_true")

    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.paths, args.mib)
        elif args.command == "smoke":
            smoke(args.binary)
        elif args.command == "summarize":
            for key, value in summarize(args.prefix).items():
                print(f"{key}: {value}")
        elif args.command == "gen-trace":
            generate_locality_trace(args.output, args.count, args.mib, args.rate, args.write_pct, args.seed)
        elif args.command == "convert-msr":
            convert_msr_trace(args.msr_csv, args.output, args.mib, args.max_rows, args.rate_scale)
        elif args.command == "calibrate":
            calibration(args)
        else:
            experiment(args)
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
