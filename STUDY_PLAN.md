# Research Roadmap: Hedging on Mirrored Disks

**Working Title:** *Hedging on Mirrored Disks: Delay Tuning, Budgets, and Residual Losers*

## Phase 0: Locked Thesis & Falsifiable Hypotheses

**Thesis:** On mirrored HDDs, tuning the hedge delay $\Delta$ does most of the latency-versus-I/O work; a bounded-loser concurrency guard and queue check keep hedging safe under overload, bursts, and bimodal stalls—while kernel-level in-flight cancellation fails to reclaim already-dispatched SATA I/Os.

### Hypotheses & Kill Conditions
- **H1 (Delay Tuning vs. Static Budgets at Equal Cost):** Across steady load levels, tuning fixed-delay $\Delta$ (or SingleR optimal $(d^*, q^*)$) matches or outperforms static $(P, T)$ concurrency/queue budgeting at matched replica amplification.
  - *Kill criterion:* Static $(P, T)$ budgeting achieves strictly lower $p_{99}$/$p_{99.9}$ outside 95% bootstrap confidence intervals than matched-replica fixed/SingleR $\Delta$ tuning.
- **H2 (Overload & Burst Safety via Bounded Losers):** Unbounded fixed-delay and early-release hedging degrade or suffer metastable queue collapse (higher $p_{99.9}$, lower goodput, residual-loser accumulation) under near-saturation offered load ($\ge 75\text{--}105\%$), bursty arrivals, or correlated stalls, whereas permit-until-drain ($L \le P$) bounds residual losers and preserves recovery.
  - *Kill criterion (Gate A):* Across load sweeps to saturation, bursty arrivals, and injected stall bursts, unbounded/early-release hedging shows no tail collapse or goodput drop relative to drain-accounted budgeting ($L \le P$), or a stateless `rate-cap` matches drain safety everywhere.
- **H3 (Transferable Delay Selection):** A normalized delay rule (e.g., $\Delta = k \cdot p_{90}$ or online percentile tracking in `adaptive`) transfers near-optimal Pareto efficiency across interference patterns, full-disk spans, `ext4`/raw block devices, and distinct storage hardware (second HDD model / NVMe contrast).
  - *Kill criterion:* No calibration multiplier or online $\Delta$ estimator stays within ~10% of the empirical Pareto frontier across drives/spans without exhaustive per-drive sweeps.

### Target Comparisons (Phases 1–3)
1. **Stall & Hygiene Investigation (Phase 1):** Diagnose bimodal ~49 ms and repeat-0 363 ms stalls (`smartctl`, `hdparm`, `mq-deadline`, `ntfs3` vs `ext4`/raw partition, full-disk vs 512 MiB span, 10 repetitions, $10^4\text{--}10^5$ reads/condition, bootstrap CIs + per-repeat scatter).
2. **Closed Baseline Gaps (Phase 2):**
   - `rate-cap`: Finagle `maxExtraLoad` / gRPC token-bucket fractional budget (`--extra-load`).
   - `single-r`: Kaler et al. (SPAA '17) delayed probabilistic reissue $(d^*, q^*)$ solved offline from empirical latency distributions (`solve_singler.py`).
   - `adaptive` / `adaptive-budget`: online primary-latency percentile estimator ($\Delta(t) = k \cdot p_q$ over sliding window).
   - `--cancel` + `cancel_probe`: `io_uring_prep_cancel` ablation + hardware cancel microbenchmark contrasting `IORING_OP_ASYNC_CANCEL` efficacy on SATA HDDs vs. SSD/NVMe.
   - Linux `md` RAID-1 reference benchmark on identical block trace / partition setup.
3. **Carry Experiments (Phase 3):** Overload sweep (30%–105% capacity), Poisson & ON/OFF bursts, correlated stall-burst recovery (metastability test), mixed 70/30 R/W (`io_uring_prep_write` to both mirrors), hardware generalization (second HDD model + NVMe contrast), and scaled block-trace replay (`--trace`).
