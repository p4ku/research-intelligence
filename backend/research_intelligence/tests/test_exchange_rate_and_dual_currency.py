import importlib
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from research_intelligence.llm_providers.pricing import calculate_llm_cost_eur
from research_intelligence.models.audit import DailyExchangeRate, LLMUsageRecord
from research_intelligence.services.exchange_rate_service import get_usd_to_eur_rate


class ExchangeRateAndDualCurrencyTestCase(TestCase):
    def test_daily_exchange_rate_lookup_and_persistence(self):
        target_d = date(2025, 5, 12)
        DailyExchangeRate.objects.create(
            date=target_d,
            from_currency="USD",
            to_currency="EUR",
            rate=Decimal("0.950000"),
            source="ECB_TEST",
        )
        with patch("research_intelligence.services.exchange_rate_service._get_redis_client", return_value=None):
            rate = get_usd_to_eur_rate(target_date=target_d)
        self.assertEqual(rate, Decimal("0.950000"))

    def test_calculate_llm_cost_eur(self):
        usd, eur, rate = calculate_llm_cost_eur(
            "gemini-3.8-flash",
            tokens_in=1_000_000,
            tokens_out=1_000_000,
            exchange_rate=Decimal("0.900000"),
        )
        # 1M in = $0.75, 1M out = $3.75 -> Total USD = $4.50
        self.assertEqual(usd, Decimal("4.5000"))
        # EUR = 4.50 * 0.90 = 4.05
        self.assertEqual(eur, Decimal("4.050000"))
        self.assertEqual(rate, Decimal("0.900000"))

    def test_llm_usage_record_persists_both_currencies(self):
        record = LLMUsageRecord.record_usage(
            tokens_in=100_000,
            tokens_out=20_000,
            llm_model="google/gemini-3.8-flash",
            operation_type="extraction",
        )
        self.assertGreater(record.usd_cost, Decimal("0.0"))
        self.assertGreater(record.eur_cost, Decimal("0.0"))
        self.assertGreater(record.exchange_rate_applied, Decimal("0.0"))
        # EUR should equal USD * rate (within rounding)
        expected_eur = (record.usd_cost * record.exchange_rate_applied).quantize(Decimal("0.000001"))
        self.assertEqual(record.eur_cost, expected_eur)

    def test_backfill_eur_costs_migration_logic(self):
        from django.apps import apps

        migration_mod = importlib.import_module(
            "research_intelligence.migrations.0082_dailyexchangerate_extra_n_days_and_usage_fields"
        )
        backfill_eur_costs = migration_mod.backfill_eur_costs

        old_record = LLMUsageRecord.objects.create(
            operation_type="historical_test",
            llm_model="google/gemini-3.8-flash",
            tokens_in=1000,
            tokens_out=200,
            total_tokens=1200,
            usd_cost=Decimal("44.061600"),
            eur_cost=Decimal("0.000000"),
            exchange_rate_applied=Decimal("0.945000"),
        )

        backfill_eur_costs(apps, None)

        old_record.refresh_from_db()
        expected = (Decimal("44.061600") * Decimal("0.945000")).quantize(Decimal("0.000001"))
        self.assertEqual(old_record.eur_cost, expected)
        self.assertEqual(old_record.eur_cost, Decimal("41.638212"))
