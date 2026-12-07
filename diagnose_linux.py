#!/usr/bin/env python3
"""Phase 1 hardware & stall forensic script for the Linux benchmark host.
Safely inspects block devices, filesystems, schedulers, power/APM settings,
available tools (mdadm/smartctl/fio), runs a short O_DIRECT stall-spike trace,
and runs cancel_probe across queue depths without modifying existing data."""
import argparse
import json
import mmap
import os
from pathlib import Path
import random
import subprocess
import time

BLOCK = 4096


def run_cmd(cmd):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return {"rc": res.returncode, "stdout": res.stdout.strip(), "stderr": res.stderr.strip()}
    except Exception as exc:
        return {"rc": -1, "stdout": "", "stderr": str(exc)}


def read_sysfs(path):
    p = Path(path)
    try:
        return p.read_text().strip()
    except OSError as exc:
        return f"<err: {exc}>"


def probe_jitter(target_path, reads=2000, seed=720, spike_ms=25.0, warmup_reads=0):
    fd = os.open(target_path, os.O_RDONLY | os.O_DIRECT)
    lat_ms = []
    spikes = []
    try:
        size = os.fstat(fd).st_size
        blocks = size // BLOCK
        rng = random.Random(seed)
        with mmap.mmap(-1, BLOCK) as buf:
            for _ in range(warmup_reads):
                off = rng.randrange(blocks) * BLOCK
                if os.preadv(fd, [buf], off) != BLOCK:
                    raise RuntimeError("short warmup read")
            t0 = time.monotonic_ns()
            for i in range(reads):
                off = rng.randrange(blocks) * BLOCK
                s = time.monotonic_ns()
                n = os.preadv(fd, [buf], off)
                e = time.monotonic_ns()
                if n != BLOCK:
                    raise RuntimeError(f"short read {n}")
                ms = (e - s) / 1e6
                lat_ms.append(ms)
                if ms >= spike_ms:
                    spikes.append({"idx": i, "t_s": round((s - t0) / 1e9, 4),
                                   "off_mib": round(off / (1024 * 1024), 2), "ms": round(ms, 3)})
    finally:
        os.close(fd)
    s_lat = sorted(lat_ms)
    return {
        "reads": reads,
        "warmup_reads": warmup_reads,
        "p50_ms": round(s_lat[int(0.50 * reads)], 3),
        "p90_ms": round(s_lat[int(0.90 * reads)], 3),
        "p99_ms": round(s_lat[int(0.99 * reads)], 3),
        "p999_ms": round(s_lat[min(reads - 1, int(0.999 * reads))], 3),
        "max_ms": round(s_lat[-1], 3),
        "spike_count_ge_threshold": len(spikes),
        "first_20_spikes": spikes[:20],
        "all_spikes": spikes[:200],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("a", type=Path, help="Replica file A (e.g. .../mirror.dat)")
    p.add_argument("b", type=Path, help="Replica file B (e.g. .../mirror.dat)")
    p.add_argument("--cancel-probe", type=Path, default=Path("./cancel_probe"))
    p.add_argument("--reads", type=int, default=2000)
    p.add_argument("--warm-reads", type=int, default=6000)
    p.add_argument("--extra-probe", type=Path, nargs="*", default=[], help="Extra files/raw block devs for cancel_probe")
    p.add_argument("--out", type=Path, default=Path("results/phase1-diagnostics.json"))
    args = p.parse_args()

    report = {
        "uname": run_cmd(["uname", "-a"]),
        "lsblk": run_cmd(["lsblk", "-o", "NAME,KNAME,PKNAME,TYPE,SIZE,ROTA,TRAN,MODEL,FSTYPE,MOUNTPOINT,SCHED,RQ-SIZE"]),
        "df": run_cmd(["df", "-hT"]),
        "tools": {t: run_cmd(["which", t]) for t in ("fio", "mdadm", "smartctl", "hdparm", "nvme", "blktrace")},
        "targets": {},
        "sysfs": {},
        "jitter": {},
        "warm_jitter": {},
        "cancel_probe": [],
    }

    parents = set()
    for label, path in (("a", args.a), ("b", args.b)):
        src = run_cmd(["findmnt", "-n", "-o", "SOURCE,FSTYPE,OPTIONS", "--target", str(path)])
        dev = src["stdout"].split()[0] if src["stdout"] else ""
        pk = run_cmd(["lsblk", "-n", "-d", "-o", "PKNAME", dev])["stdout"] if dev else ""
        report["targets"][label] = {"path": str(path), "findmnt": src, "parent": pk}
        if pk:
            parents.add(pk)

    for dev in sorted(parents):
        base = Path(f"/sys/block/{dev}")
        report["sysfs"][dev] = {
            "scheduler": read_sysfs(base / "queue/scheduler"),
            "nr_requests": read_sysfs(base / "queue/nr_requests"),
            "read_ahead_kb": read_sysfs(base / "queue/read_ahead_kb"),
            "nomerges": read_sysfs(base / "queue/nomerges"),
            "rotational": read_sysfs(base / "queue/rotational"),
            "device_queue_depth": read_sysfs(base / "device/queue_depth"),
            "power_control": read_sysfs(base / "device/power/control"),
            "smartctl_n": run_cmd(["sudo", "-n", "smartctl", "-a", f"/dev/{dev}"]),
            "hdparm_I_n": run_cmd(["sudo", "-n", "hdparm", "-I", f"/dev/{dev}"]),
        }

    for label, path in (("a", args.a), ("b", args.b)):
        print(f"Probing single-disk O_DIRECT jitter on {label} ({path})...", flush=True)
        report["jitter"][label] = probe_jitter(path, reads=args.reads)
    if args.warm_reads > 0:
        print(f"Probing post-warmup {args.warm_reads}-read jitter on Drive A...", flush=True)
        report["warm_jitter"]["a"] = probe_jitter(
            args.a, reads=args.warm_reads, seed=721, warmup_reads=128
        )

    if args.cancel_probe.exists():
        cp_bin = str(args.cancel_probe.resolve())
        probe_targets = [("hdd_primary", args.a)] + [(f"extra_{i}", ep) for i, ep in enumerate(args.extra_probe)]
        for tname, tpath in probe_targets:
            for extra in ([], ["--force-async"]):
                for depth in (1, 8, 16):
                    for delay_us in (0, 200, 1000):
                        print(f"Running cancel_probe target={tname} depth={depth} delay_us={delay_us} extra={extra}...", flush=True)
                        res = run_cmd([cp_bin, str(tpath), "30", str(depth), str(delay_us), "720", *extra])
                        report["cancel_probe"].append({
                            "target": tname, "path": str(tpath),
                            "depth": depth, "delay_us": delay_us, "extra": extra, **res,
                        })

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"Saved diagnostics to {args.out}")
    print("Jitter A:", json.dumps({k: v for k, v in report["jitter"]["a"].items() if k not in ("first_20_spikes", "all_spikes")}))
    print("Jitter B:", json.dumps({k: v for k, v in report["jitter"]["b"].items() if k not in ("first_20_spikes", "all_spikes")}))
    if "a" in report["warm_jitter"]:
        print("Warm A:", json.dumps({k: v for k, v in report["warm_jitter"]["a"].items() if k != "first_20_spikes"}))
    for cp in report["cancel_probe"]:
        print("CancelProbe:", cp["stdout"] or cp["stderr"])


if __name__ == "__main__":
    main()
