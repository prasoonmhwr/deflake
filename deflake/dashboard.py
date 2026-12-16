from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Deflake Dashboard</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0d1117;
      --panel: #161b22;
      --panel-2: #1f2630;
      --border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --ok: #3fb950;
      --bad: #f85149;
      --warning: #d29922;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 22px 28px 10px;
    }
    h1 { margin: 0; font-size: 22px; font-weight: 650; letter-spacing: -0.02em; }
    h2 { margin: 0; font-size: 15px; font-weight: 600; }
    p { margin: 0; }
    .muted { color: var(--muted); font-size: 12px; }
    #status { margin-top: 4px; font-size: 12px; color: var(--muted); }
    .live-dot {
      width: 10px;
      height: 10px;
      border-radius: 50%;
      background: var(--muted);
      box-shadow: 0 0 0 4px rgba(139, 148, 158, 0.12);
    }
    .live-dot.live {
      background: var(--ok);
      box-shadow: 0 0 0 4px rgba(63, 185, 80, 0.16);
    }
    .live-dot.error { background: var(--bad); }
    main { padding: 12px 28px 32px; max-width: 1280px; margin: 0 auto; }
    .cards {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 14px;
      margin-bottom: 16px;
    }
    .card, .panel {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
    }
    .card { padding: 16px 18px; }
    .card span { display: block; color: var(--muted); font-size: 12px; margin-bottom: 8px; }
    .card strong { font-size: 28px; font-weight: 650; letter-spacing: -0.03em; }
    .card strong.ok { color: var(--ok); }
    .card strong.bad { color: var(--bad); }
    .panel { padding: 18px; margin-bottom: 16px; }
    .panel-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 12px;
    }
    #chart-meta { margin-top: 4px; }
    label { color: var(--muted); font-size: 12px; display: flex; align-items: center; gap: 8px; }
    select {
      background: var(--panel-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 7px 9px;
      max-width: 360px;
      font: inherit;
      font-size: 12px;
    }
    #chart { display: block; width: 100%; height: auto; min-height: 240px; }
    .chart-grid { stroke: #2a313b; stroke-width: 1; }
    .chart-axis { fill: var(--muted); font-size: 11px; }
    .chart-line { fill: none; stroke: var(--accent); stroke-width: 2.5; stroke-linejoin: round; stroke-linecap: round; }
    .chart-area { fill: rgba(88, 166, 255, 0.12); }
    .chart-failed { fill: var(--bad); }
    .chart-last { fill: var(--accent); stroke: var(--panel); stroke-width: 2; }
    .chart-empty { fill: var(--muted); font-size: 13px; }
    .table-wrap { overflow-x: auto; margin-top: 12px; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; }
    th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); white-space: nowrap; }
    th { color: var(--muted); font-weight: 500; }
    tbody tr { cursor: pointer; }
    tbody tr:hover { background: rgba(88, 166, 255, 0.06); }
    tbody tr.selected { background: rgba(88, 166, 255, 0.1); }
    .target { max-width: 430px; overflow: hidden; text-overflow: ellipsis; }
    .badge {
      display: inline-block;
      margin-left: 6px;
      padding: 1px 6px;
      border-radius: 999px;
      background: rgba(210, 153, 34, 0.16);
      color: var(--warning);
      font-size: 10px;
    }
    .ok { color: var(--ok); }
    .bad { color: var(--bad); }
    @media (max-width: 800px) {
      header, main { padding-left: 16px; padding-right: 16px; }
      .cards { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .panel-head { flex-direction: column; }
    }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Deflake Dashboard</h1>
      <p id="status">Loading...</p>
    </div>
    <div class="live-dot" id="live-dot" aria-hidden="true"></div>
  </header>
  <main>
    <section class="cards">
      <article class="card"><span>Total runs</span><strong id="stat-total">0</strong></article>
      <article class="card"><span>Passed</span><strong id="stat-passed" class="ok">0</strong></article>
      <article class="card"><span>Failed</span><strong id="stat-failed" class="bad">0</strong></article>
      <article class="card"><span>Failure rate</span><strong id="stat-rate">0.0%</strong></article>
    </section>
    <section class="panel">
      <div class="panel-head">
        <div>
          <h2>Flake-rate chart</h2>
          <p class="muted" id="chart-meta">No run yet</p>
        </div>
        <label>Session <select id="session-select" aria-label="Run session"></select></label>
      </div>
      <svg id="chart" viewBox="0 0 760 300" role="img" aria-label="Cumulative failure rate chart"></svg>
    </section>
    <section class="panel">
      <h2>Run sessions</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Target</th>
              <th>Progress</th>
              <th>Passed</th>
              <th>Failed</th>
              <th>Failure rate</th>
              <th>Updated</th>
            </tr>
          </thead>
          <tbody id="sessions-body">
            <tr><td colspan="6" class="muted">No runs recorded yet.</td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </main>
  <script>
    const POLL_MS = 1000;
    const SVG_NS = "http://www.w3.org/2000/svg";
    let selectedSessionId = null;
    let latestState = null;

    function formatPercent(value) {
      return `${Number(value || 0).toFixed(1)}%`;
    }

    function formatTime(iso) {
      if (!iso) return "-";
      const date = new Date(iso);
      if (Number.isNaN(date.getTime())) return "-";
      return date.toLocaleTimeString();
    }

    function setStatus(text, live, error) {
      document.getElementById("status").textContent = text;
      const dot = document.getElementById("live-dot");
      dot.className = "live-dot" + (live ? " live" : "") + (error ? " error" : "");
    }

    function el(tag, attrs = {}) {
      const element = document.createElement(tag);
      Object.entries(attrs).forEach(([key, value]) => element.setAttribute(key, value));
      return element;
    }

    function svgEl(tag, attrs = {}) {
      const element = document.createElementNS(SVG_NS, tag);
      Object.entries(attrs).forEach(([key, value]) => element.setAttribute(key, value));
      return element;
    }

    function drawChart(session) {
      const svg = document.getElementById("chart");
      svg.innerHTML = "";
      const width = 760, height = 300;
      const left = 52, right = 20, top = 18, bottom = 38;
      const plotW = width - left - right;
      const plotH = height - top - bottom;

      const series = session && Array.isArray(session.series) ? session.series : [];
      if (!series.length) {
        const empty = svgEl("text", {
          x: width / 2,
          y: height / 2,
          "text-anchor": "middle",
          class: "chart-empty",
        });
        empty.textContent = "Waiting for run data...";
        svg.appendChild(empty);
        return;
      }

      const values = series.map((point) => Number(point.failure_percentage) || 0);
      const maxValue = Math.max(...values, 0);
      const yMax = Math.min(100, Math.max(10, Math.ceil(maxValue / 5) * 5));
      const tickCount = 4;

      for (let i = 0; i <= tickCount; i += 1) {
        const y = top + (plotH * i) / tickCount;
        const value = (yMax * (tickCount - i)) / tickCount;
        svg.appendChild(svgEl("line", {
          x1: left, y1: y, x2: left + plotW, y2: y, class: "chart-grid",
        }));
        const label = svgEl("text", {
          x: left - 10, y: y + 4, "text-anchor": "end", class: "chart-axis",
        });
        label.textContent = `${value.toFixed(0)}%`;
        svg.appendChild(label);
      }

      const count = series.length;
      const xFor = (index) => count === 1 ? left + plotW / 2 : left + (plotW * index) / (count - 1);
      const yFor = (value) => top + plotH - ((Math.min(value, yMax) / yMax) * plotH);
      const points = values.map((value, index) => [xFor(index), yFor(value)]);

      const xLabelCount = Math.min(5, count);
      const seen = new Set();
      for (let i = 0; i < xLabelCount; i += 1) {
        const index = xLabelCount === 1 ? 0 : Math.round((i * (count - 1)) / (xLabelCount - 1));
        if (seen.has(index)) continue;
        seen.add(index);
        const label = svgEl("text", {
          x: xFor(index),
          y: height - bottom + 18,
          "text-anchor": "middle",
          class: "chart-axis",
        });
        label.textContent = `run ${series[index].run}`;
        svg.appendChild(label);
      }

      const areaPath = [
        `M ${points[0][0]} ${top + plotH}`,
        ...points.map(([x, y]) => `L ${x} ${y}`),
        `L ${points[points.length - 1][0]} ${top + plotH}`,
        "Z",
      ].join(" ");
      svg.appendChild(svgEl("path", { d: areaPath, class: "chart-area" }));

      const linePath = "M " + points.map(([x, y]) => `${x} ${y}`).join(" L ");
      svg.appendChild(svgEl("path", { d: linePath, class: "chart-line" }));

      series.forEach((point, index) => {
        if (point.status === "failed") {
          svg.appendChild(svgEl("circle", {
            cx: points[index][0],
            cy: points[index][1],
            r: 2.6,
            class: "chart-failed",
          }));
        }
      });

      const lastIndex = points.length - 1;
      svg.appendChild(svgEl("circle", {
        cx: points[lastIndex][0],
        cy: points[lastIndex][1],
        r: 4,
        class: "chart-last",
      }));
    }

    function render(state) {
      latestState = state;
      const aggregate = state.aggregate || {};
      document.getElementById("stat-total").textContent = aggregate.runs || 0;
      document.getElementById("stat-passed").textContent = aggregate.passed || 0;
      document.getElementById("stat-failed").textContent = aggregate.failed || 0;
      document.getElementById("stat-rate").textContent = formatPercent(aggregate.failure_percentage);

      const sessions = Array.isArray(state.sessions) ? state.sessions : [];
      const ids = new Set(sessions.map((session) => session.id));
      if (!selectedSessionId || !ids.has(selectedSessionId)) {
        const active = sessions.find((session) => session.in_progress);
        selectedSessionId = active ? active.id : (sessions[0] ? sessions[0].id : null);
      }

      const select = document.getElementById("session-select");
      select.innerHTML = "";
      if (!sessions.length) {
        const option = el("option");
        option.textContent = "No sessions";
        option.disabled = true;
        option.selected = true;
        select.appendChild(option);
      } else {
        sessions.forEach((session) => {
          const option = el("option", { value: session.id });
          option.textContent = `${session.target || session.id} (${session.completed_runs}/${session.runs})`;
          option.selected = session.id === selectedSessionId;
          select.appendChild(option);
        });
      }

      const selected = sessions.find((session) => session.id === selectedSessionId) || null;
      const meta = document.getElementById("chart-meta");
      if (selected) {
        meta.textContent = `${selected.target || selected.id} · ${formatPercent(selected.failure_percentage)} failure rate · ${selected.failed}/${selected.completed_runs} failed`;
      } else {
        meta.textContent = "No run yet";
      }
      drawChart(selected);

      const body = document.getElementById("sessions-body");
      body.innerHTML = "";
      if (!sessions.length) {
        const row = el("tr");
        const cell = el("td", { colspan: "6", class: "muted" });
        cell.textContent = "No runs recorded yet.";
        row.appendChild(cell);
        body.appendChild(row);
        return;
      }

      sessions.forEach((session) => {
        const row = el("tr");
        if (session.id === selectedSessionId) row.className = "selected";
        row.addEventListener("click", () => {
          selectedSessionId = session.id;
          if (latestState) render(latestState);
        });

        const targetCell = el("td", { class: "target", title: session.target || session.id });
        targetCell.textContent = session.target || session.id;

        const progressCell = el("td");
        progressCell.textContent = `${session.completed_runs}/${session.runs}`;
        if (session.in_progress) {
          const badge = el("span", { class: "badge" });
          badge.textContent = "running";
          progressCell.appendChild(badge);
        }

        const passedCell = el("td", { class: "ok" });
        passedCell.textContent = session.passed;

        const failedCell = el("td", { class: "bad" });
        failedCell.textContent = session.failed;

        const rateCell = el("td");
        rateCell.textContent = formatPercent(session.failure_percentage);

        const updatedCell = el("td", { class: "muted" });
        updatedCell.textContent = formatTime(session.updated_at);

        row.append(targetCell, progressCell, passedCell, failedCell, rateCell, updatedCell);
        body.appendChild(row);
      });
    }

    document.getElementById("session-select").addEventListener("change", (event) => {
      selectedSessionId = event.target.value;
      if (latestState) render(latestState);
    });

    async function poll() {
      try {
        const response = await fetch("/api/state", { cache: "no-store" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const state = await response.json();
        render(state);
        const active = Number(state.aggregate && state.aggregate.active_sessions) || 0;
        setStatus(active > 0 ? `Live · ${active} active session${active === 1 ? "" : "s"}` : "Live · watching for runs", true, false);
      } catch (error) {
        setStatus("Reconnecting...", false, true);
      }
    }

    poll();
    setInterval(poll, POLL_MS);
  </script>
</body>
</html>
"""


def _iso_timestamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


def _as_rate(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    return None


def collect_dashboard_state(artifacts_dir: Path) -> dict[str, Any]:
    artifacts_dir = artifacts_dir.expanduser().resolve()
    sessions: list[dict[str, Any]] = []
    fixes: list[dict[str, Any]] = []

    entries: list[tuple[float, Path]] = []
    if artifacts_dir.is_dir():
        for path in artifacts_dir.rglob("summary.json"):
            try:
                entries.append((path.stat().st_mtime, path))
            except OSError:
                continue
    entries.sort(key=lambda item: item[0], reverse=True)

    for modified_at, path in entries[:250]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        try:
            relative_id = path.relative_to(artifacts_dir).as_posix()
        except ValueError:
            relative_id = str(path)
        updated_at = _iso_timestamp(modified_at)

        results = data.get("results")
        if isinstance(results, list) and isinstance(data.get("runs"), int):
            completed_runs = len(results)
            requested_runs = data.get("runs", completed_runs)
            if not isinstance(requested_runs, int):
                requested_runs = completed_runs
            passed = 0
            failed = 0
            running_failed = 0
            series: list[dict[str, Any]] = []
            for index, result in enumerate(results, start=1):
                if not isinstance(result, dict):
                    continue
                is_passed = (
                    bool(result.get("passed"))
                    if "passed" in result
                    else result.get("status") == "passed"
                )
                if is_passed:
                    passed += 1
                else:
                    failed += 1
                    running_failed += 1
                series.append(
                    {
                        "run": index,
                        "status": "passed" if is_passed else "failed",
                        "failure_rate": round(running_failed / index, 6),
                        "failure_percentage": round((running_failed / index) * 100, 2),
                    }
                )
            completed_runs = len(series)
            failure_rate = round(failed / completed_runs, 6) if completed_runs else 0.0
            failure_percentage = (
                round((failed / completed_runs) * 100, 2) if completed_runs else 0.0
            )
            sessions.append(
                {
                    "id": relative_id,
                    "kind": "run",
                    "path": data.get("path"),
                    "test": data.get("test"),
                    "target": data.get("target"),
                    "runs": requested_runs,
                    "completed_runs": completed_runs,
                    "passed": passed,
                    "failed": failed,
                    "failure_rate": failure_rate,
                    "failure_percentage": failure_percentage,
                    "in_progress": completed_runs < requested_runs,
                    "updated_at": updated_at,
                    "output_dir": data.get("output_dir"),
                    "summary_file": data.get("summary_file") or str(path),
                    "series": series,
                }
            )
            continue

        attempts = data.get("attempts")
        if isinstance(attempts, list):
            fixes.append(
                {
                    "id": relative_id,
                    "kind": "fix",
                    "path": data.get("path"),
                    "test": data.get("test"),
                    "target": data.get("target"),
                    "success": bool(data.get("success")),
                    "fixed": bool(data.get("fixed")),
                    "attempts": len(attempts),
                    "initial_failure_rate": _as_rate(data.get("initial_failure_rate")),
                    "failure_rate": _as_rate(data.get("failure_rate")),
                    "report_file": data.get("report_file"),
                    "updated_at": updated_at,
                }
            )

    sessions.sort(key=lambda session: session["updated_at"], reverse=True)
    fixes.sort(key=lambda fix: fix["updated_at"], reverse=True)

    total_runs = sum(session["completed_runs"] for session in sessions)
    total_passed = sum(session["passed"] for session in sessions)
    total_failed = sum(session["failed"] for session in sessions)
    overall_failure_rate = round(total_failed / total_runs, 6) if total_runs else 0.0
    overall_failure_percentage = (
        round((total_failed / total_runs) * 100, 2) if total_runs else 0.0
    )
    aggregate = {
        "runs": total_runs,
        "passed": total_passed,
        "failed": total_failed,
        "failure_rate": overall_failure_rate,
        "failure_percentage": overall_failure_percentage,
        "sessions": len(sessions),
        "active_sessions": sum(1 for session in sessions if session["in_progress"]),
    }
    return {
        "generated_at": _iso_timestamp(time.time()),
        "artifacts_dir": str(artifacts_dir),
        "aggregate": aggregate,
        "sessions": sessions,
        "fixes": fixes,
    }


class _DashboardHandler(BaseHTTPRequestHandler):
    artifacts_dir: Path = Path(".deflake")

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", DASHBOARD_HTML.encode("utf-8"))
            return
        if path == "/api/state":
            state = collect_dashboard_state(self.artifacts_dir)
            body = json.dumps(state).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
            return
        if path == "/healthz":
            self._send(200, "text/plain; charset=utf-8", b"ok\n")
            return
        self._send(404, "text/plain; charset=utf-8", b"not found\n")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_server(host: str, port: int, artifacts_dir: Path) -> ThreadingHTTPServer:
    resolved_dir = artifacts_dir.expanduser().resolve()
    handler = type(
        "BoundDashboardHandler",
        (_DashboardHandler,),
        {"artifacts_dir": resolved_dir},
    )
    return _DashboardServer((host, port), handler)
