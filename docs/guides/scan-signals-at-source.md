# Activating scan signals at the source

This guide is for the operator of a deployment. It covers turning on
`PIPELINE_SCAN_SIGNALS_AT_SOURCE`, measuring the scheduler before and after,
and rolling back. The setting itself is documented in
[REFERENCE.md](../../REFERENCE.md) and the design is in
[ADR 0011](../adr/0011-scheduler-scale-out-leased-plan-advancement.md), stage S1.5.

Run the commands in a shell on the host, and the container-environment checks
inside the pipeline container (for example `docker exec -it <pipeline-container> sh`).
Replace `<pipeline-container>` and `<scheduler-host>` with your own names.

Do the measurement on the `fagan-fresh` stack with one story running.

## 1. Prerequisites

First, check that the running image contains the feature. Run this on the host:

```sh
docker exec <pipeline-container> ls /app/pipeline/agent_callback_token.py /app/pipeline/scan_cadence.py
```

Both files must be listed. If either is missing, the image predates the
feature. Rebuild the image from current `master` and recreate the container
before you set any variable, because the two variables do nothing on an older
image. (The `fagan-fresh` image built on 2026-12-21, before the feature merged,
had neither file.)

Then check each value inside the pipeline container. The expected value is what
the activation needs; "unset" means the variable must not appear in the
output at all.

| Variable | Command | Expected |
|---|---|---|
| `PIPELINE_EVENT_BUS` | `printenv PIPELINE_EVENT_BUS` | `nats` |
| `PIPELINE_ADVANCE_MODE` | `printenv PIPELINE_ADVANCE_MODE` | `queue` |
| `PIPELINE_NATS_DURABLE_TYPES` | `printenv PIPELINE_NATS_DURABLE_TYPES` | unset, or a list containing `agent_done` |
| `PIPELINE_SANDBOX` | `printenv PIPELINE_SANDBOX` | not `docker` |
| `PIPELINE_EXEC_DISPATCH` | `printenv PIPELINE_EXEC_DISPATCH` | unset, or `local` |

If `PIPELINE_SANDBOX` is `docker` or `PIPELINE_EXEC_DISPATCH` is anything other
than `local`, the agents do not run under the completion-callback wrapper.
Their completions are then detected by the 60-second backstop scan. The
activation still works, but the agent-exit latency you measure in section 4
will reflect the backstop, and you must say so in the results.

Agents started through `PIPELINE_COMMAND_WRAP_PLUGIN` are wrapped like any
other local agent. The wrapper runs on the pipeline host, outside the
operator's sandbox, and the token never enters the sandbox. When such an agent
is stopped, the operator's runner receives one SIGTERM and is not killed while
the wrapper is alive, so it has the time it needs to stop its own sandbox. The
scheduler, the dashboard and the MCP server must all run with the same
`PIPELINE_COMMAND_WRAP_PLUGIN` value: a process without it stops such an agent
as an ordinary one and kills the runner after five seconds.

Check that the dashboard is reachable from inside the container at the callback
URL:

```sh
docker exec <pipeline-container> curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8000/agent-callback/v1/done
```

While the setting is off this prints `404`. After activation it prints `400`,
because the route is then served and refuses a request that is not
`application/json`. A `404` after activation means the setting is not in effect
in the container.

## 2. Baseline measurement before activation

Start with one story running and the setting still off.

The pipeline image contains `pgrep`, `awk` and `curl`. It does not contain
`py-spy` or `bc`, so the commands below use only `awk` for the arithmetic.
`py-spy` runs from the host on Linux, and from a temporary install inside the
container on Docker Desktop for macOS or Windows.

Find the scheduler process and read its CPU ticks. Fields 14 and 15 of
`/proc/<pid>/stat` are `utime` and `stime`:

```sh
PID=$(pgrep -f '^python -m pipeline.scheduler_daemon' | head -n 1)
CLK=$(getconf CLK_TCK)
T0=$(awk '{print $14 + $15}' /proc/$PID/stat)
sleep 180
T1=$(awk '{print $14 + $15}' /proc/$PID/stat)
awk -v a="$T0" -v b="$T1" -v c="$CLK" 'BEGIN { printf "%.4f\n", (b - a) / c / 180 }'
```

Check that `echo $PID` does not print `1`. Process 1 is the supervisor, and its
command line also contains `scheduler_daemon`, so a looser pattern measures the
supervisor and reports a CPU share near zero.

The `awk` line prints `(T1 - T0) / CLK_TCK / 180`, the fraction of one core the
scheduler used over the window. Record it as a decimal, for example `0.1300`.

Then sample the stacks for 60 seconds. On a Linux host, run `py-spy` from the host
against the scheduler's pid as the host sees it. `docker top <pipeline-container>`
lists that pid on the line whose command is `python -m pipeline.scheduler_daemon`:

```sh
py-spy record --pid <scheduler-host-pid> --duration 60 --format speedscope -o before.json
```

On Docker Desktop for macOS or Windows the process runs inside a Linux virtual
machine and a host `py-spy` cannot attach to it. Install `py-spy` into a
temporary directory in the container, record, copy the file out and delete the
directory. `$PID` is the value from the step above:

```sh
docker exec <pipeline-container> /opt/venv/bin/python -m pip install -q --target /tmp/pyspy py-spy
docker exec <pipeline-container> /tmp/pyspy/bin/py-spy record --pid <PID> --nonblocking --rate 100 --duration 60 --format speedscope -o /tmp/pyspy/before.json
docker cp <pipeline-container>:/tmp/pyspy/before.json before.json
docker exec <pipeline-container> rm -rf /tmp/pyspy
```

`--nonblocking` samples without pausing the scheduler. Some samples then fail to
read and `py-spy` reports them as errors; that is expected.

The share of samples in `scan_all_plans` is the fraction of samples whose stack
contains that frame. Compute it from the file:

```sh
python3 -I -c '
import json, sys
d = json.load(open(sys.argv[1]))
frames = [f["name"] for f in d["shared"]["frames"]]
total = hit = 0
for p in d["profiles"]:
    for stack in p["samples"]:
        total += 1
        if any(frames[i] == "scan_all_plans" for i in stack):
            hit += 1
print(f"{hit}/{total} = {hit / total:.1%}")
' before.json
```

Record the plan count by calling the `list_plans` pipeline tool and counting its
entries. Write the count next to the CPU and sample shares in the results table
at the end of this guide.

## 3. Activation

Set these two variables in the pipeline container environment, then restart the
container:

```sh
PIPELINE_SCAN_SIGNALS_AT_SOURCE=1
PIPELINE_AGENT_CALLBACK_URL=http://127.0.0.1:8000/agent-callback/v1/done
```

Use the dashboard port of this stack in the callback URL if it is not `8000`.

After the restart, check the scheduler log:

- There is no `PIPELINE_SCAN_SIGNALS_AT_SOURCE` prerequisite WARNING. A
  WARNING naming a missing prerequisite means the scan still runs every tick.
  Fix that prerequisite from section 1 and restart again.
- There is an INFO full-scan line about once a minute. That is the backstop pass.

## What the callback accepts

The callback is served on the dashboard port inside the pipeline container. The
standalone proxy answers `404` for `/agent-callback/*`, so the callback is not
reachable through the public port. The exit wrapper posts only to a loopback
host, and it does not follow redirects.

The dashboard accepts a request only when it is `application/json` and carries
no `Origin`, `X-Forwarded-For` or `Forwarded` header. Any other request is
answered `400` before its body is read.

A refused token for a real story is audited at most ten times a minute per
story. After that, further refused tokens for the same story are not audited
until the minute passes; they are still answered `404`, the same as any refused
token, so the answer never shows whether the story exists. A correct token is
never blocked by earlier failures. One client address is limited to 300 requests
a minute, and a client over that limit is answered `429`.

Two limits are known. Agents launched under the same operating-system user can
read each other's token file in the moment before the wrapper deletes it. The
effect is one early wake-up and a spent token, after which that story's real
completion is found by the 60-second scan. All local agents also share one
client address, so one agent that sends 300 requests a minute can delay the
other agents' callbacks to the 60-second scan.

## 4. Measurement after activation

Repeat section 2 exactly: the same 180-second CPU window, the same 60-second
`py-spy` window, and the output as `after.json`. Use the same plan count, or
record the new count and note that it differs.

Measure the wake latency for the four signals from the story journal and the
scheduler log. Each is a difference between two timestamps:

1. **Agent exit to `in_progress` left:** the time from the agent process exiting
   to the story leaving `in_progress`.
2. **Review result to next advance:** the time from a review job's result file
   being written to the next advance of its plan.
3. **Story `done` to dependents advancing:** the time from a story becoming
   `done` to the advance of each plan whose `blocked_by` names it.
4. **`approve_merge` to next advance:** the time from the `approve_merge` call to
   the next advance of its plan.

Take each latency from several events, not one, and note the count. Measure the
same four intervals before activation too, from the same kind of events, so the
before and after columns are comparable.

Activation succeeded when all of these hold:

- The scheduler's CPU share is near idle with one story running.
- `scan_all_plans` is a much smaller share of samples than before.
- The four wake latencies are no worse than before.

## 5. Rollback

To return to the every-tick scan, unset the variable and restart the container:

```sh
unset PIPELINE_SCAN_SIGNALS_AT_SOURCE
```

Remove it from the container environment definition as well, so the restart does
not set it again. Behaviour then returns to the every-tick scan. The callback URL
can stay set; it has no effect while the setting is off.

## 6. Results

Fill in this table after the measurements. Leave a cell empty only if the
measurement was not taken, and say why in the notes.

| Measure | Before | After |
|---|---|---|
| Plans (`list_plans` count) | | |
| Scheduler CPU share (180 s window) | | |
| `scan_all_plans` share of samples (60 s `py-spy`) | | |
| Agent exit to `in_progress` left | | |
| Review result to next advance | | |
| Story `done` to dependents advancing | | |
| `approve_merge` to next advance | | |

Notes (completion path, any prerequisite that was not met, sample counts):

### Reference run: 2026-12-22

Measured on a standalone enterprise stack on Docker Desktop for macOS, core
`e582a45d`, with over 400 plans. The local completion-callback path was in use.

| Measure | Before | After |
|---|---|---|
| Scheduler CPU share (180 s window) | 0.2188 | 0.0234 |
| On-CPU samples in 60 s at 100 Hz | 1348 | 161 |
| `scan_all_plans` share of samples | 831 of 1348 (61.6%) | 23 of 161 (14.3%) |
| Agent exit to advance request queued | not measured | 7 ms (one event) |

One agent was running during the "before" window and two during the "after"
window. The review-result, story-`done` and `approve_merge` latencies were not
measured.

After the run, add one line with the measured before and after CPU share to the
S1.5 paragraph of
[docs/adr/0011-scheduler-scale-out-leased-plan-advancement.md](../adr/0011-scheduler-scale-out-leased-plan-advancement.md),
in the same form as the existing 13% and 97% figures there.
