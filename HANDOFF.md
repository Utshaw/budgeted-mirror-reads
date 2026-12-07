# Antigravity Migration & Execution Handoff (`hedging-study`)

> **Use this file when starting Antigravity natively on the Ubuntu testbed.**
> Read this file alongside [CLAIMS_LEDGER.md](CLAIMS_LEDGER.md) and [STUDY_PLAN.md](STUDY_PLAN.md) before making edits or running experiments.

## 1. Repository State & Branch Rules

- **Active branch:** `hedging-study` (never modify `m4-unified-harness`, `linux`, `milestone-4-report`, or `m4-new-runs`).
- **Frozen pre-audit tag:** `v1-pre-audit` (`b421dd7`). Do **not** move or delete this tag; all original draft claims trace to it via `audit_claims.py`.
- **Completed commits since `v1-pre-audit`:**
  - `1c6f666`: **Phase 0** — added `audit_claims.py` and `CLAIMS_LEDGER.md` (`21` claims audited: `7 MATCH`, `7 DISCREPANCY`, `5 CONFOUND`, `1 ARTIFACT`, `1 RAW_MISSING`).
  - `fa980a5`: **Step 2 harness** — added `hedges_issued`/`hedges_won` telemetry (`tools.py`), `--warm-reads 6000` + `--extra-probe` (`diagnose_linux.py`), `--suite nvme-audit` (shuffled `5s x 10`, `2048`-read warmup), and `--suite ablation` (unconfounded `2x2 + T`-only).
  - `d9d45c7`: **Step 2 raw digests** — saved `results/conf-digest/phase1-diagnostics-v2.json`, `results/conf-digest/conf-nvme-audit-summary.csv`, `results/conf-digest/conf-16g-ablation-summary.csv`.
  - `6a4c9ef`: **Step 3 harness/analyzer** — added `load_primary_samples_us()` (`solve_singler.py`), `--suite singler-audit` iterative calibration (`study_suite.py`), and `±0.02` matched-cost / frontier interpolation (`analyze_conference.py` -> updated `results/conf-digest/analysis_report.json`).
- **Build & verify first on Ubuntu:**
  ```bash
  make && python3 -m unittest tests_local.py -v
  ```
  (All 10 tests should pass on native Linux, including `test_timed_noise_on_linux`.)

## 2. Hard Constraints & User Preferences

- **Do NOT touch `slides/slides.pptx`** (`"don't touch the pptx"`).
- **Testbed scope (locked):** The user physically has **one testbed of two identical 1 TB SATA HDDs (`WDC WD10EZEX-75WN4A0`) + one Samsung 970 EVO 500 GB NVMe SSD**.
  - Do **not** present two files on the single NVMe SSD as a "mirror"; frame NVMe strictly as **"replicas sharing one device"** (shared controller contention) plus the **cancellation microbenchmark**.
  - Do **not** claim generalization to untested drive models; list single HDD model under threats to validity.
- **Data / partition safety:**
  - The user confirmed `sda2` and `sdb2` contain **zero personal data** (`BudgetLimitedReads`, `csc720-milestone3-linux`, `mirror-reads-wsl2-v2` only).
  - **NEVER modify `/dev/nvme0n1p1..p4`** (EFI/Windows partitions). Use `/dev/nvme0n1p5` (`/` `ext4`, `~64 GiB` free -> `~/nvme-conf/`) only for NVMe scratch.
- **Interaction style:** Run checks directly or give exact actionable steps; only stop to ask the user when a genuine scope/design decision is needed.

## 3. Verified Hardware & Paths on Ubuntu

From `results/conf-digest/phase1-diagnostics-v2.json` and `lsblk`:
- **Host:** Ubuntu 24.04.5 LTS, kernel `7.0.0-44-generic`, Core i7-9700, GCC 13.3, `liburing 2.5`.
- **HDD A (`/dev/sda`):** `WDC WD10EZEX-75WN4A0` (`mq-deadline`, `queue_depth=32`), `/dev/sda2` (`931.5G`, `ntfs3`) mounted at `/media/storagesystems/D6CAB02ECAB00CAD`.
  - Existing 16G/8G NTFS files: `/media/storagesystems/D6CAB02ECAB00CAD/csc720-milestone3-linux/{mirror-16g.dat,noise-8g.dat}`.
- **HDD B (`/dev/sdb`):** `WDC WD10EZEX-75WN4A0` (`mq-deadline`, `queue_depth=32`), `/dev/sdb2` (`931.5G`, `ntfs3`) mounted at `/media/storagesystems/20AEB668AEB6365E`.
  - Existing 16G/8G NTFS files: `/media/storagesystems/20AEB668AEB6365E/csc720-milestone3-linux/{mirror-16g.dat,noise-8g.dat}`.
- **NVMe (`/dev/nvme0n1`):** Samsung 970 EVO 500GB; `nvme0n1p5` (`ext4` `/`) holds `~/nvme-conf/{mirror-a.dat,mirror-b.dat,noise-a.dat,noise-b.dat}` (1 GiB each; recreate with `./prep_fast 1024 ...` if missing).
- **Important note on local run directories:** Full per-request logs under `results/conf-step2/*/runs/` are gitignored and live only on Ubuntu if already executed there; compact digest CSV/JSONs live in git under `results/conf-digest/`.

## 4. Major Findings Already Verified (Steps 1–2)

1. **Gate 1 (`conf-16g-ablation-summary.csv` — `260` overload runs at `456/s` & `526/s` `none`):**
   - At `456/s` (`92%` cap.), **`T = 4` suppresses overload hedging almost identically with or without drain permits:**
     `bud-4-4` (`130.3–131.2 ms`), `early-4-4` (`128.8–130.4 ms`), and `t-only-4` (`129.7–133.2 ms`) all hold `1.001x` replicas and `454.4–454.6/s` goodput (even at `526/s`: `903–1,017 ms` vs `lb` `1,023 ms`). Prior draft comparisons (`bud-4-4` vs `early-4-0`) confounded `T=4` vs `T=0 (disabled)` and `1.3p90` vs `1.0p90`.
   - At `T = 0` (`456/s`), permit-until-drain (`bud-4-0`: `176.5–180.3 ms`, `PeakL=4`, `452.7/s`) still cuts `p99` **8.3x** over `early-4-0` (`1,440.7–1,461.1 ms`, `PeakL=24`, `414.1–414.6/s`), but at `526/s` (`> C_single`), `bud-4-0` still burns `1.15x` replicas (`2,207–2,234 ms`, `L_p99=4.0`).
   - **Honest reframing:** Queue threshold `T` performs overload suppression (`A -> 1`), while permit-until-drain (`P`) strictly caps concurrent residual losers (`L <= P`) whenever alternate foreground queue `outstanding < T` (e.g., `T=0` or uncounted external background interference).
2. **NVMe Shuffled 5s Audit (`conf-nvme-audit-summary.csv` — `280` runs):**
   - Retract old `"-57% clean NVMe p99 (0.58 -> 0.25 ms)"` claim (`C18` ARTIFACT): at `131,483/s` clean (`657,415` ops/run), `bud-4-4-nvme` won **`9` hedges out of `6,574,150` reads** and had median `p99 = 17.38 ms` (vs `lb 11.09 ms`, `early-4-4 0.28 ms`) due to sporadic `17–46 ms` OS/flush jitter.
   - Valid shared-device finding: `fix-p90-nvme` (`1,302–1,548 ms`, `-21%` to `-24%` goodput), `fix-d13-nvme` (`776–1,051 ms`), and `ratecap-20-nvme` (`65.5–261.5 ms`) collapse while guarded policies throttle to `1.0004x`.
3. **Warm 6,000-read Spike Forensics (`phase1-diagnostics-v2.json`):**
   - Raw JSON now logs 4 consecutive `~10.04 s` spikes (`t = 9.0078, 19.0497, 29.0905, 39.1293 s` -> `47.17, 43.69, 37.22, 41.28 ms` atop `12.18 ms` warm `p99`). Resolves `C06`.
4. **Matched-Cost `±0.02` H1 Audit (`analysis_report.json`):**
   - Confirms H1 must be reported per condition: at `198-A` interpolated `1.20x`, `RateCap` (`49.47 ms`) slightly edges out `Fixed` (`50.33 ms`), whereas `Fixed` beats `RateCap` at `1.10x` (`53.71 vs 63.22 ms`) and strongly across `198-Both`, `357-None`, `357-A`.
5. **Known Discrepancies Still to Fix in Paper Rewrite (from `CLAIMS_LEDGER.md`):**
   - `C02`: `276.4 GB` is physical replica bytes (`67.6M x 4 KiB`), while logical bytes are `203.2 GB`.
   - `C07`: Separate paired per-seed percentage medians (`-24.35%`) from ratios of table column medians (`-22.79%`).
   - `C11`: `12 s` steady runs have `~2.4` samples at `p99.9` without CIs (need 60–120 s pooled runs + CIs, or drop `p99.9`).
   - `C12` / `C15`: Call `456/s` `"overload collapse"`, reserve `"metastable"` strictly for post-trigger non-recovery over `60–120 s`, and regenerate any `stall-timeseries.csv` metrics (`L_mean` at final bin was `3.60/3.43/18.73`, not `3.76/3.45/17.7`).
   - `C20`: Give ZFS, Btrfs, and Ceph individual references instead of sharing Linux `md` ref `[5]`.

## 5. Remaining Work Plan (Resume at Step 3)

- **Step 3 (Immediate Next on Ubuntu — Make Baselines Fair + Carve `ext4`/`raw` + Cancel Scope):**
  1. Run `singler-audit` (`--suite singler-audit --seconds 12 --cal-json results/conf-digest/cal-16g-summary.json --resume`, `~37 min`) and verify realized extra load matches `beta in {0.10, 0.20, 0.35}` within `+-0.015`.
  2. Partition `sda`/`sdb` safely (keep `sda2/sdb2` NTFS shrunken cleanly with `ntfsresize -f -s 550G` + `parted resizepart 2 600GiB`), carving:
     - `sda3/sdb3`: `100 GiB` `ext4` (`/mnt/hdd-a-ext4`, `/mnt/hdd-b-ext4`, prepare `16 GiB mirror` + `8 GiB noise`),
     - `sda4/sdb4`: `50 GiB` unformatted raw block devices,
     - `sda5/sdb5`: `100 GiB` reserved for `mdadm --create /dev/md0 --level=1` in Step 5.
  3. Run `cancel_probe` across HDD `ntfs3`, HDD `ext4`, HDD raw `/dev/sda4`, and NVMe `ext4`.
  4. Digest (`conf-16g-singler-summary.csv`, `singler-iter-calibration.json`, `cancel-fs-raw-check.txt`) and re-run `analyze_conference.py` to generate the complete `±0.02` matched-cost table.

- **Step 4 (Overload Terminology, `60–120 s` Recovery, and Powered `p99.9`):**
  1. Extend stall-recovery harness/sweep to observe **`60–120 s` after trigger removal** (`t = 6..12 s` burst followed by `60–120 s` quiet recovery — e.g. `80 s` or `120 s` total run!), resolving whether `early-2-0` and `ratecap-20` actually drain or lock into metastability vs `fix-p90`. Include `T=4` vs `T=0` (`bud-4-4`, `early-4-4`, `t-only-4`, `bud-4-0`, `early-4-0`) in recovery!
  2. Run a dedicated long steady sweep (`60 s`, e.g. `198-Both` & `357-Both` or clean `p99.9`) so `p99.9` has `12k–21k` ops/run + pooled bootstrap CIs (or decide explicitly whether to pool/keep or drop `p99.9`).

- **Step 5 (Single-Testbed 1-Axis Controlled Variation Sweep, Out-of-Sample Model, and Real Block Traces):**
  - Use a reduced policy set (`lb`, `Fix(1.7p90)`, `RateCap(.20)`, `Drain(4,4)`, `Adapt-Budget`; optionally add `Early(4,4)`/`T-only(4)` on key axes) × 10 repeats (`15–20 s` runs to balance runtime and capture the `10.05 s` HDD stall cycle):
    1. **Span & Zoned LBA:** `512 MiB`, `16 GiB`, full-disk, and **outer vs inner cylinder zones** (add `--offset-min-blk` / `--offset-max-blk` to `mirror.cpp` or slice raw partitions).
    2. **I/O Path & Parity:** `ntfs3` file, `ext4` file, raw block `O_DIRECT` (`/dev/sda4`, `/dev/sdb4`), plus **`md` RAID-1** reference (`mdadm` over `sda5/sdb5`, reading `/dev/md0` vs mirrored `less-busy`). Note: test `ext4` parity on both HDDs & NVMe to remove `ntfs3` vs `ext4` confound.
    3. **Linux Scheduler:** `mq-deadline`, `none`, `bfq` (via `/sys/block/sd{a,b}/queue/scheduler`).
    4. **Queue Depth & Write Cache:** `/sys/block/sd{a,b}/device/queue_depth` (`1, 8, 32`) and firmware write cache (`hdparm -W0` vs `-W1`).
    5. **Roles & Interference Types:** Swap Drive A ↔ B and vary interference (random reads vs sequential reads vs writes).
  - **Out-of-sample Analytic Eq. (1) validation (`analyze_conference.py`):**
    - Fit `(C_single, alpha)` ONLY on baseline (`mq-deadline`, `depth=32`, e.g. calibration/overload) and predict goodput on `none`, `bfq`, `depth=8`, `ext4`, raw, and `512 MiB` **without refitting**, predicting $A(\lambda)$ from policy parameters ($\Delta$, $T$, $P$, $\beta$) rather than plugging in observed `Rep./Suc.`. Report errors honestly and relate Eq. (1) cleanly to redundancy load-threshold theory.
  - **Real traces:** Download/stage at least one public block trace (MSR Cambridge or SNIA IOTTA) and convert with `convert_msr_trace()` in `tools.py` for real trace replay.
  - **Δ-Rule invariance test:** Track whether optimal `k` in $\Delta = k \cdot p_{90}$ (and `Adapt-Budget`) remains stable across spans, zones, filesystems, schedulers, and queue depths; report exact drift honestly.

- **Step 6 (Literature & Positioning):**
  - Complete accurate citations for ZFS (`vdev_mirror.c`), Btrfs (`find_live_mirror()`), Ceph (`primary-affinity`/CRUSH), Vulimiri et al., SingleR, Finagle, gRPC, tied requests, redundancy queueing theory, metastability, MittOS/LinnOS/IODA.

- **Step 7 (Final Rewrite, Artifact Freeze, & Submission Check):**
  - Rewrite `paper/` cleanly (`<=250` word abstract with ~6 numbers; 3 short contribution bullets; single canonical policy naming table; 5 clear non-overlapping figures: Pareto, overload, recovery, ablation, generalization; explicit single-testbed scope & threats).
  - Regenerate all figures/tables and Overleaf zip from raw digests via `paper/build_artifacts.py`.
  - Run `python3 audit_claims.py` and confirm `0` discrepancies before submission, check venue CFP/anonymity rules, and run final mock review.
