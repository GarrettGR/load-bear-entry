# Benchmark scripts

The scoring rules are in the main [README](../README.md#scoring), and how a PR
turns into a benchmark run is in [infra/README.md](../infra/README.md). This
page is about the scripts themselves, for organizers and for anyone who wants
to reproduce a score on their own machines.

If you only want to try the load test against your laptop, you don't need any
of this. Install k6 and run `load.js` as shown in the main README.

| Script | Runs on | Does |
|---|---|---|
| `load.js` | load generator | The k6 test: simulated users browsing, RSVPing and cancelling |
| `find-limit.sh` | load generator | Short probes that go up and then narrow, then a 5-minute confirm. Writes `results/<name>/` |
| `setup-loadgen.sh` | load generator | Installs a pinned k6 (checksum verified), tunes the network stack, writes `seed/tokens.json` |
| `deploy.sh` | benchmark machine | Runs the entry's `install.sh` and `build.sh`, and sets it up as a systemd service (with Nginx if needed) |
| `reset.sh` | benchmark machine | Fresh copy of the database, cold page cache, restart, wait for `/healthz` |
| `nginx.conf` | benchmark machine | The optional reverse proxy |
| `monitor.py` | benchmark machine | Samples the entry's CPU and memory during each run, from outside its CPU budget |
| `cloud-bench.sh` | controller | Does all of the above on DigitalOcean for one entry |
| `do_infra.py` | controller | Creates and deletes load generators, cleans up after crashed runs |
| `terraform/` | controller | The per-run benchmark droplet and its firewall |
| `controller/` | controller | The service that turns `/benchmark` comments into runs |
| `report.py` | controller | Turns a results folder into the PR comment |

How they fit together during one run:

```mermaid
flowchart TD
    CB["cloud-bench.sh (controller)"] --> DI["do_infra.py: load generators exist?"]
    CB --> TF["terraform: new benchmark droplet"]
    CB --> SL["setup-loadgen.sh (each load generator)"]
    CB --> DP["deploy.sh (benchmark droplet):<br/>install.sh, build.sh, systemd unit, Nginx"]
    CB --> FL["find-limit.sh (load generator 0)"]
    FL --> RS["reset.sh over ssh, before every probe"]
    FL --> K6["k6 run load.js, on every load generator"]
    FL --> RES["results/NAME/: summary.txt, k6 logs, score"]
    RES --> RP["report.py: the PR comment"]
```

## Running a benchmark on your own machines

You need two machines on the same network: one for the entry, one (or more)
for k6. The benchmark machine should be a fresh, untuned Ubuntu 24.04. Give the
load generator plenty of headroom.

On the benchmark machine:

```sh
git clone <this repo> /opt/load-bear && cd /opt/load-bear
python3 seed/make_seed.py
sudo bash bench/deploy.sh submissions/<name> nginx    # or direct, see the entry's `serving` file
```

`deploy.sh` gives the entry (and Nginx) one CPU and 2 GB: it takes the
machine's other CPUs offline and puts both services in a memory-limited
systemd slice. Set `BENCH_CPUS` and `BENCH_MEMORY` to change that. The CPUs
come back on reboot, or with `echo 1 > /sys/devices/system/cpu/cpuN/online`.

On each load generator, clone the repo to the same path and run:

```sh
sudo bash bench/setup-loadgen.sh http://<bench-ip>
```

Then, from the first load generator:

```sh
BASE_URL=http://<bench-ip> \
RESET_CMD='ssh root@<bench-ip> bash /opt/load-bear/bench/reset.sh' \
bash bench/find-limit.sh <name>
```

`RESET_CMD` runs before every probe so writes from one run can't affect the
next. With more than one load generator, add
`LOADGEN_HOSTS="<ip2> <ip3>"`. Users are split evenly, each machine uses its
own range of tokens, and a probe only passes if every machine's k6 passes.

Every run is a ramp-up, a hold and a short ramp-down, and only requests sent
during the hold count towards the thresholds. The target is reset and
restarted before each run, which is why there's no warm-up run: nothing would
stay warm. Probes are deliberately short. They only decide where the confirm
run happens, and the confirm run is what the score rests on.

`find-limit.sh` settings (environment variables). On the controller, set any
of them as `BENCH_<name>` in `controller.env`:

| Variable | Default | Meaning |
|---|---|---|
| `START_VUS` | 1000 | First probe. Start near where the example lands on your hardware so you don't waste probes |
| `GROWTH` | 200 | Percent to multiply by after a passing probe (200 doubles) |
| `FIRST_GROWTH` | same as `GROWTH` | The first increase only. The controller sets `START_VUS` to a PR's previous score and this to 125, so a re-run usually brackets the limit in two probes |
| `PROBE`, `PROBE_RAMP_UP` | 60s, 30s | Hold and ramp-up of each probe |
| `PRECISION` | 7 | Stop narrowing when the gap between the last pass and the first fail is this percent of the passing level. Also how far the confirm steps down when it fails |
| `STEP` | 250 | Levels are rounded to this, and the search never narrows further than this |
| `HOLD`, `RAMP_UP` | 5m, 60s | Hold and ramp-up of the confirm run |
| `RAMP_DOWN` | 5s | Ramp-down at the end of every run |
| `COOLDOWN` | 5 | Seconds to wait between runs |
| `MAX_VUS` | 64000 | The search doesn't go past this |
| `CONFIRM_AT` | unset | Skip the search and only confirm at this level (used for the repeat runs in final scoring) |
| `WARMUP_VUS`, `WARMUP` | 0, 2m | An unscored run before the search. Off by default |

Time against precision: each probe costs a little under two minutes, and
halving `PRECISION` adds one probe. For final scoring you may want
`BENCH_PRECISION=3` so close entries separate.

## Before trusting a number

- Load generator CPU and memory stayed well below their limits during the
  confirm run. A starved load generator makes a good entry look bad.
- `results/<name>/confirm-*.log` shows under 1% failed requests and green
  latency thresholds.
- The score isn't sitting at a ceiling: `MAX_VUS`, or 65,535 connections
  (see the Capacity section of [infra/README.md](../infra/README.md#capacity)).
- The entry's README matches what it does (Nginx or direct, `synchronous`
  setting, no caching that could go stale).
