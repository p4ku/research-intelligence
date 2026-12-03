import uuid
from decimal import Decimal
from django.test import TestCase
from django.contrib.auth import get_user_model
from django.db.models import Sum

from research_intelligence.models import (
    Workspace,
    WorkspaceMember,
    PipelineRun,
    ComponentRun,
    LLMUsageRecord,
)

User = get_user_model()


class LLMUsageRecordPersistenceTestCase(TestCase):
    """
    Unit tests verifying that LLMUsageRecord acts as a persistent global ledger:
    1. Hook integration: Workspace.record_token_usage creates an immutable LLMUsageRecord.
    2. Deletion resilience: Deleting a Workspace retains LLMUsageRecord with snapshot metadata intact.
    3. Global aggregation: Querying LLMUsageRecord aggregates platform-wide tokens and costs accurately.
    """

    def setUp(self):
        self.user = User.objects.create_user(username="ledger_tester", email="ledger@example.com", password="password123")
        self.workspace = Workspace.objects.create(
            name="Persistent Billing Lab",
            screening_llm_model="google/gemini-3.8-flash"
        )
        WorkspaceMember.objects.create(workspace=self.workspace, user=self.user, role="admin")

        self.pipeline_run = PipelineRun.objects.create(
            workspace=self.workspace,
            triggered_by=self.user,
            status="running"
        )

    def test_record_token_usage_hooks_into_llm_usage_record(self):
        """Workspace.record_token_usage automatically generates an LLMUsageRecord with denormalized snapshots."""
        initial_count = LLMUsageRecord.objects.count()

        cost = self.workspace.record_token_usage(
            tokens_in=1000,
            tokens_out=250,
            model_name="google/gemini-3.8-flash",
            operation_type="abstract_screening",
            user=self.user,
            pipeline_run_id=str(self.pipeline_run.id),
            component_run_id="comp-test-123"
        )

        self.assertEqual(LLMUsageRecord.objects.count(), initial_count + 1)
        record = LLMUsageRecord.objects.latest('timestamp')

        self.assertEqual(record.workspace_id, self.workspace.id)
        self.assertEqual(record.workspace_name_snapshot, "Persistent Billing Lab")
        self.assertEqual(record.workspace_id_snapshot, str(self.workspace.id))
        self.assertEqual(record.user_username_snapshot, "ledger_tester")
        self.assertEqual(record.operation_type, "abstract_screening")
        self.assertEqual(record.tokens_in, 1000)
        self.assertEqual(record.tokens_out, 250)
        self.assertEqual(record.total_tokens, 1250)
        self.assertGreater(record.usd_cost, Decimal('0.0000'))
        self.assertEqual(record.pipeline_run_id, str(self.pipeline_run.id))
        self.assertEqual(record.component_run_id, "comp-test-123")

    def test_llm_usage_record_survives_workspace_deletion(self):
        """When a Workspace is deleted, LLMUsageRecords are preserved with workspace=None and historical snapshots intact."""
        ws_id_str = str(self.workspace.id)
        ws_name_str = self.workspace.name

        self.workspace.record_token_usage(
            tokens_in=5000,
            tokens_out=1500,
            model_name="google/gemini-3.8-flash",
            operation_type="full_text_screening",
            user=self.user,
            pipeline_run_id=str(self.pipeline_run.id)
        )

        record_id = LLMUsageRecord.objects.latest('timestamp').id

        # Delete the workspace
        self.workspace.delete()

        # Verify the record still exists in the database!
        preserved_record = LLMUsageRecord.objects.get(id=record_id)
        self.assertIsNone(preserved_record.workspace)
        self.assertEqual(preserved_record.workspace_name_snapshot, ws_name_str)
        self.assertEqual(preserved_record.workspace_id_snapshot, ws_id_str)
        self.assertEqual(preserved_record.total_tokens, 6500)
        self.assertEqual(preserved_record.operation_type, "full_text_screening")

    def test_global_platform_aggregation_across_multiple_workspaces(self):
        """Verify that platform-wide totals aggregate accurately even when some workspaces are deleted."""
        ws2 = Workspace.objects.create(name="Ephemeral Lab", screening_llm_model="google/gemini-3.8-flash")

        # Record usage on WS1
        self.workspace.record_token_usage(1000, 200, operation_type="abstract_screening")
        # Record usage on WS2
        ws2.record_token_usage(2000, 400, operation_type="chat")

        # Delete WS2
        ws2.delete()

        # Global aggregate
        totals = LLMUsageRecord.objects.aggregate(
            total_tok=Sum('total_tokens'),
            total_cost=Sum('usd_cost')
        )

        self.assertEqual(totals['total_tok'], 3600)  # 1200 + 2400
        self.assertGreater(totals['total_cost'], Decimal('0.0000'))

    def test_narrative_report_llm_records_tokens_and_cost(self):
        """Verify custom narrative_report_prompt LLM call records tokens & USD cost to PipelineRun, ComponentRun, Workspace, and LLMUsageRecord."""
        from unittest.mock import patch, MagicMock
        from research_intelligence.models import Paper, PaperMetric, ComponentRun
        from research_intelligence.tasks.step_7_reporting.node import ReportingNode

        self.workspace.narrative_report_prompt = "Summarize these papers: {papers}"
        self.workspace.save(update_fields=['narrative_report_prompt'])

        paper = Paper.objects.create(
            workspace=self.workspace,
            title="Quantum Error Correction Breakthrough",
            hash_id="hash-narrative-1",
            abstract="Abstract text",
        )
        PaperMetric.objects.create(
            workspace=self.workspace,
            paper=paper,
            pipeline_run=self.pipeline_run,
            screening_status="accepted",
            signal_score=9.5,
        )
        comp_run = ComponentRun.objects.create(
            pipeline_run=self.pipeline_run,
            step_type="reporting",
            component_name="narrative_reporting",
            status="pending",
        )

        mock_provider = MagicMock()
        mock_provider.generate.return_value = (
            "# Custom Executive Briefing",
            {"prompt_tokens": 1200, "candidates_tokens": 300, "total_tokens": 1500},
        )
        with patch("research_intelligence.llm_providers.get_llm_provider", return_value=mock_provider), \
             patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick"):
            ReportingNode().execute(self.pipeline_run, comp_run)

        self.pipeline_run.refresh_from_db()
        self.workspace.refresh_from_db()
        comp_run.refresh_from_db()

        self.assertEqual(self.pipeline_run.tokens_in, 1200)
        self.assertEqual(self.pipeline_run.tokens_out, 300)
        self.assertEqual(self.pipeline_run.tokens_consumed, 1500)
        self.assertGreater(self.pipeline_run.usd_cost, Decimal('0.0000'))
        self.assertEqual(comp_run.metrics["tokens_consumed"], 1500)
        self.assertGreater(comp_run.metrics["usd_cost"], 0.0)
        self.assertEqual(self.workspace.tokens_consumed_this_month, 1500)
        self.assertGreater(self.workspace.usd_spent_this_month, Decimal('0.0000'))

        rec = LLMUsageRecord.objects.filter(operation_type="reporting", pipeline_run_id=str(self.pipeline_run.id)).first()
        self.assertIsNotNone(rec)
        self.assertEqual(rec.total_tokens, 1500)
        self.assertGreater(rec.usd_cost, Decimal('0.0000'))

    def test_gemini_ocr_job_records_tokens_and_cost(self):
        """Verify Gemini OCR conversion records tokens & USD cost to PipelineRun, ComponentRun, Workspace, and LLMUsageRecord."""
        from unittest.mock import patch
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage
        from research_intelligence.models import Paper, PaperMetric, ComponentRun
        from research_intelligence.tasks.step_3_ocr.convert import execute_ocr_job

        self.workspace.ocr_provider = "gemini"
        self.workspace.save(update_fields=['ocr_provider'])

        pdf_path = f"workspaces/{self.workspace.id}/runs/{self.pipeline_run.id}/documents/hash-ocr-1/original.pdf"
        if default_storage.exists(pdf_path):
            default_storage.delete(pdf_path)
        default_storage.save(pdf_path, ContentFile(b"%PDF-1.4\n%fake pdf\n"))

        paper = Paper.objects.create(
            workspace=self.workspace,
            title="OCR Paper",
            hash_id="hash-ocr-1",
            original_pdf_path=pdf_path,
        )
        PaperMetric.objects.create(
            workspace=self.workspace,
            paper=paper,
            pipeline_run=self.pipeline_run,
            screening_status="abstract_passed",
        )
        comp_run = ComponentRun.objects.create(
            pipeline_run=self.pipeline_run,
            step_type="ocr",
            component_name="layout_ocr",
            status="pending",
        )

        with patch(
            "research_intelligence.ocr_providers.gemini_provider.GoogleAgentAPIProvider.generate",
            return_value=("# OCR Markdown", {"prompt_tokens": 2000, "candidates_tokens": 500, "total_tokens": 2500}),
        ), patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick"):
            ok = execute_ocr_job(str(comp_run.id), max_workers=1)

        self.assertTrue(ok)
        self.pipeline_run.refresh_from_db()
        self.workspace.refresh_from_db()
        comp_run.refresh_from_db()

        self.assertEqual(self.pipeline_run.tokens_in, 2000)
        self.assertEqual(self.pipeline_run.tokens_out, 500)
        self.assertEqual(self.pipeline_run.tokens_consumed, 2500)
        self.assertGreater(self.pipeline_run.usd_cost, Decimal('0.0000'))
        self.assertEqual(comp_run.metrics["tokens_consumed"], 2500)
        self.assertGreater(comp_run.metrics["usd_cost"], 0.0)
        self.assertEqual(self.workspace.tokens_consumed_this_month, 2500)

        rec = LLMUsageRecord.objects.filter(pipeline_run_id=str(self.pipeline_run.id)).first()
        self.assertIsNotNone(rec)
        self.assertEqual(rec.total_tokens, 2500)
        self.assertEqual(rec.context_metadata.get("stage"), "ocr")

    def test_reporting_and_ocr_apply_cached_token_discount(self):
        """Verify cached_tokens from provider usage is propagated and discounted at 90% in reporting and OCR."""
        from unittest.mock import patch, MagicMock
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage
        from research_intelligence.models import Paper, PaperMetric, ComponentRun
        from research_intelligence.tasks.step_7_reporting.node import ReportingNode
        from research_intelligence.tasks.step_3_ocr.convert import execute_ocr_job

        self.workspace.narrative_report_prompt = "Summarize these papers: {papers}"
        self.workspace.screening_llm_model = "google/gemini-3.8-flash"
        self.workspace.ocr_provider = "gemini"
        self.workspace.save(update_fields=['narrative_report_prompt', 'screening_llm_model', 'ocr_provider'])

        rep_paper = Paper.objects.create(
            workspace=self.workspace,
            title="Cached Reporting Paper",
            hash_id="hash-rep-cached",
            abstract="Abstract text",
        )
        PaperMetric.objects.create(
            workspace=self.workspace,
            paper=rep_paper,
            pipeline_run=self.pipeline_run,
            screening_status="accepted",
            signal_score=9.5,
        )

        comp_rep = ComponentRun.objects.create(
            pipeline_run=self.pipeline_run,
            step_type="reporting",
            component_name="narrative_reporting",
            status="pending",
        )
        mock_provider = MagicMock()
        mock_provider.generate.return_value = (
            "# Cached Briefing",
            {"prompt_tokens": 1_000_000, "candidates_tokens": 0, "cached_tokens": 800_000, "total_tokens": 1_000_000},
        )
        with patch("research_intelligence.llm_providers.get_llm_provider", return_value=mock_provider), \
             patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick"):
            ReportingNode().execute(self.pipeline_run, comp_rep)

        rep_rec = LLMUsageRecord.objects.filter(operation_type="reporting", pipeline_run_id=str(self.pipeline_run.id)).first()
        self.assertIsNotNone(rep_rec)
        self.assertEqual(rep_rec.tokens_cached, 800_000)
        # 200k uncached * $0.75/1M ($0.15) + 800k cached * $0.075/1M ($0.06) = $0.2100
        self.assertEqual(rep_rec.usd_cost, Decimal('0.2100'))

        pdf_path = f"workspaces/{self.workspace.id}/runs/{self.pipeline_run.id}/documents/hash-ocr-cached/original.pdf"
        if default_storage.exists(pdf_path):
            default_storage.delete(pdf_path)
        default_storage.save(pdf_path, ContentFile(b"%PDF-1.4\n%fake pdf\n"))
        paper = Paper.objects.create(
            workspace=self.workspace,
            title="OCR Cached Paper",
            hash_id="hash-ocr-cached",
            original_pdf_path=pdf_path,
        )
        PaperMetric.objects.create(
            workspace=self.workspace,
            paper=paper,
            pipeline_run=self.pipeline_run,
            screening_status="abstract_passed",
        )
        comp_ocr = ComponentRun.objects.create(
            pipeline_run=self.pipeline_run,
            step_type="ocr",
            component_name="layout_ocr",
            status="pending",
        )
        with patch(
            "research_intelligence.ocr_providers.gemini_provider.GoogleAgentAPIProvider.generate",
            return_value=("# OCR Cached", {"prompt_tokens": 1_000_000, "candidates_tokens": 0, "cached_tokens": 900_000, "total_tokens": 1_000_000}),
        ), patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick"):
            ok = execute_ocr_job(str(comp_ocr.id), max_workers=1)

        self.assertTrue(ok)
        ocr_rec = LLMUsageRecord.objects.filter(operation_type="other", pipeline_run_id=str(self.pipeline_run.id)).first()
        self.assertIsNotNone(ocr_rec)
        self.assertEqual(ocr_rec.tokens_cached, 900_000)
        # 100k uncached * $0.75/1M ($0.075) + 900k cached * $0.075/1M ($0.0675) = $0.1425
        self.assertEqual(ocr_rec.usd_cost, Decimal('0.1425'))
        self.assertEqual(ocr_rec.context_metadata.get("stage"), "ocr")

    def test_admin_changelist_displays_tokens_cached_safely_with_historical_records(self):
        """Verify LLMUsageRecordAdmin changelist renders cached tokens alongside historical (0) records."""
        from types import SimpleNamespace
        from django.contrib.auth import get_user_model
        from django.test import Client
        from research_intelligence.admin import LLMUsageRecordAdmin
        from django.contrib.admin.sites import AdminSite

        UserModel = get_user_model()
        superuser = UserModel.objects.create_superuser("admin_cache_test", "admin@example.com", "pass1234!")
        LLMUsageRecord.record_usage(tokens_in=1000, tokens_out=200, workspace=self.workspace)
        LLMUsageRecord.record_usage(tokens_in=5000, tokens_out=500, tokens_cached=4000, workspace=self.workspace)

        # Verify formatter handles None gracefully (e.g., if a record lacks the value)
        admin_inst = LLMUsageRecordAdmin(LLMUsageRecord, AdminSite())
        self.assertIn("0", admin_inst.tokens_cached_fmt(SimpleNamespace(tokens_cached=None)))
        self.assertIn("4,000", admin_inst.tokens_cached_fmt(SimpleNamespace(tokens_cached=4000)))

        client = Client()
        client.force_login(superuser)
        resp = client.get("/admin/research_intelligence/llmusagerecord/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Cached Tokens (In)")
        self.assertContains(resp, "4,000")
        self.assertContains(resp, "EUR")

    def test_openrouter_narrative_and_extraction_propagate_cached_tokens_and_eur(self):
        """Verify OpenRouter provider records llm_provider='openrouter', tokens_cached, USD and EUR costs."""
        from unittest.mock import patch, MagicMock
        from research_intelligence.models import Paper, PaperMetric, ComponentRun
        from research_intelligence.tasks.step_7_reporting.node import ReportingNode

        self.workspace.llm_provider = "openrouter"
        self.workspace.screening_llm_model = "openrouter/fusion/google/gemini-3.8-flash"
        self.workspace.narrative_report_prompt = "Briefing: {papers}"
        self.workspace.save(update_fields=['llm_provider', 'screening_llm_model', 'narrative_report_prompt'])

        paper = Paper.objects.create(
            workspace=self.workspace,
            title="OpenRouter Narrative Paper",
            hash_id="hash-or-narr-1",
            abstract="Abstract",
        )
        PaperMetric.objects.create(
            workspace=self.workspace,
            paper=paper,
            pipeline_run=self.pipeline_run,
            screening_status="accepted",
            signal_score=9.0,
        )
        comp_rep = ComponentRun.objects.create(
            pipeline_run=self.pipeline_run,
            step_type="reporting",
            component_name="narrative_reporting",
            status="pending",
        )
        mock_provider = MagicMock()
        mock_provider.generate.return_value = (
            "# OpenRouter Executive Briefing",
            {"prompt_tokens": 1_000_000, "candidates_tokens": 0, "cached_tokens": 500_000, "total_tokens": 1_000_000},
        )
        with patch("research_intelligence.llm_providers.get_llm_provider", return_value=mock_provider), \
             patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick"):
            ReportingNode().execute(self.pipeline_run, comp_rep)

        rec = LLMUsageRecord.objects.filter(operation_type="reporting", pipeline_run_id=str(self.pipeline_run.id)).first()
        self.assertIsNotNone(rec)
        self.assertEqual(rec.llm_provider, "openrouter")
        self.assertEqual(rec.tokens_cached, 500_000)
        # 500k uncached * $0.825 + 500k cached * $0.0825 = $0.45375 -> quantized $0.4538
        self.assertEqual(rec.usd_cost, Decimal("0.4538"))
        self.assertGreater(rec.eur_cost, Decimal("0.0"))
