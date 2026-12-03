import json
import uuid
import re
import urllib.parse
from datetime import datetime, date, timedelta
from unittest.mock import patch, MagicMock
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from research_intelligence.models import (
    Workspace,
    WorkspaceMember,
    PipelineRun,
    ComponentRun,
    Scraper,
)
from research_intelligence.scrapers.base import BaseScraperProvider
from research_intelligence.scrapers.arxiv import ArxivScraperProvider
from research_intelligence.scrapers.openalex import OpenAlexScraperProvider
from research_intelligence.scrapers.lens import LensScraperProvider
from research_intelligence.scrapers.factory import get_scraper_provider
from research_intelligence.tasks.step_1_search.node import SearchNode
from research_intelligence.tasks.step_1_search.search import execute_scraper_run_job
from api.serializers.workspaces import ScraperSerializer
from mcp_server.tools.scrapers.crud import (
    create_scraper_logic,
    update_scraper_logic,
    list_scrapers_logic,
    get_scraper_logic,
)
from mcp_server.tools.agents.processes import start_research_agent_logic
from mcp_server.tools.pipeline_runs.triggers import (
    start_pipeline_run_logic,
    trigger_search_job_logic,
)


class DummyScraperProvider(BaseScraperProvider):
    def search(self, query: str, limit: int = 10, **kwargs) -> list[dict]:
        return []

    def download_file(self, url: str) -> bytes:
        return b""


class ScraperDateRangeResolutionTests(TestCase):
    def test_default_n_last_days_when_no_dates_given(self):
        provider = DummyScraperProvider()
        self.assertEqual(provider.n_last_days, 7)
        self.assertEqual(provider.DEFAULT_N_LAST_DAYS, 7)

        before = timezone.now()
        start_dt, end_dt = provider.resolve_date_range()
        after = timezone.now()

        diff = end_dt - start_dt
        self.assertAlmostEqual(diff.total_seconds(), timedelta(days=7).total_seconds(), delta=5)
        self.assertTrue(before - timedelta(seconds=2) <= end_dt <= after + timedelta(seconds=2))

    def test_custom_n_last_days_parameter(self):
        provider = DummyScraperProvider(n_last_days=14)
        self.assertEqual(provider.n_last_days, 14)

        start_dt, end_dt = provider.resolve_date_range()
        diff = end_dt - start_dt
        self.assertAlmostEqual(diff.total_seconds(), timedelta(days=14).total_seconds(), delta=5)

    def test_override_n_last_days_in_resolve_call(self):
        provider = DummyScraperProvider(n_last_days=7)
        start_dt, end_dt = provider.resolve_date_range(n_last_days=30)
        diff = end_dt - start_dt
        self.assertAlmostEqual(diff.total_seconds(), timedelta(days=30).total_seconds(), delta=5)

    def test_explicit_start_and_end_dates_as_strings(self):
        provider = DummyScraperProvider()
        start_dt, end_dt = provider.resolve_date_range(start_date="2026-08-01", end_date="2026-08-15")
        self.assertEqual(start_dt.year, 2026)
        self.assertEqual(start_dt.month, 8)
        self.assertEqual(start_dt.day, 1)
        self.assertEqual(end_dt.year, 2026)
        self.assertEqual(end_dt.month, 8)
        self.assertEqual(end_dt.day, 15)

    def test_inverted_start_and_end_dates_swapped(self):
        provider = DummyScraperProvider()
        start_dt, end_dt = provider.resolve_date_range(start_date="2026-08-20", end_date="2026-08-10")
        self.assertEqual(start_dt.day, 10)
        self.assertEqual(end_dt.day, 20)

    def test_only_start_date_provided_defaults_end_to_now(self):
        provider = DummyScraperProvider()
        before = timezone.now()
        start_dt, end_dt = provider.resolve_date_range(start_date="2026-08-01")
        after = timezone.now()
        self.assertEqual(start_dt.day, 1)
        self.assertTrue(before - timedelta(seconds=2) <= end_dt <= after + timedelta(seconds=2))

    def test_only_end_date_provided_defaults_start_to_end_minus_n_last_days(self):
        provider = DummyScraperProvider(n_last_days=5)
        start_dt, end_dt = provider.resolve_date_range(end_date="2026-08-20")
        self.assertEqual(end_dt.day, 20)
        self.assertEqual(start_dt.day, 15)

    def test_format_helpers(self):
        provider = DummyScraperProvider()
        s_dt = datetime(2026, 9, 1, 10, 0, 0)
        e_dt = datetime(2026, 9, 6, 18, 0, 0)
        s_iso, e_iso = provider.format_iso_date_range(s_dt, e_dt)
        self.assertEqual(s_iso, "2026-09-01")
        self.assertEqual(e_iso, "2026-09-06")

        arxiv_filter = provider.format_arxiv_date_filter(s_dt, e_dt)
        self.assertEqual(arxiv_filter, "submittedDate:[20260901000000 TO 20260906235959]")


class ScraperProvidersQueryModificationTests(TestCase):
    def test_factory_resolves_and_sets_n_last_days(self):
        arxiv = get_scraper_provider("arxiv", n_last_days=10)
        self.assertIsInstance(arxiv, ArxivScraperProvider)
        self.assertEqual(arxiv.n_last_days, 10)

        openalex = get_scraper_provider("openalex", n_last_days=12)
        self.assertIsInstance(openalex, OpenAlexScraperProvider)
        self.assertEqual(openalex.n_last_days, 12)

        lens = get_scraper_provider("lens", n_last_days=21)
        self.assertIsInstance(lens, LensScraperProvider)
        self.assertEqual(lens.n_last_days, 21)

    @patch("research_intelligence.scrapers.arxiv.urllib.request.urlopen")
    def test_arxiv_search_injects_submitted_date_filter(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        provider = ArxivScraperProvider()
        provider.search("deep learning", limit=5, start_date="2026-08-01", end_date="2026-08-10")

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url = req.full_url
        self.assertIn("submittedDate", full_url)
        self.assertIn("20260801000000", full_url)
        self.assertIn("20260810235959", full_url)

    @patch("research_intelligence.scrapers.openalex.urllib.request.urlopen")
    def test_openalex_search_injects_publication_date_filter(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"results": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        provider = OpenAlexScraperProvider()
        provider.search("quantum computing", limit=5, start_date="2026-08-01", end_date="2026-08-10")

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url = req.full_url
        self.assertIn("from_publication_date:2026-08-01", full_url)
        self.assertIn("to_publication_date:2026-08-10", full_url)

    @patch("research_intelligence.scrapers.lens.settings")
    @patch("research_intelligence.scrapers.lens.urllib.request.urlopen")
    def test_lens_search_injects_elastic_date_range(self, mock_urlopen, mock_settings):
        mock_settings.LENS_API_KEY = "test-lens-key"
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"data": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        provider = LensScraperProvider()
        provider.search("crispr", limit=5, start_date="2026-08-01", end_date="2026-08-10")

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        payload = json.loads(req.data.decode("utf-8"))
        bool_query = payload["query"]["bool"]
        must_clauses = bool_query["must"]
        range_clause = next((c for c in must_clauses if "range" in c), None)
        self.assertIsNotNone(range_clause)
        self.assertEqual(range_clause["range"]["date_published"]["gte"], "2026-08-01")
        self.assertEqual(range_clause["range"]["date_published"]["lte"], "2026-08-10")


class SearchExecutionAndNodeTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(name="Test Date Range WS")
        self.scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="transformers",
            is_active=True
        )

    def test_search_node_extracts_date_parameters_into_input_params(self):
        node = SearchNode()
        pipeline_run = PipelineRun.objects.create(workspace=self.workspace, status="running")
        config = {
            "start_date": "2026-09-01",
            "end_date": "2026-09-06",
            "n_last_days": 10
        }
        params = node.get_input_params(pipeline_run, self.workspace, config)
        self.assertEqual(params["start_date"], "2026-09-01")
        self.assertEqual(params["end_date"], "2026-09-06")
        self.assertEqual(params["n_last_days"], 10)

    @patch("research_intelligence.tasks.step_1_search.search.get_scraper_provider")
    def test_execute_scraper_run_job_forwards_dates_to_provider(self, mock_get_provider):
        mock_provider = MagicMock()
        mock_provider.search.return_value = []
        mock_get_provider.return_value = mock_provider

        pipeline_run = PipelineRun.objects.create(
            workspace=self.workspace,
            status="running",
            configuration_override={"start_date": "2026-08-01", "end_date": "2026-08-07", "n_last_days": 14}
        )
        comp_run = ComponentRun.objects.create(
            pipeline_run=pipeline_run,
            step_type="search",
            component_name="arxiv_scraper",
            scraper=self.scraper,
            status="pending",
            input_params={"start_date": "2026-08-01", "end_date": "2026-08-07", "n_last_days": 14}
        )

        execute_scraper_run_job(str(comp_run.id))

        mock_get_provider.assert_called_once_with("arxiv", n_last_days=14)
        mock_provider.search.assert_called_once()
        kwargs = mock_provider.search.call_args[1]
        self.assertEqual(kwargs["start_date"], "2026-08-01")
        self.assertEqual(kwargs["end_date"], "2026-08-07")
        self.assertEqual(kwargs["n_last_days"], 14)


class MCPToolsAndAPIEndpointsTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="lead_researcher", password="password123")
        self.workspace = Workspace.objects.create(name="MCP Date Range WS")
        WorkspaceMember.objects.create(workspace=self.workspace, user=self.user, role="manager")
        self.scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="openalex",
            search_query="nanomaterials",
            is_active=True
        )
        self.client.force_authenticate(user=self.user)

    @patch("research_intelligence.tasks.orchestrator.runner.PipelineRunner.tick")
    def test_start_pipeline_run_logic_mcp_captures_date_parameters(self, mock_tick):
        mock_tick.return_value = {"success": True, "status": "running"}
        res_raw = start_pipeline_run_logic(
            user=self.user,
            workspace_id=str(self.workspace.id),
            start_date="2026-08-10",
            end_date="2026-08-20",
            n_last_days=10
        )
        res = json.loads(res_raw)
        self.assertEqual(res["status"], "success")
        pr_id = res["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        self.assertEqual(pr.configuration_override["start_date"], "2026-08-10")
        self.assertEqual(pr.configuration_override["end_date"], "2026-08-20")
        self.assertEqual(pr.configuration_override["n_last_days"], 10)

    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_trigger_search_job_logic_mcp_captures_date_parameters(self, mock_delay):
        mock_delay.return_value = MagicMock(id="celery_task_123")
        res_raw = trigger_search_job_logic(
            user=self.user,
            workspace_id=str(self.workspace.id),
            start_date="2026-08-01",
            end_date="2026-08-08",
            n_last_days=7
        )
        res = json.loads(res_raw)
        self.assertTrue(res["success"])
        pr_id = res["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        self.assertEqual(pr.configuration_override["start_date"], "2026-08-01")
        self.assertEqual(pr.configuration_override["end_date"], "2026-08-08")
        self.assertEqual(pr.configuration_override["n_last_days"], 7)

        comp_run = ComponentRun.objects.filter(pipeline_run=pr).first()
        self.assertIsNotNone(comp_run)
        self.assertEqual(comp_run.input_params["start_date"], "2026-08-01")
        self.assertEqual(comp_run.input_params["end_date"], "2026-08-08")
        self.assertEqual(comp_run.input_params["n_last_days"], 7)

    @patch("research_intelligence.tasks.orchestrator.runner.PipelineRunner.tick")
    def test_api_pipeline_runs_start_endpoint(self, mock_tick):
        mock_tick.return_value = {"success": True, "status": "running"}
        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "name": "API Date Range Run",
            "start_date": "2026-07-01",
            "end_date": "2026-07-15",
            "n_last_days": 14,
            "autonomous": True
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("pipeline_run_id", response.data)
        pr_id = response.data["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        self.assertEqual(pr.configuration_override["start_date"], "2026-07-01")
        self.assertEqual(pr.configuration_override["end_date"], "2026-07-15")
        self.assertEqual(pr.configuration_override["n_last_days"], 14)

    @patch("research_intelligence.tasks.orchestrator.runner.PipelineRunner.tick")
    def test_api_workspace_run_pipeline_endpoint(self, mock_tick):
        mock_tick.return_value = {"success": True, "status": "running"}
        url = f"/api/workspaces/{self.workspace.id}/run-pipeline/"
        payload = {
            "name": "Workspace Level Run",
            "start_date": "2026-06-01",
            "end_date": "2026-06-10",
            "n_last_days": 9
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("pipeline_run_id", response.data)
        pr_id = response.data["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        self.assertEqual(pr.configuration_override["start_date"], "2026-06-01")
        self.assertEqual(pr.configuration_override["end_date"], "2026-06-10")
        self.assertEqual(pr.configuration_override["n_last_days"], 9)


class ScraperModelPersistenceAndSerializerTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(name="Model Persistence WS")

    def test_default_n_last_days_in_database(self):
        scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="quantum",
        )
        scraper.refresh_from_db()
        self.assertEqual(scraper.n_last_days, 7)

    def test_custom_n_last_days_in_database(self):
        scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="openalex",
            search_query="materials",
            n_last_days=30
        )
        scraper.refresh_from_db()
        self.assertEqual(scraper.n_last_days, 30)

    def test_update_scraper_n_last_days_in_database(self):
        scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="lens",
            search_query="battery",
            n_last_days=7
        )
        scraper.n_last_days = 45
        scraper.save()
        scraper.refresh_from_db()
        self.assertEqual(scraper.n_last_days, 45)

    def test_scraper_serializer_serialization(self):
        scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="photovoltaics",
            n_last_days=14
        )
        serializer = ScraperSerializer(scraper)
        self.assertIn("n_last_days", serializer.data)
        self.assertEqual(serializer.data["n_last_days"], 14)

    def test_scraper_serializer_create_with_n_last_days(self):
        data = {
            "workspace": self.workspace.id,
            "provider": "openalex",
            "search_query": "solid state",
            "n_last_days": 21,
            "is_active": True
        }
        serializer = ScraperSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        instance = serializer.save()
        self.assertEqual(instance.n_last_days, 21)


class BaseScraperDateResolutionAdvancedEdgeCasesTests(TestCase):
    def setUp(self):
        self.provider = DummyScraperProvider()

    def test_resolve_date_range_with_datetime_objects(self):
        dt_start = timezone.now() - timedelta(days=3)
        dt_end = timezone.now()
        s, e = self.provider.resolve_date_range(start_date=dt_start, end_date=dt_end)
        self.assertEqual(s, dt_start)
        self.assertEqual(e, dt_end)

    def test_resolve_date_range_with_date_objects(self):
        d_start = date(2026, 8, 1)
        d_end = date(2026, 8, 10)
        s, e = self.provider.resolve_date_range(start_date=d_start, end_date=d_end)
        self.assertEqual(s.year, 2026)
        self.assertEqual(s.month, 8)
        self.assertEqual(s.day, 1)
        self.assertEqual(e.year, 2026)
        self.assertEqual(e.month, 8)
        self.assertEqual(e.day, 10)

    def test_resolve_date_range_with_invalid_date_strings_falls_back_to_n_last_days(self):
        before = timezone.now()
        s, e = self.provider.resolve_date_range(start_date="not-a-valid-date", end_date="corrupted-time", n_last_days=5)
        after = timezone.now()
        diff = e - s
        self.assertAlmostEqual(diff.total_seconds(), timedelta(days=5).total_seconds(), delta=5)
        self.assertTrue(before - timedelta(seconds=2) <= e <= after + timedelta(seconds=2))

    def test_resolve_date_range_with_empty_or_whitespace_strings(self):
        s, e = self.provider.resolve_date_range(start_date="", end_date="   ", n_last_days=7)
        diff = e - s
        self.assertAlmostEqual(diff.total_seconds(), timedelta(days=7).total_seconds(), delta=5)

    def test_resolve_date_range_non_positive_n_last_days_resets_to_default(self):
        s, e = self.provider.resolve_date_range(n_last_days=0)
        diff = e - s
        self.assertAlmostEqual(diff.total_seconds(), timedelta(days=7).total_seconds(), delta=5)

        s_neg, e_neg = self.provider.resolve_date_range(n_last_days=-10)
        diff_neg = e_neg - s_neg
        self.assertAlmostEqual(diff_neg.total_seconds(), timedelta(days=7).total_seconds(), delta=5)

    def test_resolve_date_range_string_n_last_days_coerced(self):
        s, e = self.provider.resolve_date_range(n_last_days="12")
        diff = e - s
        self.assertAlmostEqual(diff.total_seconds(), timedelta(days=12).total_seconds(), delta=5)


class ScraperProviderDateQueryAdvancedEdgeCasesTests(TestCase):
    @patch("research_intelligence.scrapers.arxiv.urllib.request.urlopen")
    def test_arxiv_preserves_existing_submitted_date_in_query(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        provider = ArxivScraperProvider()
        provider.search("submittedDate:[20250101000000 TO 20250131235959] AND cat:cs.AI", limit=5)

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url.count("submittedDate"), 1)

    @patch("research_intelligence.scrapers.arxiv.urllib.request.urlopen")
    def test_arxiv_empty_query_builds_valid_date_filter_url(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        provider = ArxivScraperProvider()
        provider.search("", limit=5, start_date="2026-08-01", end_date="2026-08-05")

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        self.assertIn("submittedDate%3A%5B20260801000000%20TO%2020260805235959%5D", req.full_url)
        self.assertNotIn("%28%29+AND", req.full_url)

    @patch("research_intelligence.scrapers.openalex.urllib.request.urlopen")
    def test_openalex_preserves_existing_from_publication_date(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"results": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        provider = OpenAlexScraperProvider()
        provider.search("filter=from_publication_date:2025-01-01,to_publication_date:2025-01-31", limit=5)

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url.count("from_publication_date"), 1)

    @patch("research_intelligence.scrapers.openalex.urllib.request.urlopen")
    def test_openalex_combines_with_existing_filter(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"results": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        provider = OpenAlexScraperProvider()
        provider.search("solid state battery", limit=5, start_date="2026-07-01", end_date="2026-07-15")

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        self.assertIn("from_publication_date:2026-07-01,to_publication_date:2026-07-15", req.full_url)

    @patch("research_intelligence.scrapers.openalex.urllib.request.urlopen")
    def test_openalex_pagination_per_page_capped_at_200(self, mock_urlopen):
        # Page 1 returns 200 results, page 2 returns 50 results to satisfy limit=250
        def fake_response(req, timeout=15):
            url = req.full_url
            mock_res = MagicMock()
            mock_res.__enter__.return_value = mock_res
            if "page=1" in url:
                mock_res.read.return_value = json.dumps({
                    "results": [{"id": f"W{i}", "title": f"Paper {i}", "publication_date": "2026-01-01"} for i in range(200)]
                }).encode("utf-8")
            else:
                mock_res.read.return_value = json.dumps({
                    "results": [{"id": f"W{i+200}", "title": f"Paper {i+200}", "publication_date": "2026-01-01"} for i in range(50)]
                }).encode("utf-8")
            return mock_res

        mock_urlopen.side_effect = fake_response
        provider = OpenAlexScraperProvider()
        results = provider.search("quantum", limit=250)

        self.assertEqual(len(results), 250)
        self.assertEqual(mock_urlopen.call_count, 2)
        call1_url = mock_urlopen.call_args_list[0][0][0].full_url
        call2_url = mock_urlopen.call_args_list[1][0][0].full_url
        self.assertIn("per_page=200&page=1", call1_url)
        self.assertIn("per_page=50&page=2", call2_url)

    @patch("research_intelligence.scrapers.openalex.urllib.request.urlopen")
    def test_openalex_default_limit_is_10000(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"results": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        provider = OpenAlexScraperProvider()
        provider.search("quantum", limit=None)

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        # First page should use max page size of 200
        self.assertIn("per_page=200&page=1", req.full_url)

    @patch("research_intelligence.scrapers.openalex.urllib.request.urlopen")
    @patch("sentry_sdk.capture_exception")
    def test_openalex_captures_exception_in_sentry(self, mock_sentry_capture, mock_urlopen):
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://api.openalex.org/works", 400, "Bad Request", {}, None
        )

        provider = OpenAlexScraperProvider()
        results = provider.search("quantum", limit=50)

        self.assertEqual(results, [])
        mock_sentry_capture.assert_called_once()
        err_arg = mock_sentry_capture.call_args[0][0]
        self.assertIsInstance(err_arg, urllib.error.HTTPError)
        self.assertEqual(err_arg.code, 400)


class SearchExecutionFallbackCascadeTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(name="Cascade Test WS")

    @patch("research_intelligence.tasks.step_1_search.search.get_scraper_provider")
    def test_fallback_priority_1_input_params_used(self, mock_get_provider):
        mock_provider = MagicMock()
        mock_provider.search.return_value = []
        mock_get_provider.return_value = mock_provider

        scraper = Scraper.objects.create(workspace=self.workspace, provider="arxiv", search_query="ai", n_last_days=14)
        pipeline_run = PipelineRun.objects.create(
            workspace=self.workspace,
            configuration_override={"n_last_days": 10}
        )
        comp_run = ComponentRun.objects.create(
            pipeline_run=pipeline_run,
            step_type="search",
            component_name="arxiv_scraper",
            scraper=scraper,
            status="pending",
            input_params={"n_last_days": 3}
        )
        execute_scraper_run_job(str(comp_run.id))
        mock_get_provider.assert_called_once_with("arxiv", n_last_days=3)

    @patch("research_intelligence.tasks.step_1_search.search.get_scraper_provider")
    def test_fallback_priority_2_config_override_used_when_input_params_empty(self, mock_get_provider):
        mock_provider = MagicMock()
        mock_provider.search.return_value = []
        mock_get_provider.return_value = mock_provider

        scraper = Scraper.objects.create(workspace=self.workspace, provider="arxiv", search_query="ai", n_last_days=14)
        pipeline_run = PipelineRun.objects.create(
            workspace=self.workspace,
            configuration_override={"n_last_days": 10}
        )
        comp_run = ComponentRun.objects.create(
            pipeline_run=pipeline_run,
            step_type="search",
            component_name="arxiv_scraper",
            scraper=scraper,
            status="pending",
            input_params={}
        )
        execute_scraper_run_job(str(comp_run.id))
        mock_get_provider.assert_called_once_with("arxiv", n_last_days=10)

    @patch("research_intelligence.tasks.step_1_search.search.get_scraper_provider")
    def test_fallback_priority_3_scraper_model_used_when_override_empty(self, mock_get_provider):
        mock_provider = MagicMock()
        mock_provider.search.return_value = []
        mock_get_provider.return_value = mock_provider

        scraper = Scraper.objects.create(workspace=self.workspace, provider="arxiv", search_query="ai", n_last_days=25)
        pipeline_run = PipelineRun.objects.create(workspace=self.workspace, configuration_override={})
        comp_run = ComponentRun.objects.create(
            pipeline_run=pipeline_run,
            step_type="search",
            component_name="arxiv_scraper",
            scraper=scraper,
            status="pending",
            input_params={}
        )
        execute_scraper_run_job(str(comp_run.id))
        mock_get_provider.assert_called_once_with("arxiv", n_last_days=25)

    @patch("research_intelligence.tasks.step_1_search.search.get_scraper_provider")
    def test_fallback_priority_4_default_7_when_all_are_none(self, mock_get_provider):
        mock_provider = MagicMock()
        mock_provider.search.return_value = []
        mock_get_provider.return_value = mock_provider

        scraper = Scraper.objects.create(workspace=self.workspace, provider="arxiv", search_query="ai")
        pipeline_run = PipelineRun.objects.create(workspace=self.workspace, configuration_override={})
        comp_run = ComponentRun.objects.create(
            pipeline_run=pipeline_run,
            step_type="search",
            component_name="arxiv_scraper",
            scraper=scraper,
            status="pending",
            input_params={}
        )
        execute_scraper_run_job(str(comp_run.id))
        mock_get_provider.assert_called_once_with("arxiv", n_last_days=7)


class MCPScraperCrudToolsTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="mcp_user", password="password123")
        self.workspace = Workspace.objects.create(name="MCP CRUD WS")
        WorkspaceMember.objects.create(workspace=self.workspace, user=self.user, role="manager")

    def test_create_scraper_mcp_persists_n_last_days(self):
        res_raw = create_scraper_logic(
            user=self.user,
            workspace_id=str(self.workspace.id),
            provider="arxiv",
            search_query="superconductors",
            n_last_days=21
        )
        res = json.loads(res_raw)
        self.assertTrue(res["success"])
        scraper_id = res["scraper_id"]
        scraper = Scraper.objects.get(id=scraper_id)
        self.assertEqual(scraper.n_last_days, 21)

    def test_update_scraper_mcp_updates_n_last_days(self):
        scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="openalex",
            search_query="semiconductors",
            n_last_days=7
        )
        res_raw = update_scraper_logic(
            user=self.user,
            scraper_id=str(scraper.id),
            n_last_days=30
        )
        res = json.loads(res_raw)
        self.assertTrue(res["success"])
        scraper.refresh_from_db()
        self.assertEqual(scraper.n_last_days, 30)

    def test_list_and_get_scrapers_mcp_include_n_last_days(self):
        scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="optics",
            n_last_days=18
        )
        list_raw = list_scrapers_logic(user=self.user, workspace_id=str(self.workspace.id))
        scrapers_list = json.loads(list_raw)
        self.assertTrue(len(scrapers_list) >= 1)
        found = next((s for s in scrapers_list if s["scraper_id"] == str(scraper.id)), None)
        self.assertIsNotNone(found)
        self.assertEqual(found["n_last_days"], 18)

        get_raw = get_scraper_logic(user=self.user, scraper_id=str(scraper.id))
        details = json.loads(get_raw)
        self.assertEqual(details["n_last_days"], 18)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    def test_start_research_agent_mcp_captures_date_range_parameters(self, mock_notify):
        res_raw = start_research_agent_logic(
            user=self.user,
            workspace_id=str(self.workspace.id),
            start_date="2026-08-01",
            end_date="2026-08-15",
            n_last_days=14
        )
        res = json.loads(res_raw)
        self.assertEqual(res["status"], "success")
        proc_id = res["process_id"]
        from research_intelligence.models import ResearchAgentProcess
        proc = ResearchAgentProcess.objects.get(id=proc_id)
        self.assertEqual(proc.configuration_override["start_date"], "2026-08-01")
        self.assertEqual(proc.configuration_override["end_date"], "2026-08-15")
        self.assertEqual(proc.configuration_override["n_last_days"], 14)


class APIPermissionsAndDateValidationTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="valid_manager", password="password123")
        self.other_user = User.objects.create_user(username="unauthorized_user", password="password123")
        self.workspace = Workspace.objects.create(name="API Perms WS")
        WorkspaceMember.objects.create(workspace=self.workspace, user=self.user, role="manager")

    def test_unauthenticated_user_cannot_start_pipeline_run(self):
        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "start_date": "2026-08-01",
            "end_date": "2026-08-10"
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_non_workspace_member_cannot_start_pipeline_run(self):
        self.client.force_authenticate(user=self.other_user)
        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "start_date": "2026-08-01",
            "end_date": "2026-08-10"
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_invalid_start_date_format_fails_serializer(self):
        self.client.force_authenticate(user=self.user)
        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "start_date": "not-a-valid-date-format",
            "end_date": "2026-08-10"
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("start_date", response.data)

    def test_invalid_n_last_days_fails_serializer(self):
        self.client.force_authenticate(user=self.user)
        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "n_last_days": 0
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("n_last_days", response.data)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    def test_research_agent_api_create_accepts_date_parameters(self, mock_notify):
        self.client.force_authenticate(user=self.user)
        url = "/api/agents/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "name": "API Agent Run",
            "start_date": "2026-08-01",
            "end_date": "2026-08-10",
            "n_last_days": 10
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["configuration_override"]["start_date"], "2026-08-01")
        self.assertEqual(response.data["configuration_override"]["end_date"], "2026-08-10")
        self.assertEqual(response.data["configuration_override"]["n_last_days"], 10)

    def test_research_agent_api_permission_denied_returns_403(self):
        self.client.force_authenticate(user=self.other_user)
        url = "/api/agents/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "start_date": "2026-08-01",
            "end_date": "2026-08-10"
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @patch("research_intelligence.scrapers.factory.get_scraper_provider")
    def test_preview_search_query_with_dates(self, mock_get_provider):
        from research_intelligence.services.scraper_service import preview_search_query
        mock_provider = MagicMock()
        mock_provider.search.return_value = [{"title": "Quantum Paper"}]
        mock_get_provider.return_value = mock_provider

        res = preview_search_query(
            provider="arxiv",
            search_query="quantum",
            limit=5,
            start_date="2026-09-01",
            end_date="2026-09-06",
            n_last_days=14
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["start_date"], "2026-09-01")
        self.assertEqual(res["end_date"], "2026-09-06")
        self.assertEqual(res["n_last_days"], 14)
        mock_provider.search.assert_called_with(
            "quantum",
            max_results=5,
            start_date="2026-09-01",
            end_date="2026-09-06",
            n_last_days=14
        )


class APIDateRangeToScraperQueryEndToEndTests(APITestCase):
    """
    End-to-End integration tests verifying that date ranges (explicit start_date/end_date
    and relative n_last_days) provided via REST API endpoints (/api/pipeline-runs/start/
    and /api/workspaces/{id}/run-pipeline/) propagate completely through:
    1. The API request & serializer validation
    2. start_pipeline_run_logic & PipelineRun creation (configuration_override)
    3. Workflow DAG evaluation & SearchNode execution (ComponentRun.input_params)
    4. Celery search worker job (execute_scraper_run_job)
    5. The Scraper Provider query formatting (ArXiv, OpenAlex, Lens)
    6. The outgoing HTTP network request (urllib.request.urlopen) with substituted date fields.
    """

    def setUp(self):
        self.user = User.objects.create_user(username="lead_scientist", password="password123")
        self.workspace = Workspace.objects.create(name="E2E Date Range Workspace")
        WorkspaceMember.objects.create(workspace=self.workspace, user=self.user, role="manager")
        self.client.force_authenticate(user=self.user)

    def _make_sync_delay(self):
        """Helper that intercepts Celery .delay() and executes execute_scraper_run_job synchronously."""
        def _sync_delay(comp_run_id, limit=None):
            execute_scraper_run_job(comp_run_id, limit=limit)
            return MagicMock(id="mock_celery_task_e2e")
        return _sync_delay

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.arxiv._throttle_request")
    @patch("research_intelligence.scrapers.arxiv.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_pipeline_runs_start_with_explicit_dates_propagates_to_arxiv_query(
        self, mock_delay, mock_urlopen, mock_throttle, mock_notify
    ):
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        # Setup active arXiv scraper on workspace
        Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="quantum teleportation",
            is_active=True
        )

        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "name": "E2E ArXiv Date Run",
            "start_date": "2026-03-01",
            "end_date": "2026-03-15",
            "autonomous": False
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        pr_id = response.data["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        self.assertEqual(pr.configuration_override["start_date"], "2026-03-01")
        self.assertEqual(pr.configuration_override["end_date"], "2026-03-15")

        comp_run = ComponentRun.objects.filter(pipeline_run=pr, step_type="search").first()
        self.assertIsNotNone(comp_run)
        self.assertEqual(comp_run.input_params["start_date"], "2026-03-01")
        self.assertEqual(comp_run.input_params["end_date"], "2026-03-15")
        self.assertEqual(comp_run.status, "completed")

        # Verify urllib.request.urlopen was called with the properly transformed date range in URL
        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url_decoded = urllib.parse.unquote(req.full_url)
        self.assertIn("submittedDate:[20260301000000 TO 20260315235959]", full_url_decoded)
        self.assertIn("quantum teleportation", full_url_decoded)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.openalex.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_workspaces_run_pipeline_with_explicit_dates_propagates_to_openalex_query(
        self, mock_delay, mock_urlopen, mock_notify
    ):
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"results": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        # Setup active OpenAlex scraper on workspace
        Scraper.objects.create(
            workspace=self.workspace,
            provider="openalex",
            search_query="solid state electrolyte",
            is_active=True
        )

        url = f"/api/workspaces/{self.workspace.id}/run-pipeline/"
        payload = {
            "name": "E2E OpenAlex Workspace Run",
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "autonomous": False
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        pr_id = response.data["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        self.assertEqual(pr.configuration_override["start_date"], "2026-04-01")
        self.assertEqual(pr.configuration_override["end_date"], "2026-04-30")

        comp_run = ComponentRun.objects.filter(pipeline_run=pr, step_type="search").first()
        self.assertIsNotNone(comp_run)
        self.assertEqual(comp_run.input_params["start_date"], "2026-04-01")
        self.assertEqual(comp_run.input_params["end_date"], "2026-04-30")
        self.assertEqual(comp_run.status, "completed")

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url_decoded = urllib.parse.unquote(req.full_url)
        self.assertIn("filter=from_publication_date:2026-04-01,to_publication_date:2026-04-30", full_url_decoded)
        self.assertIn("search=solid%20state%20electrolyte", req.full_url)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.lens.settings")
    @patch("research_intelligence.scrapers.lens.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_pipeline_runs_start_with_explicit_dates_propagates_to_lens_query(
        self, mock_delay, mock_urlopen, mock_settings, mock_notify
    ):
        mock_settings.LENS_API_KEY = "test-lens-api-key"
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"data": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        # Setup active Lens scraper on workspace
        Scraper.objects.create(
            workspace=self.workspace,
            provider="lens",
            search_query="crispr therapeutics",
            is_active=True
        )

        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "name": "E2E Lens Date Run",
            "start_date": "2026-05-01",
            "end_date": "2026-05-20",
            "autonomous": False
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        pr_id = response.data["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        self.assertEqual(pr.configuration_override["start_date"], "2026-05-01")
        self.assertEqual(pr.configuration_override["end_date"], "2026-05-20")

        comp_run = ComponentRun.objects.filter(pipeline_run=pr, step_type="search").first()
        self.assertIsNotNone(comp_run)
        self.assertEqual(comp_run.input_params["start_date"], "2026-05-01")
        self.assertEqual(comp_run.input_params["end_date"], "2026-05-20")
        self.assertEqual(comp_run.status, "completed")

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        payload_data = json.loads(req.data.decode("utf-8"))
        must_clauses = payload_data["query"]["bool"]["must"]
        range_clause = next((c for c in must_clauses if "range" in c), None)
        self.assertIsNotNone(range_clause)
        self.assertEqual(range_clause["range"]["date_published"]["gte"], "2026-05-01")
        self.assertEqual(range_clause["range"]["date_published"]["lte"], "2026-05-20")
        query_clause = next((c for c in must_clauses if "query_string" in c), None)
        self.assertIsNotNone(query_clause)
        self.assertEqual(query_clause["query_string"]["query"], "crispr therapeutics")

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.arxiv._throttle_request")
    @patch("research_intelligence.scrapers.arxiv.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_pipeline_runs_start_with_relative_n_last_days_computes_date_range(
        self, mock_delay, mock_urlopen, mock_throttle, mock_notify
    ):
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="graph neural networks",
            is_active=True
        )

        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "name": "E2E Relative Days Run",
            "n_last_days": 14,
            "autonomous": False
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        pr_id = response.data["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        self.assertEqual(pr.configuration_override["n_last_days"], 14)

        comp_run = ComponentRun.objects.filter(pipeline_run=pr, step_type="search").first()
        self.assertIsNotNone(comp_run)
        self.assertEqual(comp_run.input_params["n_last_days"], 14)

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url_decoded = urllib.parse.unquote(req.full_url)
        self.assertIn("submittedDate:[", full_url_decoded)

        match = re.search(r"submittedDate:\[(\d{14}) TO (\d{14})\]", full_url_decoded)
        self.assertIsNotNone(match, f"submittedDate range not found in {full_url_decoded}")
        start_str, end_str = match.groups()
        parsed_start = datetime.strptime(start_str, "%Y%m%d%H%M%S")
        parsed_end = datetime.strptime(end_str, "%Y%m%d%H%M%S")
        diff_days = (parsed_end - parsed_start).days
        self.assertEqual(diff_days, 14)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.arxiv._throttle_request")
    @patch("research_intelligence.scrapers.arxiv.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_inverted_dates_are_swapped_in_scraper_query(
        self, mock_delay, mock_urlopen, mock_throttle, mock_notify
    ):
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="quantum computing",
            is_active=True
        )

        url = "/api/pipeline-runs/start/"
        # Inverted: start is after end
        payload = {
            "workspace_id": str(self.workspace.id),
            "start_date": "2026-09-20",
            "end_date": "2026-09-10",
            "autonomous": False
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url_decoded = urllib.parse.unquote(req.full_url)
        # Should be swapped so start is 2026-09-10 and end is 2026-09-20
        self.assertIn("submittedDate:[20260910000000 TO 20260920235959]", full_url_decoded)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.openalex.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_only_start_date_defaults_end_date_to_today(
        self, mock_delay, mock_urlopen, mock_notify
    ):
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"results": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        Scraper.objects.create(
            workspace=self.workspace,
            provider="openalex",
            search_query="supercapacitors",
            is_active=True
        )

        today_str = timezone.now().strftime("%Y-%m-%d")
        url = f"/api/workspaces/{self.workspace.id}/run-pipeline/"
        payload = {
            "start_date": "2026-08-01",
            "autonomous": False
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url_decoded = urllib.parse.unquote(req.full_url)
        self.assertIn(f"filter=from_publication_date:2026-08-01,to_publication_date:{today_str}", full_url_decoded)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.lens.settings")
    @patch("research_intelligence.scrapers.lens.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_only_end_date_calculates_start_date_from_n_last_days(
        self, mock_delay, mock_urlopen, mock_settings, mock_notify
    ):
        mock_settings.LENS_API_KEY = "test-lens-api-key"
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"data": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        Scraper.objects.create(
            workspace=self.workspace,
            provider="lens",
            search_query="solid oxide fuel cells",
            is_active=True
        )

        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "end_date": "2026-07-20",
            "n_last_days": 5,
            "autonomous": False
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        payload_data = json.loads(req.data.decode("utf-8"))
        must_clauses = payload_data["query"]["bool"]["must"]
        range_clause = next((c for c in must_clauses if "range" in c), None)
        self.assertIsNotNone(range_clause)
        self.assertEqual(range_clause["range"]["date_published"]["gte"], "2026-07-15")
        self.assertEqual(range_clause["range"]["date_published"]["lte"], "2026-07-20")

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.arxiv._throttle_request")
    @patch("urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_parallel_multi_scrapers_receive_and_format_date_ranges(
        self, mock_delay, mock_urlopen, mock_throttle, mock_notify
    ):
        mock_delay.side_effect = self._make_sync_delay()

        def fake_urlopen(req, *args, **kwargs):
            url = req.full_url if hasattr(req, 'full_url') else str(req)
            resp = MagicMock()
            if "arxiv.org" in url:
                resp.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
            elif "openalex.org" in url:
                resp.read.return_value = b'{"results": []}'
            else:
                resp.read.return_value = b"{}"
            resp.__enter__.return_value = resp
            return resp

        mock_urlopen.side_effect = fake_urlopen

        Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="quantum dots",
            is_active=True
        )
        Scraper.objects.create(
            workspace=self.workspace,
            provider="openalex",
            search_query="quantum dots",
            is_active=True
        )

        url = "/api/pipeline-runs/start/"
        payload = {
            "workspace_id": str(self.workspace.id),
            "start_date": "2026-06-01",
            "end_date": "2026-06-15",
            "autonomous": False
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        pr_id = response.data["pipeline_run_id"]
        pr = PipelineRun.objects.get(id=pr_id)
        comp_runs = ComponentRun.objects.filter(pipeline_run=pr, step_type="search")
        self.assertEqual(comp_runs.count(), 2)
        for cr in comp_runs:
            self.assertEqual(cr.input_params["start_date"], "2026-06-01")
            self.assertEqual(cr.input_params["end_date"], "2026-06-15")
            self.assertEqual(cr.status, "completed")

        self.assertEqual(mock_urlopen.call_count, 2)
        captured_requests = [c[0][0] for c in mock_urlopen.call_args_list]

        arxiv_req = next((r for r in captured_requests if "arxiv.org" in r.full_url), None)
        self.assertIsNotNone(arxiv_req)
        arxiv_url_decoded = urllib.parse.unquote(arxiv_req.full_url)
        self.assertIn("submittedDate:[20260601000000 TO 20260615235959]", arxiv_url_decoded)

        oa_req = next((r for r in captured_requests if "openalex.org" in r.full_url), None)
        self.assertIsNotNone(oa_req)
        oa_url_decoded = urllib.parse.unquote(oa_req.full_url)
        self.assertIn("filter=from_publication_date:2026-06-01,to_publication_date:2026-06-15", oa_url_decoded)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.arxiv._throttle_request")
    @patch("research_intelligence.scrapers.arxiv.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_trigger_search_job_logic_with_dates_formats_scraper_query(
        self, mock_delay, mock_urlopen, mock_throttle, mock_notify
    ):
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="perovskite solar cells",
            is_active=True
        )

        res_raw = trigger_search_job_logic(
            user=self.user,
            workspace_id=str(self.workspace.id),
            start_date="2026-02-01",
            end_date="2026-02-14"
        )
        res = json.loads(res_raw)
        self.assertTrue(res["success"])

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url_decoded = urllib.parse.unquote(req.full_url)
        self.assertIn("submittedDate:[20260201000000 TO 20260214235959]", full_url_decoded)

    @patch("research_intelligence.tasks.orchestrator.agent_engine.notify_pipeline_orchestrator_tick")
    @patch("research_intelligence.scrapers.arxiv._throttle_request")
    @patch("research_intelligence.scrapers.arxiv.urllib.request.urlopen")
    @patch("research_intelligence.tasks.step_1_search.search.execute_scraper_run_job.delay")
    def test_e2e_api_pipeline_runs_trigger_step_search_formats_scraper_query(
        self, mock_delay, mock_urlopen, mock_throttle, mock_notify
    ):
        mock_delay.side_effect = self._make_sync_delay()
        mock_response = MagicMock()
        mock_response.read.return_value = b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        Scraper.objects.create(
            workspace=self.workspace,
            provider="arxiv",
            search_query="solid-state battery",
            is_active=True
        )

        pipeline_run = PipelineRun.objects.create(
            workspace=self.workspace,
            name="Step Trigger Run",
            status="pending"
        )

        url = f"/api/pipeline-runs/{pipeline_run.id}/trigger-step/"
        payload = {
            "step_type": "search",
            "start_date": "2026-01-10",
            "end_date": "2026-01-20",
            "n_last_days": 10
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        full_url_decoded = urllib.parse.unquote(req.full_url)
        self.assertIn("submittedDate:[20260110000000 TO 20260120235959]", full_url_decoded)
        self.assertIn("solid-state battery", full_url_decoded)


class ScraperExtraNDaysTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="extra_days_user", password="pw")
        self.workspace = Workspace.objects.create(name="Extra Days WS")
        WorkspaceMember.objects.create(workspace=self.workspace, user=self.user, role="manager")

    def test_resolve_date_range_extends_start_date_with_extra_n_days(self):
        provider = DummyScraperProvider(n_last_days=7, extra_n_days=90)
        start_dt, end_dt = provider.resolve_date_range()
        diff = end_dt - start_dt
        self.assertAlmostEqual(diff.total_seconds(), timedelta(days=97).total_seconds(), delta=5)

    def test_resolve_date_range_extends_explicit_start_date(self):
        provider = DummyScraperProvider(n_last_days=7, extra_n_days=90)
        start_dt, end_dt = provider.resolve_date_range(start_date="2026-11-24", end_date="2026-12-01")
        self.assertEqual(start_dt.strftime("%Y-%m-%d"), "2026-08-26")
        self.assertEqual(end_dt.strftime("%Y-%m-%d"), "2026-12-01")

    def test_negative_or_invalid_extra_n_days_defaults_to_zero(self):
        provider = DummyScraperProvider(n_last_days=7, extra_n_days=-10)
        self.assertEqual(provider.extra_n_days, 0)
        start_dt, end_dt = provider.resolve_date_range(start_date="2026-11-24", end_date="2026-12-01")
        self.assertEqual(start_dt.strftime("%Y-%m-%d"), "2026-11-24")

    def test_factory_passes_extra_n_days_to_google_patents_search(self):
        provider = get_scraper_provider(
            "google_patents",
            n_last_days=7,
            extra_n_days=90,
            api_key="test-key",
        )
        self.assertEqual(provider.extra_n_days, 90)
        with patch.object(provider, "_fetch_search_payload", return_value={"organic_results": []}) as mock_fetch:
            provider.search(
                "quantum",
                start_date="2026-11-24",
                end_date="2026-12-01",
            )
            params = mock_fetch.call_args[0][0]
            self.assertEqual(params["after"], "publication:20260826")
            self.assertEqual(params["before"], "publication:20261201")

    @patch("research_intelligence.tasks.step_1_search.search.get_scraper_provider")
    def test_execute_scraper_run_job_passes_per_scraper_extra_n_days_even_when_override_sets_n_last_days(
        self, mock_get_provider
    ):
        gp_scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="google_patents",
            search_query="quantum",
            n_last_days=7,
            extra_n_days=90,
            api_key="test-key",
        )
        pipeline_run = PipelineRun.objects.create(
            workspace=self.workspace,
            name="Scheduled Run",
            status="running",
            configuration_override={"n_last_days": 7},
        )
        comp_run = ComponentRun.objects.create(
            pipeline_run=pipeline_run,
            step_type="search",
            component_name="google_patents",
            scraper=gp_scraper,
            status="pending",
            input_params={"n_last_days": 7},
        )
        mock_provider = MagicMock()
        mock_provider.search.return_value = []
        mock_get_provider.return_value = mock_provider

        execute_scraper_run_job(str(comp_run.id), str(gp_scraper.id))

        _, kwargs = mock_get_provider.call_args
        self.assertEqual(kwargs["n_last_days"], 7)
        self.assertEqual(kwargs["extra_n_days"], 90)

    def test_serializer_and_mcp_crud_roundtrip_extra_n_days(self):
        scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="google_patents",
            search_query="quantum",
            n_last_days=7,
            extra_n_days=60,
        )
        data = ScraperSerializer(scraper).data
        self.assertEqual(data["extra_n_days"], 60)

        created = json.loads(
            create_scraper_logic(
                self.user,
                str(self.workspace.id),
                "google_patents",
                "surface code",
                extra_n_days=90,
            )
        )
        self.assertTrue(created["success"])
        self.assertEqual(created["extra_n_days"], 90)

        updated = json.loads(
            update_scraper_logic(
                self.user,
                created["scraper_id"],
                extra_n_days=120,
            )
        )
        self.assertTrue(updated["success"])
        self.assertEqual(updated["extra_n_days"], 120)

    def test_mcp_server_tools_create_update_preview_and_workspace_details_extra_n_days(self):
        from mcp_server.server import app as mcp_app
        from mcp_server.tools.workspaces.crud import get_workspace_logic

        fake_key = MagicMock()
        fake_key.key_id = "test_mcp_key"
        with patch.object(mcp_app, "get_auth_context", return_value=(self.user, self.workspace, fake_key)), \
             patch.object(mcp_app, "check_scope"):
            created = json.loads(
                mcp_app.create_scraper(
                    workspace_id=str(self.workspace.id),
                    provider="google_patents",
                    search_query="quantum error correction",
                    n_last_days=7,
                    extra_n_days=75,
                )
            )
            self.assertTrue(created["success"])
            self.assertEqual(created["extra_n_days"], 75)

            updated = json.loads(
                mcp_app.update_scraper(
                    scraper_id=created["scraper_id"],
                    extra_n_days=90,
                )
            )
            self.assertTrue(updated["success"])
            self.assertEqual(updated["extra_n_days"], 90)

            ws_details = json.loads(get_workspace_logic(self.user, str(self.workspace.id)))
            scraper_entry = next(s for s in ws_details["scrapers"] if s["scraper_id"] == created["scraper_id"])
            self.assertEqual(scraper_entry["extra_n_days"], 90)

            mock_provider = MagicMock()
            mock_provider.search.return_value = []
            with patch("research_intelligence.services.scraper_service.factory.get_scraper_provider", return_value=mock_provider) as mock_factory:
                preview = json.loads(
                    mcp_app.preview_search_query(
                        provider="google_patents",
                        search_query="quantum",
                        n_last_days=7,
                        extra_n_days=90,
                        workspace_id=str(self.workspace.id),
                    )
                )
                self.assertTrue(preview["success"])
                self.assertEqual(preview["extra_n_days"], 90)
                self.assertEqual(mock_factory.call_args.kwargs["extra_n_days"], 90)

    def test_google_patents_redacts_api_key_in_logs(self):
        from research_intelligence.scrapers.google_patents import GooglePatentsScraperProvider

        secret = "super-secret-serpapi-key-999"
        provider = GooglePatentsScraperProvider(api_key=secret, use_serpapi_client=True)
        err = RuntimeError(f"403 Client Error: Forbidden for url: https://serpapi.com/search?engine=google_patents&api_key={secret}&q=test")
        with patch.object(provider, "_request_serpapi_client", side_effect=err), \
             patch.object(provider, "_request_json", side_effect=err), \
             self.assertLogs("research_intelligence.scrapers.google_patents", level="WARNING") as cm:
            results = provider.search("test")
        self.assertEqual(results, [])
        joined = "\n".join(cm.output)
        self.assertNotIn(secret, joined)
        self.assertIn("api_key=***", joined)

    def test_openalex_and_lens_download_file_log_transient_errors_as_warnings(self):
        from research_intelligence.scrapers.openalex import OpenAlexScraperProvider
        from research_intelligence.scrapers.lens import LensScraperProvider

        cases = [
            ("openalex", OpenAlexScraperProvider(), "research_intelligence.scrapers.openalex"),
            ("lens", LensScraperProvider(api_key="dummy-lens-key"), "research_intelligence.scrapers.lens"),
        ]
        for label, provider, logger_name in cases:
            with self.subTest(provider=label), \
                 patch("research_intelligence.utils.url_guard.is_safe_external_url", return_value=True), \
                 patch(
                     "research_intelligence.utils.url_guard.safe_download_url",
                     side_effect=RuntimeError("403 Client Error: Forbidden"),
                 ) as mock_dl, \
                 self.assertLogs(logger_name, level="WARNING") as cm:
                with self.assertRaises(RuntimeError):
                    provider.download_file("https://example.com/paper.pdf")
            self.assertEqual(mock_dl.call_args.kwargs.get("timeout"), 20.0)
            self.assertTrue(any(rec.levelname == "WARNING" for rec in cm.records))
            self.assertFalse(any(rec.levelname == "ERROR" for rec in cm.records))
            self.assertIn("Error downloading file from https://example.com/paper.pdf", "\n".join(cm.output))



