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

Check each value inside the pipeline container. The expected value is what
the activation needs; "unset" means the variable must not appear in the
output at all.

| Variable | Command | Expected |
|---|---|---|
| `PIPELINE_EVENT_BUS` | `printenv PIPELINE_EVENT_BUS` | `nats` |
| `PIPELINE_ADVANCE_MODE` | `printenv PIPELINE_ADVANCE_MODE` | `queue` |
| `PIPELINE_NATS_DURABLE_TYPES` | `printenv PIPELINE_NATS_DURABLE_TYPES` | unset, or a list containing `agent_done` |
| `PIPELINE_SANDBOX` | `printenv PIPELINE_SANDBOX` | not `docker` |
| `PIPELINE_COMMAND_WRAP_PLUGIN` | `printenv PIPELINE_COMMAND_WRAP_PLUGIN` | unset |
| `PIPELINE_EXEC_DISPATCH` | `printenv PIPELINE_EXEC_DISPATCH` | unset, or `local` |

If `PIPELINE_SANDBOX` is `docker`, `PIPELINE_COMMAND_WRAP_PLUGIN` is set, or
`PIPELINE_EXEC_DISPATCH` is anything other than `local`, the agents do not run
under the completion-callback wrapper. Their completions are then detected by
the 60-second backstop scan. The activation still works, but the agent-exit
latency you measure in section 4 will reflect the backstop, and you must say so
in the results.

Check that the dashboard is reachable from inside the container at the callback
URL:

```sh
docker exec <pipeline-container> curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8000/agent-callback/v1/done
```

While the setting is off this prints `404`. After activation it must not print
`404`, because the route is then served and refuses an unauthenticated request.

## 2. Baseline measurement before activation

Start with one story running and the setting still off.

Find the scheduler process and read its CPU ticks. Fields 14 and 15 of
`/proc/<pid>/stat` are `utime` and `stime`:

```sh
PID=$(pgrep -f scheduler_daemon | head -n 1)
CLK=$(getconf CLK_TCK)
T0=$(awk '{print $14 + $15}' /proc/$PID/stat)
sleep 180
T1=$(awk '{print $14 + $15}' /proc/$PID/stat)
echo "scale=4; ($T1 - $T0) / $CLK / 180" | bc -l
```

The `bc` line prints `(T1 - T0) / CLK_TCK / 180`, the fraction of one core the
scheduler used over the window. Record it as a decimal, for example `0.13`.

Then sample the stacks for 60 seconds:

```sh
py-spy record --pid "$PID" --duration 60 --format speedscope -o before.json
```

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

After the run, add one line with the measured before and after CPU share to the
S1.5 paragraph of
[docs/adr/0011-scheduler-scale-out-leased-plan-advancement.md](../adr/0011-scheduler-scale-out-leased-plan-advancement.md),
in the same form as the existing 13% and 97% figures there.
