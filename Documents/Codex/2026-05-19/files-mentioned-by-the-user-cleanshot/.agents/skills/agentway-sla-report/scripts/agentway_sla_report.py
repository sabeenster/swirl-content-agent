#!/usr/bin/env python3
"""Generate a compact Agentway ticket SLA report for any project."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


DEFAULT_API_URL = "https://api.agentway.com/api/v1"
DEFAULT_LIMIT = 10000
DEFAULT_TIMEOUT_SECONDS = 180
DEFAULT_SLA_PROJECTS = "BIG,FUTURE,KNKG,TIPSY"
DEFAULT_TIMEZONE = "America/New_York"
AGENTWAY_TOKEN_ENV = "AGENTWAY_CLI_TOKEN"
PROJECT_ID_ENV = "AGENTWAY_PROJECT_ID"
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate Agentway SLA ticket counts for any project.")
    parser.add_argument("--project", default="", help="Agentway project slug, name, or UUID.")
    parser.add_argument(
        "--projects",
        default="",
        help="Comma-separated project slugs/names/UUIDs for one combined multi-project report.",
    )
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help="Agentway API base URL.")
    parser.add_argument("--app-url", default="", help="Deprecated; links are no longer included in Slack reports.")
    parser.add_argument("--report-date", default="", help="Report date as YYYY-MM-DD. Defaults to today.")
    parser.add_argument("--month", default="", help="Resolved-ticket month as YYYY-MM. Defaults to report month.")
    parser.add_argument("--timezone", default=DEFAULT_TIMEZONE, help="Business timezone for resolved-today totals.")
    parser.add_argument(
        "--resolved-total-day",
        choices=("auto", "today", "yesterday"),
        default="auto",
        help="Which local day to use for the top resolved-ticket total. Auto uses yesterday before noon and today from noon onward.",
    )
    parser.add_argument("--token", default="", help="Agentway API token. Defaults to AGENTWAY_CLI_TOKEN or CLI config.")
    parser.add_argument("--project-label", default="", help="Override project display name in report title.")
    parser.add_argument("--json", action="store_true", help="Print structured JSON instead of text.")
    parser.add_argument(
        "--post-slack",
        action="store_true",
        help="Post the compact report to Slack for local/manual testing. App.agentway automations should post through Otto instead.",
    )
    parser.add_argument("--channel-id", default="", help="Slack channel ID for --post-slack.")
    parser.add_argument(
        "--post-owner-project",
        default="",
        help="Only post Slack when the current AGENTWAY_PROJECT_ID resolves to this project. Useful when several automations share one combined report.",
    )
    return parser.parse_args()


def normalize_api_url(api_url: str) -> str:
    return api_url.rstrip("/")


def agentway_credentials_paths() -> list[Path]:
    home = Path.home()
    return [
        home / "Library" / "Application Support" / "agentway" / "credentials.json",
        home / ".local" / "share" / "agentway" / "credentials.json",
        home / ".config" / "agentway" / "credentials.json",
    ]


def load_agentway_token(api_url: str, explicit_token: str = "") -> str:
    if explicit_token:
        return explicit_token
    if env_token := os.environ.get(AGENTWAY_TOKEN_ENV):
        return env_token

    normalized = normalize_api_url(api_url)
    for path in agentway_credentials_paths():
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        token = (data.get("tokens") or {}).get(normalized)
        if token:
            return str(token)
    raise RuntimeError(
        f"Agentway token not found. Run `agentway login` or set {AGENTWAY_TOKEN_ENV}."
    )


def api_request(
    api_url: str,
    token: str,
    method: str,
    path: str,
    *,
    params: dict[str, object] | None = None,
    project_id: str | None = None,
) -> dict[str, object]:
    query = f"?{urlencode(params or {}, doseq=True)}" if params else ""
    url = f"{normalize_api_url(api_url)}/{path.lstrip('/')}{query}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if project_id:
        headers["X-Project-ID"] = project_id
    request = Request(url, method=method, headers=headers)
    try:
        with urlopen(request, timeout=DEFAULT_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"Agentway API request failed ({exc.code}): {body}") from exc


def resolve_project(api_url: str, token: str, raw_project: str) -> dict[str, str]:
    project = (raw_project or os.environ.get(PROJECT_ID_ENV) or "").strip()
    if not project:
        raise RuntimeError(f"Provide --project or set {PROJECT_ID_ENV}.")

    payload = api_request(api_url, token, "GET", "projects/")
    projects = payload.get("data") or []
    project_lower = project.lower()
    for candidate in projects:
        slug = str(candidate.get("slug") or "")
        name = str(candidate.get("name") or "")
        candidate_id = str(candidate.get("id") or "")
        if project_lower in {slug.lower(), name.lower(), candidate_id.lower()}:
            return {"id": candidate_id, "slug": slug, "name": name}
    raise RuntimeError(f"Project {project!r} was not found in Agentway.")


def list_tickets(
    api_url: str,
    token: str,
    project_id: str,
    status: str,
) -> list[dict[str, object]]:
    tickets: list[dict[str, object]] = []
    offset = 0
    while True:
        payload = api_request(
            api_url,
            token,
            "GET",
            "tickets",
            params={"statuses": status, "sort": "latest_updated", "limit": DEFAULT_LIMIT, "offset": offset},
            project_id=project_id,
        )
        items = payload.get("items") or []
        if not isinstance(items, list):
            raise RuntimeError("Agentway tickets response did not include a list of items")
        tickets.extend(items)
        if len(items) < DEFAULT_LIMIT:
            break
        offset += DEFAULT_LIMIT
    return tickets


def parse_report_date(raw: str) -> date:
    if raw:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    return date.today()


def month_bounds(report_date: date, raw_month: str) -> tuple[str, str, str]:
    if raw_month:
        year, month = [int(part) for part in raw_month.split("-", 1)]
    else:
        year, month = report_date.year, report_date.month
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start.isoformat(), end.isoformat(), start.strftime("%B")


def day_bounds(report_date: date, timezone_name: str) -> tuple[str, str]:
    start_local = datetime.combine(report_date, time.min, ZoneInfo(timezone_name))
    end_local = start_local + timedelta(days=1)
    return (
        start_local.astimezone(ZoneInfo("UTC")).isoformat().replace("+00:00", "Z"),
        end_local.astimezone(ZoneInfo("UTC")).isoformat().replace("+00:00", "Z"),
    )


def ordinal(day: int) -> str:
    if 10 <= day % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def report_title(project_name: str, report_date: date) -> str:
    return f"{project_name} | {report_date.strftime('%B')} {ordinal(report_date.day)}"


def project_header(project_name: str, report_date: date, resolved_month: int) -> str:
    return f":small_blue_diamond: {project_name} | Resolved this month: {resolved_month:,}"


def compute_counts(
    open_tickets: list[dict[str, object]],
    closed_tickets: list[dict[str, object]],
    month_start: str,
    month_end: str,
) -> dict[str, object]:
    fmr_required = [ticket for ticket in open_tickets if not ticket.get("last_outbound_message_at")]
    post_fmr = [ticket for ticket in open_tickets if ticket.get("last_outbound_message_at")]
    post_fmr_needs_reply = [ticket for ticket in post_fmr if ticket.get("waiting_since_at")]
    waiting_for_customer = [ticket for ticket in post_fmr if not ticket.get("waiting_since_at")]
    resolved_this_month = [
        ticket
        for ticket in closed_tickets
        if month_start <= str(ticket.get("closed_at") or "") < month_end
        and str(ticket.get("closed_reason") or "").strip().lower() == "resolved"
    ]
    oldest_fmr = oldest_fmr_ticket(fmr_required)
    return {
        "total_open": len(open_tickets),
        "resolved_month": len(resolved_this_month),
        "fmr_required": len(fmr_required),
        "oldest_fmr_ticket_id": oldest_fmr.get("friendly_id", "") if oldest_fmr else "",
        "oldest_fmr_date": oldest_fmr.get("date", "") if oldest_fmr else "",
        "oldest_fmr_at": oldest_fmr.get("at", "") if oldest_fmr else "",
        "post_fmr_unresolved": len(post_fmr),
        "post_fmr_needs_reply": len(post_fmr_needs_reply),
        "waiting_for_customer": len(waiting_for_customer),
    }


def oldest_fmr_ticket(fmr_required: list[dict[str, object]]) -> dict[str, str] | None:
    if not fmr_required:
        return None
    oldest = min(
        fmr_required,
        key=lambda ticket: str(
            ticket.get("first_message_at")
            or ticket.get("last_inbound_message_at")
            or ticket.get("waiting_since_at")
            or "9999"
        ),
    )
    oldest_at = str(
        oldest.get("first_message_at")
        or oldest.get("last_inbound_message_at")
        or oldest.get("waiting_since_at")
        or ""
    )
    return {
        "friendly_id": str(oldest.get("friendly_id") or oldest.get("ticket_id") or oldest.get("id") or ""),
        "at": oldest_at,
        "date": oldest_at[:10],
    }


def count_resolved_in_window(closed_tickets: list[dict[str, object]], start: str, end: str) -> int:
    return len(
        [
            ticket
            for ticket in closed_tickets
            if start <= str(ticket.get("closed_at") or "") < end
            and str(ticket.get("closed_reason") or "").strip().lower() == "resolved"
        ]
    )


def resolved_total_day(report_date: date, timezone_name: str, mode: str) -> tuple[date, str]:
    if mode == "yesterday":
        return report_date - timedelta(days=1), "yesterday"
    if mode == "today":
        return report_date, "today"
    now_local = datetime.now(ZoneInfo(timezone_name))
    if now_local.hour < 12:
        return report_date - timedelta(days=1), "yesterday"
    return report_date, "today"


def build_project_report_text(project_name: str, report_date: date, counts: dict[str, object]) -> str:
    lines = [
        f"*{project_header(project_name, report_date, counts['resolved_month'])}*",
        f"Unresolved: {counts['post_fmr_unresolved']:,} | Waiting for customer: {counts['waiting_for_customer']:,}",
        f"FMR required: {int(counts['fmr_required']):,}",
    ]
    if counts.get("oldest_fmr_ticket_id") and counts.get("oldest_fmr_date"):
        lines.append(f"Oldest FMR: {counts['oldest_fmr_ticket_id']}, {counts['oldest_fmr_date']}")
    lines.append(f"Agentway reply needed: {counts['post_fmr_needs_reply']:,}")
    return "\n".join(lines)


def project_result(
    api_url: str,
    token: str,
    raw_project: str,
    report_date: date,
    resolved_total_date: date,
    raw_month: str,
    project_label: str = "",
    timezone_name: str = DEFAULT_TIMEZONE,
) -> dict[str, object]:
    project = resolve_project(api_url, token, raw_project)
    project_name = project_label or project["name"] or project["slug"] or project["id"]
    month_start, month_end, month_name = month_bounds(report_date, raw_month)
    day_start, day_end = day_bounds(report_date, timezone_name)
    open_tickets = list_tickets(api_url, token, project["id"], "open")
    closed_tickets = list_tickets(
        api_url,
        token,
        project["id"],
        "closed",
    )
    counts = compute_counts(open_tickets, closed_tickets, month_start, month_end)
    total_day_start, total_day_end = day_bounds(resolved_total_date, timezone_name)
    counts["resolved_total_day"] = count_resolved_in_window(closed_tickets, total_day_start, total_day_end)
    return {
        "project": project,
        "project_name": project_name,
        "month_start": month_start,
        "month_end": month_end,
        "month_name": month_name,
        "day_start": day_start,
        "day_end": day_end,
        "resolved_total_date": resolved_total_date.isoformat(),
        "resolved_total_day_start": total_day_start,
        "resolved_total_day_end": total_day_end,
        "report_date": report_date.isoformat(),
        "counts": counts,
        "text": build_project_report_text(project_name, report_date, counts),
    }


def combined_report_text(project_results: list[dict[str, object]], resolved_total_label: str) -> str:
    total_resolved = sum(int((row.get("counts") or {}).get("resolved_total_day", 0)) for row in project_results)
    blocks = [str(row["text"]) for row in project_results]
    total_line = f"*Total tickets resolved {resolved_total_label}: {total_resolved:,}*"
    return "\n\n".join([total_line, *blocks])


def slack_post(token: str, channel_id: str, text: str) -> dict[str, object]:
    body = urlencode(
        {
            "channel": channel_id,
            "text": text,
            "mrkdwn": "true",
            "unfurl_links": "false",
            "unfurl_media": "false",
        }
    ).encode("utf-8")
    request = Request(
        "https://slack.com/api/chat.postMessage",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        },
    )
    with urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(f"Slack post failed: {payload.get('error', 'unknown_error')}")
    return payload


def main() -> int:
    args = parse_args()
    api_url = normalize_api_url(args.api_url)
    token = load_agentway_token(api_url, args.token)
    report_date = parse_report_date(args.report_date)
    resolved_date, resolved_label = resolved_total_day(report_date, args.timezone, args.resolved_total_day)
    raw_projects = [part.strip() for part in args.projects.split(",") if part.strip()]

    if raw_projects:
        project_results = [
            project_result(
                api_url,
                token,
                raw_project,
                report_date,
                resolved_date,
                args.month,
                timezone_name=args.timezone,
            )
            for raw_project in raw_projects
        ]
        text = combined_report_text(project_results, resolved_label)
        result: dict[str, object] = {
            "ok": True,
            "projects": project_results,
            "report_date": report_date.isoformat(),
            "resolved_total_date": resolved_date.isoformat(),
            "resolved_total_label": resolved_label,
            "timezone": args.timezone,
            "total_resolved": sum(
                int((row.get("counts") or {}).get("resolved_total_day", 0)) for row in project_results
            ),
            "text": text,
        }
    else:
        project_row = project_result(
            api_url,
            token,
            args.project,
            report_date,
            resolved_date,
            args.month,
            project_label=args.project_label,
            timezone_name=args.timezone,
        )
        text = str(project_row["text"])
        result = {
            "ok": True,
            "project": project_row["project"],
            "report_date": report_date.isoformat(),
            "timezone": args.timezone,
            "month_start": project_row["month_start"],
            "month_end": project_row["month_end"],
            "day_start": project_row["day_start"],
            "day_end": project_row["day_end"],
            "counts": project_row["counts"],
            "text": text,
        }

    if args.post_slack:
        channel_id = args.channel_id or os.environ.get("SLACK_CHANNEL_ID", "")
        if not channel_id:
            raise RuntimeError("--channel-id or SLACK_CHANNEL_ID is required for --post-slack")
        current_project_raw = os.environ.get(PROJECT_ID_ENV) or args.project
        if args.post_owner_project and current_project_raw:
            current_project = resolve_project(api_url, token, current_project_raw)
            owner_project = resolve_project(api_url, token, args.post_owner_project)
            if current_project["id"] != owner_project["id"]:
                result["slack_message"] = {
                    "skipped": True,
                    "reason": "post_owner_project_mismatch",
                    "current_project": current_project,
                    "post_owner_project": owner_project,
                }
            else:
                slack_token = os.environ.get("SLACK_BOT_TOKEN", "")
                if not slack_token:
                    raise RuntimeError("SLACK_BOT_TOKEN is required for --post-slack")
                result["slack_message"] = slack_post(slack_token, channel_id, text)
        else:
            slack_token = os.environ.get("SLACK_BOT_TOKEN", "")
            if not slack_token:
                raise RuntimeError("SLACK_BOT_TOKEN is required for --post-slack")
            result["slack_message"] = slack_post(slack_token, channel_id, text)

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(text)
        if args.post_slack:
            slack_message = result.get("slack_message") or {}
            print()
            if slack_message.get("skipped"):
                print(f"Slack message skipped: {slack_message.get('reason', 'unknown')}")
            else:
                print(f"Slack message posted: {slack_message.get('ts', 'unknown')}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
