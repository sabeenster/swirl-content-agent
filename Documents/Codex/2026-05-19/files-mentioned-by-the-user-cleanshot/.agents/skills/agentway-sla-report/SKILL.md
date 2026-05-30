---
name: agentway-sla-report
description: Generate a compact Agentway customer-support SLA report for any Agentway project, including open tickets, month-to-date resolved tickets, first meaningful response required, post-FMR unresolved tickets, needs-Agentway-reply, and waiting-for-customer counts. Use when asked for SLA tracking, FMR reporting, needs-reply vs waiting-customer counts, or Slack-ready SLA reporting for projects such as Tipsy Elves, Big Moods, Future Kind, or any Agentway project.
---

# Agentway SLA Report

Use this skill to generate the compact Agentway ticket SLA report for Agentway
customer-support projects. It supports single-project blocks and the standard
combined SLA Slack report across Big Moods, Future Kind, KNKG, and Tipsy Elves.

## Run

From a machine logged into Agentway CLI:

```bash
python3 scripts/agentway_sla_report.py --project TIPSY
```

Other examples:

```bash
python3 scripts/agentway_sla_report.py --project BIG
python3 scripts/agentway_sla_report.py --project FUTURE
python3 scripts/agentway_sla_report.py --project "Future Kind"
```

For app.agentway automations, generate the report text and post it to the
requested Slack channel from the current task. The app.agentway automation task
itself posts as Otto. Use the project Slack credential provider if needed; do
not trigger another Otto task, Codex task, or automation just to post Slack. Do
not call the `slack_post()` helper manually with an Agentway API token.

Preferred app.agentway automation command:

```bash
agentway credentials exec "$AGENTWAY_PROJECT_ID" --provider slack -- \
  python3 .agents/skills/agentway-sla-report/scripts/agentway_sla_report.py \
    --projects BIG,FUTURE,KNKG,TIPSY \
    --report-date YYYY-MM-DD \
    --resolved-total-day yesterday-or-today \
    --post-slack \
    --channel-id C0123456789 \
    --post-owner-project BIG
```

This command injects `SLACK_BOT_TOKEN` for the script's `--post-slack` path,
which posts as the configured Otto Slack app user.
The `--post-owner-project BIG` guard prevents duplicate posts when multiple
project-scoped SLA automations run in the same schedule window.

For scheduled app.agentway automations, run this command exactly once. Do not
also run a separate report command, do not concatenate command output, and do
not manually construct a Slack message from stdout. The script posts the final
compact Slack message itself.

Scheduled morning SLA automations before noon must pass
`--resolved-total-day yesterday`. Scheduled late-afternoon/evening SLA
automations must pass `--resolved-total-day today`. Keep the FMR, oldest-FMR,
needs-reply, waiting-customer, and month-to-date logic unchanged.

For local/manual testing only, you can inject Slack credentials and provide the
channel:

```bash
agentway credentials exec TIPSY -p slack -- \
  python3 scripts/agentway_sla_report.py --projects BIG,FUTURE,KNKG,TIPSY --post-slack --channel-id C0123456789
```

To report a specific date:

```bash
python3 scripts/agentway_sla_report.py --project TIPSY --report-date 2026-05-18
```

## Definitions

The script resolves the project slug/name/UUID through Agentway, then queries:

```text
GET https://api.agentway.com/api/v1/tickets?statuses=open&sort=latest_updated&limit=10000&offset=0
X-Project-ID: <resolved project UUID>
```

Open-ticket SLA buckets:

- `First meaningful response required`: open tickets with no
  `last_outbound_message_at`.
  Include the oldest FMR ticket on the FMR line using the ticket's
  `first_message_at` date and `friendly_id`.
- `Unresolved after at least one Agentway reply`: open tickets with a
  `last_outbound_message_at`.
- `Needs Agentway reply`: post-FMR tickets with `waiting_since_at`.
- `Waiting for customer`: post-FMR tickets without `waiting_since_at`.

Resolved tickets:

- Query closed tickets for the needed month/day windows and count only tickets with
  `closed_reason == resolved`.
- Exclude Spam (`spamlike`), Resolved externally/imported (`imported`), merged,
  unresponsive, and all other non-`resolved` close reasons.

## Slack Format

The report intentionally stays compact:

```text
*Total tickets resolved yesterday: 61*

*:small_blue_diamond: Future Kind | Resolved this month: 206*
Unresolved: 95 | Waiting for customer: 90
FMR required: 20
Oldest FMR: FUTURE-12345, 2026-05-11
Agentway reply needed: 5
```

Start the combined report with `*Total tickets resolved yesterday: N*` for
morning runs before noon in the report timezone, and
`*Total tickets resolved today: N*` for afternoon/evening runs. Use exactly one
`:small_blue_diamond:` marker per brand/project header. Bold the total line and
each project header only. Keep the unresolved/waiting, FMR-required, oldest FMR
ticket/date, and Agentway-reply-needed lines plain text. Do not include Slack links, URLs,
clickable filter labels, extra icons, diagnostics, JSON, explanations, or
`:red_circle:` markers.
