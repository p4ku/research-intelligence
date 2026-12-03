import os
import time
import tempfile
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from celery import shared_task
from django.db import connection, close_old_connections
from django.utils import timezone
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
from ...models import Workspace, Paper, PipelineRun, ComponentRun, DocumentRegistry
from ...ocr_providers.factory import get_ocr_provider
from ...utils.memory_guard import reclaim_ram
from ..step_2_download.pdf_cache import register_document_markdown
from ..constants import SourceDatabase

logger = logging.getLogger(__name__)


@shared_task(acks_late=True, reject_on_worker_lost=True)
def run_ocr_conversion(paper_id, output_format="markdown", paper_obj=None):
    """
    Downloads the paper PDF from storage, parses it into text using the Workspace's configured OCR provider,
    and saves the resulting layout (Markdown or HTML) back to storage.
    Leverages DocumentRegistry for Zero-Compute OCR Fastpath reuse.
    """
    try:
        paper = paper_obj or Paper.objects.get(pk=paper_id)
        if paper.converted_md_path and default_storage.exists(paper.converted_md_path):
            if not paper.document_registry:
                try:
                    with default_storage.open(paper.converted_md_path, 'rb') as f:
                        md_bytes = f.read()
                    if md_bytes:
                        register_document_markdown(
                            paper,
                            md_bytes,
                            ocr_provider=SourceDatabase.ocr_provider_for(paper)
                        )
                except Exception as reg_err:
                    logger.warning(f"Could not auto-register existing markdown for paper {paper.id} in DocumentRegistry: {reg_err}")
            logger.info(f"Paper {paper_id} is already converted to {output_format} at {paper.converted_md_path}")
            return {"success": True, "already_exists": True, "storage_path": paper.converted_md_path}

        if not paper.original_pdf_path:
            logger.warning(f"Paper {paper_id} has no source PDF path configured. Cannot run OCR.")
            return {"success": False, "error": "No original PDF path"}

        # Priority storage path: workspaces/{workspace_id}/runs/{pipeline_run_id}/documents/{hash_id}/ocr.md
        if paper.pipeline_run and paper.hash_id:
            doc_folder = f"workspaces/{paper.workspace.id}/runs/{paper.pipeline_run.id}/documents/{paper.hash_id}"
            target_path = f"{doc_folder}/ocr.md"
        elif paper.workspace_id and paper.hash_id:
            target_path = f"workspaces/{paper.workspace.id}/documents/{paper.hash_id}/ocr.md"
        else:
            target_path = f"workspaces/{paper.workspace.id}/documents/{paper.id}/ocr.md"

        if default_storage.exists(target_path):
            paper.converted_md_path = target_path
            paper.save(update_fields=['converted_md_path'])
            return {"success": True, "already_exists": True, "storage_path": target_path}

        run_cfg = (paper.pipeline_run.configuration_override or {}) if paper.pipeline_run else {}
        ocr_provider_name = run_cfg.get("ocr_provider") or paper.workspace.ocr_provider or "pypdf"

        # Check DocumentRegistry OCR Cache (Zero-Compute Fastpath)
        doc_reg = paper.document_registry
        if not doc_reg and paper.hash_id:
            doc_reg = DocumentRegistry.objects.filter(sha256_hash=paper.hash_id).first()

        if (
            doc_reg
            and doc_reg.ocr_provider == ocr_provider_name
            and doc_reg.canonical_ocr_md_path
            and default_storage.exists(doc_reg.canonical_ocr_md_path)
        ):
            try:
                with default_storage.open(doc_reg.canonical_ocr_md_path, 'rb') as ocr_file:
                    cached_md_bytes = ocr_file.read()
                if cached_md_bytes and len(cached_md_bytes) > 0:
                    if default_storage.exists(target_path):
                        default_storage.delete(target_path)
                    saved_path = default_storage.save(target_path, ContentFile(cached_md_bytes))
                    paper.converted_md_path = saved_path
                    paper.save(update_fields=['converted_md_path'])
                    logger.info(
                        f"⚡ [OCR CACHE HIT] Reused cached Markdown from DocumentRegistry "
                        f"({doc_reg.canonical_ocr_md_path}) for paper {paper.id}",
                    )
                    return {
                        "success": True,
                        "already_exists": True,
                        "from_cache": True,
                        "storage_path": saved_path,
                        "character_count": len(cached_md_bytes)
                    }
            except Exception as cache_err:
                logger.warning(f"Failed to read cached OCR from {doc_reg.canonical_ocr_md_path}: {cache_err}")

        logger.info(f"Starting OCR conversion for paper {paper.id} from {paper.original_pdf_path} using {ocr_provider_name}")

        # 1. Download PDF to a local temporary file
        with default_storage.open(paper.original_pdf_path, 'rb') as pdf_file:
            pdf_bytes = pdf_file.read()

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as temp_pdf:
            temp_pdf.write(pdf_bytes)
            temp_pdf_path = temp_pdf.name

        # 2. Extract text using configured OCR Provider with retries
        max_attempts = 3
        converted_content = None
        ocr_usage = {"tokens_in": 0, "tokens_out": 0, "tokens_cached": 0, "total_tokens": 0}
        used_model_name = ocr_provider_name
        for attempt in range(1, max_attempts + 1):
            try:
                provider = get_ocr_provider(ocr_provider_name)
                used_model_name = getattr(provider, "model_name", ocr_provider_name)
                if callable(getattr(type(provider), "convert_with_usage", None)):
                    res_pair = provider.convert_with_usage(
                        temp_pdf_path, title=paper.title, output_format=output_format
                    )
                    if isinstance(res_pair, tuple) and len(res_pair) == 2:
                        converted_content, ocr_usage = res_pair
                    else:
                        converted_content = res_pair
                else:
                    converted_content = provider.convert(temp_pdf_path, title=paper.title, output_format=output_format)
                if converted_content:
                    break
            except Exception as parse_err:
                if attempt < max_attempts:
                    time.sleep(2 * attempt)
                else:
                    logger.error(f"Failed to parse PDF {temp_pdf_path} for paper {paper.id}: {str(parse_err)}")
                    if os.path.exists(temp_pdf_path):
                        os.remove(temp_pdf_path)
                    return {"success": False, "error": str(parse_err)}

        if os.path.exists(temp_pdf_path):
            os.remove(temp_pdf_path)

        if not converted_content:
            return {"success": False, "error": "Empty OCR output"}

        # 3. Save converted output to storage
        if default_storage.exists(target_path):
            default_storage.delete(target_path)
        saved_path = default_storage.save(target_path, ContentFile(converted_content.encode("utf-8")))

        # 4. Update Paper model & DocumentRegistry OCR Cache
        paper.converted_md_path = saved_path
        paper.save(update_fields=['converted_md_path'])

        if doc_reg:
            canonical_ocr_path = f"cache/documents/{doc_reg.sha256_hash}/ocr_{ocr_provider_name}.md"
            if not default_storage.exists(canonical_ocr_path):
                default_storage.save(canonical_ocr_path, ContentFile(converted_content.encode("utf-8")))
            doc_reg.ocr_provider = ocr_provider_name
            doc_reg.canonical_ocr_md_path = canonical_ocr_path
            doc_reg.save(update_fields=['ocr_provider', 'canonical_ocr_md_path'])

        logger.info(f"Successfully converted paper {paper.id} to Markdown at {saved_path}")
        return {
            "success": True,
            "already_exists": False,
            "storage_path": saved_path,
            "character_count": len(converted_content),
            "usage": ocr_usage,
            "model_name": used_model_name,
        }

    except Paper.DoesNotExist:
        logger.error(f"Paper {paper_id} does not exist.")
        return {"success": False, "error": "Paper does not exist"}
    except Exception as e:
        logger.exception(f"Error during OCR conversion for paper {paper_id}: {str(e)}")
        return {"success": False, "error": str(e)}


def _ocr_paper_task(paper):
    close_old_connections()
    res = run_ocr_conversion(paper.id, paper_obj=paper)
    return paper, res


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, max_retries=2, default_retry_delay=10)
def execute_ocr_job(self, component_run_id: str, limit: int = None, max_workers: int = 4):
    """
    Celery worker task executing Layout OCR Extraction for papers in a ComponentRun job.
    Executes OCR conversion concurrently using a ThreadPoolExecutor.
    """
    component_run = None
    for attempt in range(4):
        try:
            close_old_connections()
            component_run = ComponentRun.objects.select_related('pipeline_run', 'pipeline_run__workspace').get(pk=component_run_id)
            break
        except ComponentRun.DoesNotExist:
            if attempt < 3:
                time.sleep(0.5)
            else:
                logger.error(f"ComponentRun '{component_run_id}' not found after 4 attempts.")
                return False

    pipeline_run = component_run.pipeline_run
    workspace = pipeline_run.workspace
    run_cfg = pipeline_run.configuration_override or {}
    effective_ocr_provider = run_cfg.get("ocr_provider") if "ocr_provider" in run_cfg else workspace.ocr_provider

    if not effective_ocr_provider or str(effective_ocr_provider).strip().lower() in ("none", ""):
        logger.info(f"⏩ [OCR SKIPPED] Workspace '{workspace.name}' has no OCR provider configured. Skipping OCR (Direct Multimodal PDF mode).")
        component_run.status = 'skipped'
        component_run.completed_at = timezone.now()
        component_run.metrics = {
            "ocr_provider": None,
            "total_converted": 0,
            "skipped": 0,
            "failed": 0,
            "skipped_reason": "Direct multimodal PDF mode active (ocr_provider is None)"
        }
        component_run.output_data = {
            "summary": "OCR conversion skipped: direct multimodal PDF ingestion active."
        }
        component_run.save(update_fields=['status', 'completed_at', 'metrics', 'output_data'])
        from research_intelligence.tasks.orchestrator.agent_engine import notify_pipeline_orchestrator_tick
        notify_pipeline_orchestrator_tick(pipeline_run)
        return True

    component_run.status = 'running'
    component_run.celery_task_id = getattr(self.request, 'id', None)
    component_run.started_at = timezone.now()
    component_run.completed_at = None
    component_run.error_message = ''
    component_run.save(update_fields=['status', 'celery_task_id', 'started_at', 'completed_at', 'error_message'])

    job_t0 = time.time()
    worker_concurrency = int(os.environ.get("OCR_PARALLEL_WORKERS", max_workers))

    if connection.vendor == 'sqlite':
        worker_concurrency = 1

    try:
        from django.db.models import Q
        papers_qs = pipeline_run.get_papers().filter(
            Q(original_pdf_path__isnull=False) | Q(converted_md_path__isnull=False)
        ).exclude(metrics__pipeline_run=pipeline_run, metrics__screening_status='withdrawn')

        papers = list(papers_qs[:limit] if (limit and limit > 0) else papers_qs)
        converted_count = 0
        skipped_count = 0
        failed_count = 0
        total_prompt_tokens = 0
        total_candidates_tokens = 0
        total_cached_tokens = 0
        total_tokens = 0
        used_model_name = effective_ocr_provider or "google/gemini-3.8-flash"
        ocr_summary = []

        logger.info(f"🚀 [PARALLEL OCR START] Processing {len(papers)} papers using {worker_concurrency} parallel threads ({effective_ocr_provider})...")

        def _record_result(paper, res):
            nonlocal converted_count, skipped_count, failed_count, total_prompt_tokens, total_candidates_tokens, total_cached_tokens, total_tokens, used_model_name
            title_snippet = paper.title[:50] if paper.title else "Untitled"
            if res.get("success"):
                if res.get("already_exists"):
                    skipped_count += 1
                    logger.info(f"⏩ [SKIPPED OCR] Already converted: '{title_snippet}...'")
                else:
                    converted_count += 1
                    u = res.get("usage") or {}
                    p_tok = int(u.get("tokens_in", 0) or 0)
                    c_tok = int(u.get("tokens_out", 0) or 0)
                    cached_tok = int(u.get("tokens_cached", 0) or 0)
                    t_tok = int(u.get("total_tokens", 0) or (p_tok + c_tok))
                    total_prompt_tokens += p_tok
                    total_candidates_tokens += c_tok
                    total_cached_tokens += cached_tok
                    total_tokens += t_tok
                    if res.get("model_name"):
                        used_model_name = res["model_name"]
                    logger.info(f"✅ [OCR CONVERTED] Paper '{title_snippet}...' -> {res.get('storage_path')}")
                ocr_summary.append({
                    "paper_id": str(paper.id),
                    "title": paper.title,
                    "status": "already_exists" if res.get("already_exists") else "converted",
                    "storage_path": res.get("storage_path")
                })
            else:
                failed_count += 1
                logger.warning(f"⚠️ [OCR FAILED] Paper '{title_snippet}...': {res.get('error')}")

        chunk_size = int(os.environ.get("OCR_CHUNK_SIZE", 20))
        chunks = [papers[i:i + chunk_size] for i in range(0, len(papers), chunk_size)]
        total_chunks = len(chunks)

        for chunk_idx, chunk in enumerate(chunks):
            if worker_concurrency <= 1:
                for paper in chunk:
                    res = run_ocr_conversion(paper.id, paper_obj=paper)
                    _record_result(paper, res)
            else:
                chunk_timeout_sec = max(300.0, (len(chunk) / max(1, worker_concurrency)) * 300.0)
                completed_paper_ids = set()
                with ThreadPoolExecutor(max_workers=worker_concurrency) as executor:
                    future_to_paper = {
                        executor.submit(_ocr_paper_task, paper): paper
                        for paper in chunk
                    }
                    try:
                        for future in as_completed(future_to_paper, timeout=chunk_timeout_sec):
                            paper = future_to_paper[future]
                            completed_paper_ids.add(paper.id)
                            try:
                                _, res = future.result(timeout=300.0)
                            except Exception as fe:
                                logger.error(f"Thread execution error converting OCR for paper '{paper.id}': {fe}")
                                res = {"success": False, "error": str(fe)}
                            _record_result(paper, res)
                    except Exception as batch_err:
                        logger.warning(f"⚠️ [BATCH TIMEOUT / ERROR] OCR conversion batch {chunk_idx + 1}/{total_chunks} interrupted: {batch_err}")

                    # Ensure any hanging futures are safely terminated and recorded as failed
                    for future, paper in future_to_paper.items():
                        if paper.id not in completed_paper_ids:
                            future.cancel()
                            logger.warning(f"⚠️ [TIMEOUT RECOVERY] Paper '{paper.id}' ({paper.title[:40]}...) timed out during OCR conversion. Recording as failed.")
                            res = {"success": False, "error": "OCR conversion operation timed out."}
                            _record_result(paper, res)

            # Aggressively reclaim memory after each OCR batch
            reclaim_ram(f"ocr_batch_{chunk_idx + 1}_of_{total_chunks}")

        job_duration_sec = round(time.time() - job_t0, 3)

        ocr_cost = 0.0
        if total_tokens > 0:
            from decimal import Decimal
            cost = workspace.record_token_usage(
                tokens_in=total_prompt_tokens,
                tokens_out=total_candidates_tokens,
                tokens_cached=total_cached_tokens,
                model_name=used_model_name,
                operation_type="other",
                user=pipeline_run.triggered_by,
                pipeline_run_id=str(pipeline_run.id),
                component_run_id=str(component_run.id),
                context_metadata={"stage": "ocr", "ocr_provider": effective_ocr_provider},
            )
            ocr_cost = float(cost)
            pipeline_run.refresh_from_db()
            pipeline_run.tokens_in = (pipeline_run.tokens_in or 0) + total_prompt_tokens
            pipeline_run.tokens_out = (pipeline_run.tokens_out or 0) + total_candidates_tokens
            pipeline_run.tokens_consumed = (pipeline_run.tokens_consumed or 0) + total_tokens
            pipeline_run.usd_cost = (pipeline_run.usd_cost or Decimal('0.0000')) + cost
            pipeline_run.save(update_fields=['tokens_in', 'tokens_out', 'tokens_consumed', 'usd_cost'])

        component_run.metrics = {
            "ocr_provider": effective_ocr_provider,
            "parallel_workers": worker_concurrency,
            "total_processed": len(papers),
            "total_converted": converted_count,
            "skipped": skipped_count,
            "failed": failed_count,
            "tokens_in": total_prompt_tokens,
            "tokens_cached": total_cached_tokens,
            "tokens_out": total_candidates_tokens,
            "tokens_consumed": total_tokens,
            "usd_cost": ocr_cost,
            "duration_seconds": job_duration_sec
        }
        component_run.output_data = {
            "summary": f"Converted {converted_count} PDFs to Markdown using {effective_ocr_provider}, skipped {skipped_count} existing, {failed_count} failed in {job_duration_sec}s.",
            "converted_papers": ocr_summary
        }
        component_run.raw_storage_path = f"workspaces/{workspace.id}/runs/{pipeline_run.id}/documents/"
        component_run.status = 'completed'
        component_run.completed_at = timezone.now()
        component_run.save(update_fields=['metrics', 'output_data', 'raw_storage_path', 'status', 'completed_at'])

        pipeline_run.refresh_from_db()
        pending_or_running = ComponentRun.objects.filter(pipeline_run_id=pipeline_run.id, status__in=['pending', 'running']).exists()
        has_failed = ComponentRun.objects.filter(pipeline_run_id=pipeline_run.id, status='failed').exists()
        has_aborted = ComponentRun.objects.filter(pipeline_run_id=pipeline_run.id, status='aborted').exists()
        is_managed_by_agent = pipeline_run.agent_processes.filter(status='running').exists()

        if not pending_or_running and not is_managed_by_agent:
            if has_failed:
                pipeline_run.status = 'failed'
            elif has_aborted:
                pipeline_run.status = 'aborted'
            elif pipeline_run.current_stage == 'completed':
                pipeline_run.status = 'completed'
                pipeline_run.completed_at = timezone.now()
            pipeline_run.save(update_fields=['status', 'completed_at'])

        # Notify autonomous orchestrator to advance to next step
        from research_intelligence.tasks.orchestrator.agent_engine import notify_pipeline_orchestrator_tick
        notify_pipeline_orchestrator_tick(pipeline_run)

        return True
    except Exception as e:
        logger.exception(f"Fatal error in execute_ocr_job '{component_run_id}': {e}")
        component_run.status = 'failed'
        component_run.error_message = str(e)
        component_run.completed_at = timezone.now()
        component_run.save(update_fields=['status', 'error_message', 'completed_at'])

        pipeline_run.status = 'failed'
        pipeline_run.save(update_fields=['status'])

        from research_intelligence.tasks.orchestrator.agent_engine import notify_pipeline_orchestrator_tick
        notify_pipeline_orchestrator_tick(pipeline_run)

        return False
