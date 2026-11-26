from unittest.mock import patch
from django.test import TestCase

from research_intelligence.models import Workspace, Scraper, PipelineRun, ComponentRun, Paper
from research_intelligence.scrapers.openalex import OpenAlexScraperProvider
from research_intelligence.tasks.step_1_search.search import execute_scraper_run_job


class OpenAlexIngestionSafetyTestCase(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(name="OpenAlex Safety Lab")
        self.scraper = Scraper.objects.create(
            workspace=self.workspace,
            provider="openalex",
            search_query="quantum computing",
            is_active=True,
        )
        self.pipeline_run = PipelineRun.objects.create(
            workspace=self.workspace,
            name="OpenAlex Long Fields Test",
            status="running",
        )
        self.component_run = ComponentRun.objects.create(
            pipeline_run=self.pipeline_run,
            scraper=self.scraper,
            step_type="search",
            component_name="openalex_scraper",
            status="running",
        )

    def test_ingest_oversized_title_pdf_url_and_doi_succeeds(self):
        long_title = "Very Long Academic Monograph Title " + ("X" * 700)
        long_pdf_url = "https://cdn.publisher.example.org/pdfs/doc.pdf?token=" + ("a" * 800)
        long_doi = "10.1000/" + ("b" * 300)

        mock_results = [
            {
                "title": long_title,
                "authors": "Alice Researcher, Bob Scientist",
                "abstract": "Test abstract for oversized OpenAlex fields.",
                "hash_id": "W9999999999",
                "pdf_url": long_pdf_url,
                "other_url": f"https://doi.org/{long_doi}",
                "source_url": f"https://doi.org/{long_doi}",
                "source_database": "openalex",
                "published_date": "2026-11-20",
                "doi": long_doi,
                "meta": {"id": "https://openalex.org/W9999999999"},
            }
        ]

        with patch.object(OpenAlexScraperProvider, "search", return_value=mock_results):
            ok = execute_scraper_run_job(
                component_run_id=str(self.component_run.id),
                limit=10,
            )

        self.assertTrue(ok)
        self.assertEqual(Paper.objects.filter(workspace=self.workspace).count(), 1)
        paper = Paper.objects.get(workspace=self.workspace)
        self.assertLessEqual(len(paper.title), 512)
        self.assertTrue(paper.title.endswith("..."))
        self.assertEqual(paper.original_pdf_path, long_pdf_url)
        self.assertLessEqual(len(paper.doi), 255)

    def test_locations_pdf_url_preferred_over_oa_landing_url(self):
        import io, json
        payload = {
            "results": [
                {
                    "id": "https://openalex.org/W12345",
                    "title": "Locations PDF Resolution Paper",
                    "publication_date": "2026-11-15",
                    "best_oa_location": {"pdf_url": None},
                    "locations": [
                        {"pdf_url": None},
                        {"pdf_url": "https://arxiv.org/pdf/2611.99999"},
                    ],
                    "open_access": {"oa_url": "https://doi.org/10.5281/zenodo.12345"},
                    "authorships": [],
                }
            ]
        }

        class FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return json.dumps(payload).encode("utf-8")

        provider = OpenAlexScraperProvider()
        with patch("urllib.request.urlopen", return_value=FakeResp()):
            res = provider.search("quantum", limit=1)

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["pdf_url"], "https://arxiv.org/pdf/2611.99999")

    def test_oversized_or_query_splits_under_1500_char_limit(self):
        terms = [f'"robotic term {i}"' for i in range(90)]
        big_query = " OR ".join(terms)
        self.assertGreater(len(big_query), 1500)
        chunks = OpenAlexScraperProvider._split_or_query(big_query)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), OpenAlexScraperProvider.MAX_QUERY_CHARS)
            self.assertFalse(c.startswith("OR "))
            self.assertFalse(c.endswith(" OR"))
