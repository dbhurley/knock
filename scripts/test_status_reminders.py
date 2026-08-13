#!/usr/bin/env python3

import importlib.util
import io
import pathlib
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch


MODULE_PATH = pathlib.Path(__file__).with_name("status_reminders.py")
SPEC = importlib.util.spec_from_file_location("status_reminders", MODULE_PATH)
assert SPEC and SPEC.loader
status_reminders = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = status_reminders
SPEC.loader.exec_module(status_reminders)

Activity = status_reminders.Activity


def canonical_status(**overrides):
    value = {
        "status_url": "https://askknock.com/status?ref=KNK-TEST-001",
        "phase_label": "Sourcing candidates",
        "phase_explainer": "We are actively researching candidates against your school profile.",
        "progress_percent": 36,
        "phases_completed": 2,
        "phase_total": 8,
        "next_milestone_label": "Screening and outreach",
        "activity_labels": [
            {"type": "candidate_added", "singular": "candidate sourced"},
            {"type": "presentation_sent", "singular": "candidate presented"},
            {"type": "interview_scheduled", "singular": "committee interview"},
            {"type": "client_meeting", "singular": "client meeting"},
            {"type": "status_change", "singular": "phase transition"},
        ],
    }
    value.update(overrides)
    return value


class FakeStore:
    def __init__(self, activities, unclaimable=(), fail_release=False):
        self.activities = activities
        self.unclaimable = set(unclaimable)
        self.claimed = []
        self.sent = []
        self.failed = []
        self.pending_args = None
        self.fail_release = fail_release

    def pending(self, limit, lookback_hours):
        self.pending_args = (limit, lookback_hours)
        return self.activities[:limit]

    def claim(self, activity_id):
        self.claimed.append(activity_id)
        return None if activity_id in self.unclaimable else f"claim-{activity_id}"

    def mark_sent(self, activity_id, claim_token):
        self.sent.append((activity_id, claim_token))

    def mark_failed(self, activity_id, claim_token):
        if self.fail_release:
            raise RuntimeError("synthetic release failure")
        self.failed.append((activity_id, claim_token))


class StatusReminderTests(unittest.TestCase):
    def activity(self, activity_type="status_change", identifier="activity-1"):
        return Activity(
            id=identifier,
            search_number="KNK-TEST-001",
            contact_name="Alex",
            contact_email="alex@example.test",
            activity_type=activity_type,
        )

    def test_each_public_activity_has_specific_copy_and_exact_canonical_link(self):
        expected_subjects = {
            "status_change": "Your Knock search moved to Sourcing candidates",
            "candidate_added": "A new candidate entered your Knock pipeline",
            "presentation_sent": "A candidate was presented for your Knock search",
            "interview_scheduled": "A committee interview was scheduled",
            "client_meeting": "A client meeting was added to your Knock search",
        }
        for activity_type, subject in expected_subjects.items():
            with self.subTest(activity_type=activity_type):
                reminder = status_reminders.build_reminder(
                    self.activity(activity_type), canonical_status()
                )
                self.assertEqual(reminder.subject, subject)
                self.assertIn("https://askknock.com/status?ref=KNK-TEST-001", reminder.body)
                self.assertIn("Progress: 36% (2 of 8 phases complete).", reminder.body)
                self.assertIn("Next milestone: Screening and outreach.", reminder.body)

    def test_copy_never_uses_activity_description_or_candidate_identity(self):
        reminder = status_reminders.build_reminder(
            self.activity("presentation_sent"), canonical_status()
        )
        self.assertNotIn("candidate name", reminder.body.lower())
        self.assertNotIn("internal", reminder.body.lower())
        self.assertIn("candidate presented", reminder.body)

    def test_dry_run_does_not_claim_or_deliver(self):
        activity = self.activity()
        store = FakeStore([activity])
        delivered = []
        with redirect_stdout(io.StringIO()):
            summary = status_reminders.process_reminders(
                store,
                lambda _activity: canonical_status(),
                lambda item, reminder: delivered.append((item, reminder)),
                limit=5,
                lookback_hours=12,
                dry_run=True,
            )
        self.assertEqual(store.pending_args, (5, 12))
        self.assertEqual(store.claimed, [])
        self.assertEqual(delivered, [])
        self.assertEqual(summary.previewed, 1)

    def test_unavailable_claim_is_skipped_without_loading_or_sending(self):
        activity = self.activity()
        store = FakeStore([activity], unclaimable=[activity.id])
        loaded = []
        delivered = []
        summary = status_reminders.process_reminders(
            store,
            lambda item: loaded.append(item) or canonical_status(),
            lambda item, reminder: delivered.append((item, reminder)),
            limit=20,
            lookback_hours=24,
            dry_run=False,
        )
        self.assertEqual(loaded, [])
        self.assertEqual(delivered, [])
        self.assertEqual(summary.skipped, 1)

    def test_delivery_failure_releases_claim_and_does_not_block_next_activity(self):
        first = self.activity("candidate_added", "activity-1")
        second = self.activity("interview_scheduled", "activity-2")
        store = FakeStore([first, second])
        delivered = []

        def deliver(activity, reminder):
            delivered.append((activity.id, reminder.subject))
            if activity.id == first.id:
                raise OSError("synthetic SMTP failure")

        summary = status_reminders.process_reminders(
            store,
            lambda _activity: canonical_status(),
            deliver,
            limit=20,
            lookback_hours=24,
            dry_run=False,
        )
        self.assertEqual(store.failed, [(first.id, "claim-activity-1")])
        self.assertEqual(store.sent, [(second.id, "claim-activity-2")])
        self.assertEqual(summary.failed, 1)
        self.assertEqual(summary.sent, 1)
        self.assertEqual(len(delivered), 2)

    def test_missing_canonical_url_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "canonical status_url"):
            status_reminders.build_reminder(
                self.activity(), canonical_status(status_url=None)
            )

    def test_claim_release_failure_does_not_stop_later_deliveries(self):
        first = self.activity("candidate_added", "activity-1")
        second = self.activity("client_meeting", "activity-2")
        store = FakeStore([first, second], fail_release=True)

        def deliver(activity, _reminder):
            if activity.id == first.id:
                raise OSError("synthetic SMTP failure")

        summary = status_reminders.process_reminders(
            store,
            lambda _activity: canonical_status(),
            deliver,
            limit=20,
            lookback_hours=24,
            dry_run=False,
        )
        self.assertEqual(summary.failed, 1)
        self.assertEqual(summary.sent, 1)
        self.assertEqual(store.sent, [(second.id, "claim-activity-2")])

    def test_send_uses_stable_transactional_headers(self):
        activity = self.activity("candidate_added")
        reminder = status_reminders.build_reminder(activity, canonical_status())
        sent_messages = []

        class FakeSmtp:
            def __init__(self, host, port, timeout):
                self.settings = (host, port, timeout)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def send_message(self, message):
                sent_messages.append(message)

        with patch.object(status_reminders.smtplib, "SMTP", FakeSmtp):
            status_reminders.send_reminder(
                activity,
                reminder,
                smtp_host="127.0.0.1",
                smtp_port=25,
                from_email="janet@askknock.com",
                from_name="Janet at Knock",
            )

        self.assertEqual(len(sent_messages), 1)
        message = sent_messages[0]
        self.assertEqual(
            message["Message-ID"],
            "<knock-reminder-activity-1@askknock.com>",
        )
        self.assertEqual(message["Auto-Submitted"], "auto-generated")
        self.assertEqual(message["X-Auto-Response-Suppress"], "All")

    def test_cli_integer_bounds_limit_historical_backfills(self):
        parse_limit = status_reminders.bounded_int(100)
        parse_lookback = status_reminders.bounded_int(168)
        self.assertEqual(parse_limit("100"), 100)
        self.assertEqual(parse_lookback("1"), 1)
        with self.assertRaises(Exception):
            parse_limit("101")
        with self.assertRaises(Exception):
            parse_lookback("169")


if __name__ == "__main__":
    unittest.main()
