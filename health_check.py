"""Weekly Substack health check for Coda Languez.

Pulls the current stats through the Substack MCP code (imported directly — no
server process needed), writes a JSON snapshot and a markdown report with
week-over-week deltas, then asks `claude -p` to append an
"Analysis & Recommendations" section.

Run:
    python health_check.py            # full report + Claude analysis
    python health_check.py --no-analysis   # numbers only (skip the LLM step)

Output lands in ./health-checks/{snapshots,reports}/.
Requires SUBSTACK_SID in .env (same cookie the MCP server uses).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import server  # loads .env + truststore, exposes the tool functions

ROOT = Path(__file__).parent
SNAP_DIR = ROOT / "health-checks" / "snapshots"
REPORT_DIR = ROOT / "health-checks" / "reports"
CLAUDE_MODEL = "sonnet"
ANALYSIS_TIMEOUT = 240  # seconds


# --------------------------------------------------------------------------- #
# Data collection
# --------------------------------------------------------------------------- #
async def collect() -> dict:
    """Gather everything we need for the report into one dict."""
    conn = await server.test_connection()
    data: dict = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "date": date.today().isoformat(),
        "connection": conn,
    }
    if _err(conn):
        # No point hammering the other endpoints if auth is dead.
        return data
    data["dashboard"] = await server.get_dashboard(30)
    data["subscriber_growth"] = await server.get_subscriber_growth()
    data["top_posts"] = await server.get_top_posts(5)
    data["recent_posts"] = await server.list_published(5)
    data["earnings"] = await server.get_earnings()
    return data


def _err(x) -> bool:
    return isinstance(x, dict) and "error" in x


def pub_data_ok(data: dict) -> bool:
    """True if publication-scoped stats actually came back (pub cookie works)."""
    dash = data.get("dashboard")
    return isinstance(dash, dict) and not _err(dash) and dash.get("subscribers_total") is not None


# --------------------------------------------------------------------------- #
# Snapshot history
# --------------------------------------------------------------------------- #
def previous_snapshot(today_iso: str) -> dict | None:
    """Most recent snapshot that isn't today's."""
    if not SNAP_DIR.exists():
        return None
    files = sorted(p for p in SNAP_DIR.glob("*.json") if p.stem != today_iso)
    if not files:
        return None
    try:
        return json.loads(files[-1].read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def _num(x):
    return x if isinstance(x, (int, float)) else None


def delta(cur, prev) -> str:
    c, p = _num(cur), _num(prev)
    if c is None:
        return "—"
    if p is None:
        return "(no prior)"
    d = c - p
    if isinstance(d, float):
        d = round(d, 2)
    return f"{'+' if d >= 0 else ''}{_fmt(d)}"


def _fmt(x) -> str:
    if isinstance(x, (int, float)):
        return f"{x:,.0f}" if float(x).is_integer() else f"{x:,.2f}"
    return str(x) if x is not None else "—"


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
def build_report(data: dict, prev: dict | None) -> str:
    today = data["date"]
    day_name = date.fromisoformat(today).strftime("%A")
    conn = data.get("connection", {})

    lines = [
        f"# Substack Health Check — Coda Languez",
        f"_{today} ({day_name})_",
        "",
    ]

    if _err(conn):
        lines += [
            "> ⚠️ **Could not authenticate to Substack.** "
            + str(conn.get("error", "")),
            ">",
            "> Update `SUBSTACK_SID` in `.env` with a fresh `substack.sid` cookie, "
            "then re-run. No metrics could be collected this week.",
            "",
        ]
        return "\n".join(lines)

    lines += [
        f"Publication: **{conn.get('publication')}**  ·  as **{conn.get('name') or conn.get('handle')}**",
        "",
    ]

    if not pub_data_ok(data):
        dash_err = data.get("dashboard", {})
        detail = dash_err.get("error", "") if isinstance(dash_err, dict) else ""
        lines += [
            "> ⚠️ **Publication stats unavailable.** Notes/profile auth works, but "
            "the dashboard/subscriber/revenue endpoints did not return data.",
            f">  {detail}".rstrip(),
            ">",
            "> This publication uses a custom domain, so those endpoints need the "
            "`substack.sid` cookie from **newsletter.codalanguez.com** in "
            "`SUBSTACK_PUB_SID`. Add it to `.env` and re-run.",
            "",
        ]
        return "\n".join(lines)

    dash = data.get("dashboard", {})
    pdash = (prev or {}).get("dashboard", {}) if prev else {}
    lines += [
        "## Snapshot (last 30 days)",
        "",
        "| Metric | Value | Δ vs last check |",
        "| --- | ---: | ---: |",
        f"| Total subscribers | {_fmt(dash.get('subscribers_total'))} | {delta(dash.get('subscribers_total'), pdash.get('subscribers_total'))} |",
        f"| Paid subscribers | {_fmt(dash.get('paid_subscribers'))} | {delta(dash.get('paid_subscribers'), pdash.get('paid_subscribers'))} |",
        f"| Views (30d) | {_fmt(dash.get('views_total'))} | {delta(dash.get('views_total'), pdash.get('views_total'))} |",
        f"| 30d subscriber growth | {_fmt(dash.get('subscribers_growth'))} | |",
        f"| ARR | {_fmt(dash.get('arr'))} | {delta(dash.get('arr'), pdash.get('arr'))} |",
        "",
    ]
    if prev:
        lines.append(f"_Compared against snapshot from {prev.get('date', 'unknown')}._\n")

    # Top posts
    top = data.get("top_posts", [])
    lines += ["## Top posts by engagement", ""]
    if isinstance(top, list) and top and not _err(top[0]):
        for i, p in enumerate(top, 1):
            lines.append(
                f"{i}. **{p.get('title', 'Untitled')}** — "
                f"{p.get('reactions', 0)} hearts, {p.get('comments', 0)} comments"
            )
    else:
        lines.append("_No engagement data available._")
    lines.append("")

    # Recent posts
    recent = data.get("recent_posts", [])
    lines += ["## Recently published", ""]
    if isinstance(recent, list) and recent and not _err(recent[0]):
        for p in recent:
            lines.append(f"- [{p.get('title', 'Untitled')}]({p.get('url', '')}) — {p.get('date', '')}")
    else:
        lines.append("_No recent posts available._")
    lines.append("")

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Claude analysis
# --------------------------------------------------------------------------- #
def run_analysis(report_md: str, data: dict, prev: dict | None) -> str:
    """Ask `claude -p` for an analysis section based on the numbers we collected."""
    claude = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude.exe")
    if not Path(claude).exists():
        return "_Analysis skipped: `claude` CLI not found._"

    prior = json.dumps((prev or {}).get("dashboard", {}), default=str) if prev else "none"
    prompt = f"""You are analysing a weekly Substack health check for Coda Languez, an author of \
dark-comedy / horror / magic-realism / dark-romance fiction who publishes posts and Notes.

Below is THIS WEEK's report (numbers already computed) and last check's raw dashboard. \
Write ONLY a concise markdown section titled "## Analysis & Recommendations" — no preamble, \
no restating the raw table. Cover, in short bullet points:
- What moved and whether it's healthy (subscribers, paid, views, engagement).
- What the top-performing posts suggest about what's resonating.
- 3 concrete, specific actions for the coming week (cadence, topics, Notes strategy, \
paid conversion). Keep it grounded in the numbers; if a metric is missing, say so briefly.

Do not use any tools. Base everything on the data provided.

THIS WEEK'S REPORT:
{report_md}

LAST CHECK DASHBOARD (raw): {prior}
"""
    try:
        proc = subprocess.run(
            [claude, "-p", prompt, "--model", CLAUDE_MODEL],
            capture_output=True, text=True, timeout=ANALYSIS_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"_Analysis skipped: {exc}._"
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    # claude prints auth/errors to stdout, so treat an auth message as failure too.
    failed = proc.returncode != 0 or not out or out.lower().startswith("failed to authenticate")
    if failed:
        detail = (err or out)[:400]
        hint = ""
        if "authenticate" in detail.lower() or "401" in detail:
            hint = " Re-authenticate the Claude CLI (run `claude` and log in), then re-run."
        return (f"## Analysis & Recommendations\n\n"
                f"_Analysis unavailable (claude exit {proc.returncode}).{hint}_\n\n> {detail}")
    return out if out.lstrip().startswith("##") else "## Analysis & Recommendations\n\n" + out


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-analysis", action="store_true", help="skip the Claude analysis step")
    args = ap.parse_args()

    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    data = asyncio.run(collect())
    today = data["date"]

    # Persist raw snapshot (before analysis, so history is intact even if Claude fails).
    (SNAP_DIR / f"{today}.json").write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")

    prev = previous_snapshot(today)
    report = build_report(data, prev)

    # Only spend an LLM call when there are real numbers to analyse.
    if not args.no_analysis and pub_data_ok(data):
        analysis = run_analysis(report, data, prev)
        report = report + "\n" + analysis + "\n"

    out_path = REPORT_DIR / f"{today}.md"
    out_path.write_text(report, encoding="utf-8")

    if _err(data.get("connection", {})):
        status = "auth-failed"
    elif not pub_data_ok(data):
        status = "no-pub-data"
    else:
        status = "ok"
    print(f"[{status}] report -> {out_path}")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with (ROOT / "health-checks" / "run.log").open("a", encoding="utf-8") as log:
        log.write(f"{stamp}\t{status}\t{out_path.name}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
