# Observability demo: hybrid VMware / Nutanix / AWS fleet — reboot RCA & SQL cluster failover

Simulated operational data for ~45 hosts (VMware PROD-CL01 + SQL Always On AG, Nutanix NTNX-CL02, AWS EC2 Linux ASGs)
with planned *and* unplanned events, plus Elastic detection and automated RCA.

| Step | Script | What it does |
|---|---|---|
| 0 | `setup_env.py` | prompts for the API key (hidden), verifies it, writes `.env` |
| 1 | `01_setup_streams.py` | index templates -> data streams `logs-ops.events-demo`, `logs-sqlserver.errorlog-demo`, `metrics-ops.host-demo` |
| 2 | `02_generate_load.py` | backfills 24h of data with all scenarios; `--replay <scenario>` plays an incident live |
| 3 | `03_rca.py` | classifies every unclean reboot, writes `ops-rca-findings` |
| 4 | `04_rules.py` | 8 Kibana ES|QL alert rules (tag `olly-demo`); 4 of them run the RCA case workflow |
| 5 | `05_create_agent.py` | **Ops RCA Agent** (`ops-rca-agent`) in Agent Builder: ES|QL over the three streams, alerts, hosts, change points, cases |
| 6 | `06_workflows.py` | registers `workflows/alert_to_rca_case.yaml` (run `06` before `04` so the rules can reference it) |

## Alert -> case -> RCA agent
Alert fires (SQL AG automatic failover, hypervisor host failure/HA restarts, guest OOM/panic, EC2 status check) ->
workflow `alert-to-rca-case` creates an Observability case -> the agent investigates in three stages on one conversation
(scope & impact, timeline & root cause, remediation) -> each stage is posted as a case comment. Open the case in
Observability > Cases, or the conversation in Agent Builder. Only one rule per incident type opens a case to avoid duplicates.

## Scenarios
| Scenario | History | Expected behavior |
|---|---|---|
| `patch_window` | -20h | planned rolling reboots — **no** unexpected-reboot alert |
| `drs_rebalance` | -17h | vMotion/AHV live-migration noise + one manual migration |
| `sql_manual_fo` | -14h | planned manual AG failover and failback — **no** automatic-failover alert |
| `nutanix_node` | -11h | AHV node crash -> HA restarts -> unclean boots |
| `aws_mix` | -7h | OOM -> panic reboot, EC2 system-status-check auto-recovery, Spot interruption |
| `sql_failover` | -3h | **headline:** datastore latency -> ESXi PSOD -> vSphere HA -> WSFC eviction (1135) -> automatic AG failover (1480) -> SQL node unclean boot -> resync |

Live demo: `python3 02_generate_load.py --replay sql_failover --speed 4` (about 12 min; rules fire in order:
datastore latency -> host failure/HA -> WSFC eviction -> AG failover -> unclean reboot -> replica not synchronizing).

## Data model
Flat ECS-style fields plus `ops.*`: `ops.platform`, `ops.cluster`, `ops.role`, `ops.vm.name`, `ops.hypervisor.host`,
`ops.boot.previous_shutdown` (clean|unclean|new-instance), `ops.reboot.planned`, `ops.migration.{type,source_host,dest_host}`,
`ops.failed_host`, `ops.datastore.{name,latency_ms}`, `ops.sql.ag.{role,sync_state}`, `sqlserver.ag.*`, `ops.wsfc.*`.
`labels.scenario` is the ground-truth label of generated incidents (hide it in the demo; use it to verify the RCA).

## Useful ES|QL
```esql
// all unexpected reboots
FROM logs-ops.events-* | WHERE event.action == "system-boot" AND ops.boot.previous_shutdown == "unclean"
| KEEP @timestamp, host.name, ops.platform, ops.hypervisor.host

// planned vs unplanned AG failovers
FROM logs-sqlserver.errorlog-* | WHERE event.code == "1480" AND message LIKE "*to \"PRIMARY\"*"
| EVAL type = CASE(message LIKE "*automatic*", "automatic", "manual")
| STATS n = COUNT(*) BY type, host.name

// datastore latency vs SQL batch throughput
FROM metrics-ops.host-* | WHERE host.name == "SQLPRD01" | STATS lat = AVG(system.diskio.latency_ms), bps = AVG(ops.sql.batch_requests_per_sec) BY t = BUCKET(@timestamp, 5 minutes)
```

## NightShift scenario: `slow_burn` (recurring degradation under every alert threshold)
`python3 08_slowburn.py` (after 02) then `python3 09_nightshift_sources.py`.
Change CHG0041655 moved `batch-prd-01` onto `ds-prod-ssd-01` a week ago. Its nightly export (04:30 UTC, 70 -> 88 min, 410 -> 506 GB) pushes datastore
latency to 27 -> 41 ms (rule threshold is 50), SQLPRD01 throughput -25%, app response +~40%. No outage, no alert, no case.
Expected from NightShift: finds the 04:30 recurrence over 7 nights, links it to the batch job and the storage change, rules out host crash / OOM / AG
failover, quantifies impact, notes no alert fired and recommends a lower latency threshold or anomaly rule, and moving/throttling the job.
Ground truth:
```esql
FROM metrics-ops.host-* | WHERE ops.datastore.name == "ds-prod-ssd-01" AND host.name == "esx-prod-02"
| STATS peak_ms = MAX(ops.datastore.latency_ms) BY day = DATE_FORMAT("yyyy-MM-dd", @timestamp), hour = DATE_EXTRACT("hour_of_day", @timestamp)
| WHERE peak_ms > 15 | SORT day, hour
```
