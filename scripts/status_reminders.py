#!/usr/bin/env python3
"""Send duplicate-safe client emails for new public search activities.

The script is intentionally dry-run by default. Production cron must pass
``--send`` explicitly. Client-facing wording and links come from the public
status endpoint so reminder emails cannot drift from the status page.
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import sys
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Callable, Protocol
from urllib import request


PUBLIC_ACTIVITY_TYPES = (
    "candidate_added",
    "presentation_sent",
    "interview_scheduled",
    "client_meeting",
    "status_change",
)
CLAIM_TTL_MINUTES = 30


@dataclass(frozen=True)
class Activity:
    id: str
    search_number: str
    contact_name: str | None
    contact_email: str
    activity_type: str


@dataclass(frozen=True)
class Reminder:
    subject: str
    body: str


@dataclass
class Summary:
    found: int = 0
    previewed: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0


class ReminderStore(Protocol):
    def pending(self, limit: int, lookback_hours: int) -> list[Activity]: ...

    def claim(self, activity_id: str) -> str | None: ...

    def mark_sent(self, activity_id: str, claim_token: str) -> None: ...

    def mark_failed(self, activity_id: str, claim_token: str) -> None: ...


class PostgresReminderStore:
    def __init__(self, connection: Any):
        self.connection = connection

    def pending(self, limit: int, lookback_hours: int) -> list[Activity]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT sa.id::text, s.search_number, s.client_contact_name,
                       s.client_contact_email, sa.activity_type
                FROM search_activities sa
                JOIN searches s ON s.id = sa.search_id
                WHERE sa.activity_type = ANY(%s::text[])
                  AND s.client_contact_email IS NOT NULL
                  AND BTRIM(s.client_contact_email) <> ''
                  AND sa.created_at >= NOW() - make_interval(hours => %s)
                  AND (sa.activity_type <> 'status_change'
                       OR COALESCE(sa.metadata, '{}'::jsonb) ? 'to')
                  AND COALESCE(sa.metadata, '{}'::jsonb)
                        #>> '{client_reminder,sent_at}' IS NULL
                  AND (
                    COALESCE(sa.metadata, '{}'::jsonb)
                      #>> '{client_reminder,claimed_at}' IS NULL
                    OR (COALESCE(sa.metadata, '{}'::jsonb)
                          #>> '{client_reminder,claimed_at}')::timestamptz
                          < NOW() - make_interval(mins => %s)
                  )
                ORDER BY sa.created_at ASC, sa.id ASC
                LIMIT %s
                """,
                (list(PUBLIC_ACTIVITY_TYPES), lookback_hours, CLAIM_TTL_MINUTES, limit),
            )
            rows = cursor.fetchall()
        return [Activity(*row) for row in rows]

    def claim(self, activity_id: str) -> str | None:
        claim_token = str(uuid.uuid4())
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE search_activities
                SET metadata = jsonb_set(
                  COALESCE(metadata, '{}'::jsonb),
                  '{client_reminder}',
                  jsonb_build_object(
                    'claim_token', %s,
                    'claimed_at', NOW(),
                    'attempts', COALESCE(
                      (metadata #>> '{client_reminder,attempts}')::integer,
                      0
                    ) + 1
                  ),
                  true
                )
                WHERE id = %s
                  AND COALESCE(metadata, '{}'::jsonb)
                        #>> '{client_reminder,sent_at}' IS NULL
                  AND (
                    COALESCE(metadata, '{}'::jsonb)
                      #>> '{client_reminder,claimed_at}' IS NULL
                    OR (COALESCE(metadata, '{}'::jsonb)
                          #>> '{client_reminder,claimed_at}')::timestamptz
                          < NOW() - make_interval(mins => %s)
                  )
                RETURNING id
                """,
                (claim_token, activity_id, CLAIM_TTL_MINUTES),
            )
            claimed = cursor.fetchone() is not None
        self.connection.commit()
        return claim_token if claimed else None

    def mark_sent(self, activity_id: str, claim_token: str) -> None:
        self._finish(activity_id, claim_token, sent=True)

    def mark_failed(self, activity_id: str, claim_token: str) -> None:
        self._finish(activity_id, claim_token, sent=False)

    def _finish(self, activity_id: str, claim_token: str, *, sent: bool) -> None:
        timestamp_key = "sent_at" if sent else "last_failed_at"
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"""
                UPDATE search_activities
                SET metadata = jsonb_set(
                  COALESCE(metadata, '{{}}'::jsonb),
                  '{{client_reminder}}',
                  (
                    COALESCE(metadata #> '{{client_reminder}}', '{{}}'::jsonb)
                    || jsonb_build_object('{timestamp_key}', NOW())
                  ) - 'claim_token' - 'claimed_at',
                  true
                )
                WHERE id = %s
                  AND metadata #>> '{{client_reminder,claim_token}}' = %s
                """,
                (activity_id, claim_token),
            )
        self.connection.commit()


def fetch_status(api_url: str, activity: Activity, timeout: float = 10.0) -> dict[str, Any]:
    payload = json.dumps(
        {
            "search_number": activity.search_number,
            "contact_email": activity.contact_email,
        }
    ).encode("utf-8")
    req = request.Request(
        f"{api_url.rstrip('/')}/api/v1/searches/status",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with request.urlopen(req, timeout=timeout) as response:
        parsed = json.load(response)
    status = parsed.get("data")
    if not isinstance(status, dict):
        raise ValueError("Status API returned an invalid response")
    return status


def build_reminder(activity: Activity, status: dict[str, Any]) -> Reminder:
    status_url = status.get("status_url")
    if not isinstance(status_url, str) or not status_url.startswith(("https://", "http://")):
        raise ValueError("Status API response is missing its canonical status_url")

    phase_label = status.get("phase_label") or "your current phase"
    activity_labels = {
        item.get("type"): item.get("singular")
        for item in status.get("activity_labels", [])
        if isinstance(item, dict)
    }
    activity_label = activity_labels.get(activity.activity_type) or "search update"

    if activity.activity_type == "status_change":
        subject = f"Your Knock search moved to {phase_label}"
        lead = f"Your search has moved to {phase_label}."
    elif activity.activity_type == "candidate_added":
        subject = "A new candidate entered your Knock pipeline"
        lead = "A new candidate has been added to your search pipeline."
    elif activity.activity_type == "presentation_sent":
        subject = "A candidate was presented for your Knock search"
        lead = "A candidate has been presented to your search committee."
    elif activity.activity_type == "interview_scheduled":
        subject = "A committee interview was scheduled"
        lead = "A committee interview has been scheduled for your search."
    elif activity.activity_type == "client_meeting":
        subject = "A client meeting was added to your Knock search"
        lead = "A client meeting has been added to your search timeline."
    else:
        raise ValueError(f"Unsupported public activity type: {activity.activity_type}")

    greeting = (
        f"Hi {activity.contact_name.strip()},"
        if activity.contact_name and activity.contact_name.strip()
        else "Hello,"
    )
    lines = [greeting, "", lead]

    explainer = status.get("phase_explainer")
    if isinstance(explainer, str) and explainer.strip():
        lines.extend(["", f"Right now: {explainer.strip()}"])

    progress = status.get("progress_percent")
    completed = status.get("phases_completed")
    total = status.get("phase_total")
    if isinstance(progress, int):
        progress_line = f"Progress: {progress}%"
        if isinstance(completed, int) and isinstance(total, int):
            progress_line += f" ({completed} of {total} phases complete)"
        lines.extend(["", progress_line + "."])

    next_label = status.get("next_milestone_label")
    if isinstance(next_label, str) and next_label.strip():
        lines.append(f"Next milestone: {next_label.strip()}.")

    lines.extend(
        [
            "",
            f"See this {activity_label} and the latest search details:",
            status_url,
            "",
            f"Reference: {activity.search_number}",
            "",
            "Questions? Reply to this email and I’ll help.",
            "",
            "Janet",
            "Knock Executive Search",
        ]
    )
    return Reminder(subject=subject, body="\n".join(lines))


def send_reminder(
    activity: Activity,
    reminder: Reminder,
    *,
    smtp_host: str,
    smtp_port: int,
    from_email: str,
    from_name: str,
    timeout: float = 10.0,
) -> None:
    message = EmailMessage()
    message["Subject"] = reminder.subject
    message["From"] = f"{from_name} <{from_email}>"
    message["To"] = activity.contact_email
    message["Reply-To"] = from_email
    message["Message-ID"] = f"<knock-reminder-{activity.id}@askknock.com>"
    message["Auto-Submitted"] = "auto-generated"
    message["X-Auto-Response-Suppress"] = "All"
    message.set_content(reminder.body)

    with smtplib.SMTP(smtp_host, smtp_port, timeout=timeout) as smtp:
        smtp.send_message(message)


def process_reminders(
    store: ReminderStore,
    status_loader: Callable[[Activity], dict[str, Any]],
    deliver: Callable[[Activity, Reminder], None],
    *,
    limit: int,
    lookback_hours: int,
    dry_run: bool,
) -> Summary:
    activities = store.pending(limit, lookback_hours)
    summary = Summary(found=len(activities))

    for activity in activities:
        claim_token: str | None = None
        try:
            if not dry_run:
                claim_token = store.claim(activity.id)
                if not claim_token:
                    summary.skipped += 1
                    continue

            reminder = build_reminder(activity, status_loader(activity))
            if dry_run:
                summary.previewed += 1
                print(
                    f"DRY RUN activity={activity.id} search={activity.search_number} "
                    f"type={activity.activity_type} subject={reminder.subject!r}"
                )
                continue

            deliver(activity, reminder)
            store.mark_sent(activity.id, claim_token)
            summary.sent += 1
            print(
                f"SENT activity={activity.id} search={activity.search_number} "
                f"type={activity.activity_type}"
            )
        except Exception as error:
            summary.failed += 1
            if claim_token:
                try:
                    store.mark_failed(activity.id, claim_token)
                except Exception as release_error:
                    print(
                        f"CLAIM RELEASE FAILED activity={activity.id} "
                        f"error={type(release_error).__name__}",
                        file=sys.stderr,
                    )
            print(
                f"FAILED activity={activity.id} search={activity.search_number} "
                f"type={activity.activity_type} error={type(error).__name__}",
                file=sys.stderr,
            )

    return summary


def bounded_int(maximum: int) -> Callable[[str], int]:
    def parse(value: str) -> int:
        parsed = int(value)
        if not 1 <= parsed <= maximum:
            raise argparse.ArgumentTypeError(f"must be between 1 and {maximum}")
        return parsed

    return parse


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--send",
        action="store_true",
        help="Send email; otherwise only preview eligible rows",
    )
    parser.add_argument(
        "--limit",
        type=bounded_int(100),
        default=20,
        help="Maximum activities to process, capped at 100 (default: 20)",
    )
    parser.add_argument(
        "--lookback-hours",
        type=bounded_int(168),
        default=24,
        help="Ignore older activities to prevent an accidental historical backfill (default: 24)",
    )
    args = parser.parse_args()

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        parser.error("DATABASE_URL is required")

    try:
        import psycopg2
    except ImportError:
        print("ERROR: install psycopg2-binary", file=sys.stderr)
        return 2

    connection = psycopg2.connect(database_url)
    store = PostgresReminderStore(connection)
    api_url = os.getenv("API_URL", "http://127.0.0.1:4000")
    smtp_host = os.getenv("SMTP_HOST", "127.0.0.1")
    smtp_port = int(os.getenv("SMTP_PORT", "25"))
    smtp_timeout = float(os.getenv("SMTP_TIMEOUT_SECONDS", "10"))
    api_timeout = float(os.getenv("STATUS_REMINDER_API_TIMEOUT_SECONDS", "10"))
    from_email = os.getenv("FROM_EMAIL", "janet@askknock.com")
    from_name = os.getenv("FROM_NAME", "Janet at Knock")

    try:
        summary = process_reminders(
            store,
            lambda activity: fetch_status(api_url, activity, api_timeout),
            lambda activity, reminder: send_reminder(
                activity,
                reminder,
                smtp_host=smtp_host,
                smtp_port=smtp_port,
                from_email=from_email,
                from_name=from_name,
                timeout=smtp_timeout,
            ),
            limit=args.limit,
            lookback_hours=args.lookback_hours,
            dry_run=not args.send,
        )
    finally:
        connection.close()

    mode = "DRY RUN" if not args.send else "SEND"
    print(
        f"{mode} SUMMARY found={summary.found} previewed={summary.previewed} "
        f"sent={summary.sent} skipped={summary.skipped} failed={summary.failed}"
    )
    return 1 if summary.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
