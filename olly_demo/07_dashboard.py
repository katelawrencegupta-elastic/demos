"""Create the Observability dashboard 'Ops resilience: reboots, failovers & migrations' (ES|QL panels, idempotent)."""
import json
from common import kb, KB_URL

DASH_ID = "olly-ops-resilience"
W = "WHERE @timestamp <= ?_tend AND @timestamp > ?_tstart"
EVT, SQLS, MET = "logs-ops.events-*", "logs-sqlserver.errorlog-*", "metrics-ops.host-*"
BK = "t = BUCKET(@timestamp, 40, ?_tstart, ?_tend)"
UNEXPECTED = 'event.action == "system-boot" AND ops.boot.previous_shutdown == "unclean"'
AG_PRIMARY = 'event.code == "1480" AND message LIKE "*to \\"PRIMARY\\"*"'
RED, BLUE, GREY, ORANGE, TEAL = "#BD271E", "#6092C0", "#98A2B3", "#E7664C", "#54B399"

panels = []


def add(x, y, w, h, kind, config):
    panels.append({"id": f"p{len(panels) + 1:02d}", "type": "vis", "grid": {"x": x, "y": y, "w": w, "h": h}, "config": config})


def kpi(x, y, w, title, desc, query, col, color=None):
    add(x, y, w, 5, "metric", {
        "type": "metric", "title": title, "description": desc, "sampling": 1, "ignore_global_filters": False,
        "data_source": {"type": "esql", "query": query},
        "styling": {"density": "default", "primary": {"position": "bottom", "labels": {"alignment": "left"}, "value": {"alignment": "right", "sizing": "auto"}}},
        "metrics": [{"column": col, "format": {"type": "number", "decimals": 0, "compact": False}, "type": "primary",
                     "color": {"type": "static", "color": color} if color else {"type": "auto"}}]})


def chart(x, y, w, h, title, desc, query, ctype, ycol, breakdown=None, colors=None):
    layer = {"sampling": 1, "ignore_global_filters": False, "data_source": {"type": "esql", "query": query}, "type": ctype,
             "y": [{"column": ycol, "axis": "y"}], "x": {"column": "t", "label": "@timestamp"}}
    if breakdown:
        bd = {"column": breakdown, "color": {"mode": "categorical", "palette": "eui_amsterdam"}}
        bd["color"]["mapping"] = []
        if colors:
            bd["color"]["mapping"] = [{"values": [k], "color": {"type": "color_code", "value": v}} for k, v in colors.items()]
        layer["breakdown_by"] = bd
    add(x, y, w, h, "xy", {
        "type": "xy", "title": title, "description": desc,
        "legend": {"visibility": "visible", "placement": "outside", "layout": {"type": "grid", "truncate": {"max_lines": 1}}, "position": "bottom"},
        "axis": {"x": {"title": {"visible": False}, "ticks": {"visible": True}, "grid": {"visible": False}, "labels": {"orientation": "horizontal"}, "scale": "temporal", "domain": {"type": "fit", "rounding": False}},
                 "y": {"title": {"visible": False}, "ticks": {"visible": True}, "grid": {"visible": True}, "labels": {"orientation": "horizontal"}, "scale": "linear", "domain": {"type": "full", "rounding": True}}},
        "styling": {"overlays": {"partial_buckets": {"visible": False}, "current_time_marker": {"visible": False}}},
        "layers": [layer]})


def table(x, y, w, h, title, desc, query, rows, metrics):
    add(x, y, w, h, "data_table", {
        "type": "data_table", "title": title, "description": desc, "sampling": 1, "ignore_global_filters": False,
        "data_source": {"type": "esql", "query": query},
        "styling": {"density": {"mode": "compact", "height": {"value": {"type": "custom", "lines": 1}}}},
        "metrics": [{"column": c, "label": l, "visible": True, "alignment": "right"} for c, l in metrics],
        "rows": [{"column": c, "label": l, "visible": True, "alignment": "left", "click_filter": False} for c, l in rows]})


# ---- row 1: KPIs (6 x 8 cols)
kpi(0, 0, 8, "Unexpected reboots", "Unclean boots: crash, OOM, host failure, power loss.",
    f"FROM {EVT} | {W} | WHERE {UNEXPECTED} | STATS `Unexpected reboots` = COUNT(*)", "Unexpected reboots", RED)
kpi(8, 0, 8, "Planned reboots", "Shutdowns carrying a change id (patch windows).",
    f'FROM {EVT} | {W} | WHERE event.action == "system-shutdown" AND ops.reboot.planned == true | STATS `Planned reboots` = COUNT(*)', "Planned reboots", BLUE)
kpi(16, 0, 8, "AG automatic failovers", "SQL Always On roles changed without a DBA command (error 1480, automatic failover).",
    f'FROM {SQLS} | {W} | WHERE {AG_PRIMARY} AND message LIKE "*automatic failover*" | STATS `Automatic failovers` = COUNT(*)', "Automatic failovers", RED)
kpi(24, 0, 8, "AG manual failovers", "Planned, DBA-initiated availability group failovers.",
    f'FROM {SQLS} | {W} | WHERE {AG_PRIMARY} AND message LIKE "*manual failover*" | STATS `Manual failovers` = COUNT(*)', "Manual failovers", BLUE)
kpi(32, 0, 8, "VMs restarted by HA", "VMs restarted on another host after a hypervisor failure (vSphere HA / Acropolis HA).",
    f'FROM {EVT} | {W} | WHERE event.action == "vm-ha-restart" | STATS `HA restarts` = COUNT(*)', "HA restarts", ORANGE)
kpi(40, 0, 8, "VM migrations (vMotion / live)", "DRS / ADS and manual migrations; excludes HA restarts.",
    f'FROM {EVT} | {W} | WHERE event.action == "vm-migrated" | STATS `Migrations` = COUNT(*)', "Migrations", TEAL)

# ---- row 2: reboots and migrations over time
chart(0, 5, 24, 11, "Reboots over time: planned vs unexpected",
      "Planned = shutdown with a change id. Unexpected = boot after an unclean shutdown. A planned patch window never shows up as red.",
      f'FROM {EVT} | {W} | EVAL kind = CASE(event.action == "system-shutdown" AND ops.reboot.planned == true, "Planned", {UNEXPECTED}, "Unexpected") '
      f'| WHERE kind IS NOT NULL | STATS reboots = COUNT(*) BY {BK}, kind',
      "bar_stacked", "reboots", "kind", {"Unexpected": RED, "Planned": BLUE})
chart(24, 5, 24, 11, "VM migrations and HA restarts over time",
      "drs = automatic load balancing, manual = operator initiated, ha = restart after host failure.",
      f'FROM {EVT} | {W} | WHERE event.action IN ("vm-migrated", "vm-ha-restart") | STATS migrations = COUNT(*) BY {BK}, type = ops.migration.type',
      "bar_stacked", "migrations", "type", {"ha": ORANGE, "drs": TEAL, "manual": BLUE})

# ---- row 3: the causal chain (storage -> host -> SQL -> app)
chart(0, 16, 16, 11, "Datastore latency (ms) by host",
      "Shared datastore latency as seen by each hypervisor. Normal is ~3 ms; the SQL failover incident starts with a climb here.",
      f"FROM {MET} | {W} | WHERE ops.datastore.latency_ms IS NOT NULL | STATS latency_ms = ROUND(AVG(ops.datastore.latency_ms), 1) BY {BK}, host.name",
      "line", "latency_ms", "host.name")
chart(16, 16, 16, 11, "SQL batch requests/sec by node",
      "Throughput drops on the failing primary before the crash and moves to the partner when the AG fails over.",
      f"FROM {MET} | {W} | WHERE ops.sql.batch_requests_per_sec IS NOT NULL | STATS batch_per_sec = ROUND(AVG(ops.sql.batch_requests_per_sec)) BY {BK}, host.name",
      "line", "batch_per_sec", "host.name")
chart(32, 16, 16, 11, "App tier HTTP 5xx per minute",
      "User impact: the 5xx burst while the availability group is failing over.",
      f"FROM {MET} | {W} | WHERE ops.app.http_5xx_per_min IS NOT NULL AND ops.role == \"app\" | STATS errors = ROUND(SUM(ops.app.http_5xx_per_min)) BY {BK}",
      "bar_stacked", "errors")

# ---- row 4: tables
table(0, 27, 16, 12, "Unexpected reboots by host", "Hosts with the most unclean boots in range.",
      f"FROM {EVT} | {W} | WHERE {UNEXPECTED} | STATS reboots = COUNT(*), last_seen = MAX(@timestamp) BY host.name, ops.platform "
      "| SORT reboots DESC, last_seen DESC | LIMIT 15",
      [("host.name", "Host"), ("ops.platform", "Platform")], [("reboots", "Reboots"), ("last_seen", "Last seen")])
table(16, 27, 16, 12, "Availability group role changes", "Every time a replica became PRIMARY, split by how it happened (1480).",
      f'FROM {SQLS} | {W} | WHERE {AG_PRIMARY} | EVAL how = CASE(message LIKE "*automatic failover*", "automatic", "manual") '
      "| STATS failovers = COUNT(*), last_seen = MAX(@timestamp) BY new_primary = host.name, how | SORT last_seen DESC",
      [("new_primary", "New primary"), ("how", "How")], [("failovers", "Failovers"), ("last_seen", "Last seen")])
table(32, 27, 16, 12, "Automated RCA: reboot root causes", "From the ops-rca-findings index written by 03_rca.py (re-run it to refresh).",
      f"FROM ops-rca-findings | {W} | STATS reboots = COUNT(*), last_seen = MAX(@timestamp) BY category, platform | SORT reboots DESC",
      [("category", "Root cause"), ("platform", "Platform")], [("reboots", "Reboots"), ("last_seen", "Last seen")])

BODY = {
    "title": "Ops resilience: reboots, failovers & migrations",
    "description": "Hybrid VMware / Nutanix / AWS fleet and SQL Always On: unexpected vs planned reboots, availability group failovers, "
                   "HA restarts and migrations, with the storage -> host -> SQL -> app impact chain.",
    "tags": ["olly-demo"],
    "time_range": {"from": "now-24h", "to": "now"},
    "refresh_interval": {"pause": False, "value": 30000},
    "options": {"auto_apply_filters": True, "hide_panel_titles": False, "hide_panel_borders": False, "use_margins": True,
                "sync_colors": False, "sync_tooltips": True, "sync_cursor": True},
    "filters": [], "panels": panels,
}

kb("DELETE", f"/api/dashboards/{DASH_ID}", ok_404=True)
r = kb("PUT", f"/api/dashboards/{DASH_ID}", BODY)
print("dashboard", r.get("id", DASH_ID), f"-> {KB_URL}/app/dashboards#/view/{DASH_ID}")
