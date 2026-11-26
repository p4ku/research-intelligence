from decimal import Decimal
from django.test import TestCase
from django.contrib.auth import get_user_model

from research_intelligence.models.workspace import Workspace, _current_utc_year_month
from research_intelligence.tasks.auxiliary.quota_reset import reset_monthly_workspace_quotas_task

User = get_user_model()


class MonthlyQuotaAutoResetTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="quota_reset_tester", password="pw")

    def test_is_quota_exceeded_resets_counters_on_month_rollover(self):
        ws = Workspace.objects.create(
            name="Rollover Lab",
            monthly_usd_limit=Decimal("100.00"),
            usd_spent_this_month=Decimal("120.5000"),
            monthly_token_limit=100_000,
            tokens_in_consumed_this_month=80_000,
            tokens_out_consumed_this_month=40_000,
            tokens_consumed_this_month=120_000,
            quota_reset_month="2026-10",  # Previous month
        )

        exceeded, reason = ws.is_quota_exceeded()
        self.assertFalse(exceeded)
        self.assertIsNone(reason)

        ws.refresh_from_db()
        self.assertEqual(ws.quota_reset_month, _current_utc_year_month())
        self.assertEqual(ws.tokens_in_consumed_this_month, 0)
        self.assertEqual(ws.tokens_out_consumed_this_month, 0)
        self.assertEqual(ws.tokens_consumed_this_month, 0)
        self.assertEqual(ws.usd_spent_this_month, Decimal("0.0000"))

    def test_record_token_usage_resets_before_incrementing_new_month(self):
        ws = Workspace.objects.create(
            name="Usage Rollover Lab",
            usd_spent_this_month=Decimal("500.0000"),
            tokens_in_consumed_this_month=500_000,
            tokens_out_consumed_this_month=100_000,
            tokens_consumed_this_month=600_000,
            quota_reset_month="2026-09",
        )

        ws.record_token_usage(tokens_in=1_000, tokens_out=500, operation_type="extraction")
        ws.refresh_from_db()

        self.assertEqual(ws.quota_reset_month, _current_utc_year_month())
        self.assertEqual(ws.tokens_in_consumed_this_month, 1_000)
        self.assertEqual(ws.tokens_out_consumed_this_month, 500)
        self.assertEqual(ws.tokens_consumed_this_month, 1_500)
        self.assertGreater(ws.usd_spent_this_month, Decimal("0.0000"))
        self.assertLess(ws.usd_spent_this_month, Decimal("1.0000"))

    def test_celery_beat_reset_task_only_resets_stale_workspaces(self):
        current_ym = _current_utc_year_month()
        ws_stale = Workspace.objects.create(
            name="Stale Month WS",
            usd_spent_this_month=Decimal("42.0000"),
            tokens_consumed_this_month=10_000,
            quota_reset_month="2026-08",
        )
        ws_current = Workspace.objects.create(
            name="Current Month WS",
            usd_spent_this_month=Decimal("15.0000"),
            tokens_consumed_this_month=5_000,
            quota_reset_month=current_ym,
        )

        result = reset_monthly_workspace_quotas_task()
        self.assertEqual(result["reset_count"], 1)

        ws_stale.refresh_from_db()
        ws_current.refresh_from_db()

        self.assertEqual(ws_stale.usd_spent_this_month, Decimal("0.0000"))
        self.assertEqual(ws_stale.tokens_consumed_this_month, 0)
        self.assertEqual(ws_stale.quota_reset_month, current_ym)

        # Current month workspace must remain untouched
        self.assertEqual(ws_current.usd_spent_this_month, Decimal("15.0000"))
        self.assertEqual(ws_current.tokens_consumed_this_month, 5_000)
