# Budgeted Mirror Reads

A C++20 read engine that compares four policies using identical files on two separate physical drives and asynchronous 4 KiB direct reads.

## Policies

| Policy | Initial drive | Backup read |
| --- | --- | --- |
| Round-robin | Alternates A and B | None |
| Less-busy-first | Fewer outstanding reads, alternating ties | None |
| Fixed-delay | Less-busy-first | One backup after the delay if the original is pending |
| Budget-limited | Less-busy-first | Same delay, plus a free pair permit and alternate-drive threshold check |
| Budget-early | Less-busy-first | Same admission as `budget`, but frees permits on logical completion (ablation) |

The first verified result supplies the answer. Every issued read completes and is counted. In `budget`, a pair keeps its permit until both reads finish (`permit-until-drain`); `budget-early` releases it when the winning read arrives.

## Run the experiment on Linux

Install dependencies and build from the repository root.

```sh
sudo apt update
sudo apt install build-essential liburing-dev python3 python3-matplotlib
make && make test
```

Replace the paths below with existing writable directories on two separate physical drives. Use fresh filenames and a new results directory.

```sh
python3 tools.py prepare /mnt/hdd-a/mirror.dat /mnt/hdd-b/mirror.dat --mib 512
python3 tools.py prepare /mnt/hdd-a/noise.dat /mnt/hdd-b/noise.dat --mib 512

# Standard Milestone-3 run (3s x 3):
python3 linux_experiment.py /mnt/hdd-a/mirror.dat /mnt/hdd-b/mirror.dat \
    /mnt/hdd-a/noise.dat /mnt/hdd-b/noise.dat results/new-linux-run

# Unified Track-A run (locked single calibration, 10s x 5 across Delta, P x T, and budget-early):
python3 linux_experiment.py /mnt/hdd-a/mirror.dat /mnt/hdd-b/mirror.dat \
    /mnt/hdd-a/noise.dat /mnt/hdd-b/noise.dat results/m4-unified-10s-r5 --unified --calibrate-only
python3 linux_experiment.py /mnt/hdd-a/mirror.dat /mnt/hdd-b/mirror.dat \
    /mnt/hdd-a/noise.dat /mnt/hdd-b/noise.dat results/m4-unified-10s-r5 --unified --resume

python3 analyze.py results/m4-unified-10s-r5/summary.csv
python3 tools.py plot results/m4-unified-10s-r5/summary.csv results/m4-unified-10s-r5/plots
```

The runner calibrates the read rates and hedge delay once, compares all policies and sweeps under background interference with fixed-order rotation, and supports safe `--resume` checkpoints. Results include request logs, CSV summaries, and plots.
