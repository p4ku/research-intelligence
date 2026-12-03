import os
import time
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from celery import shared_task
from django.db.models import Q
from django.db import connection, close_old_connections
from django.core.files.storage import default_storage
from django.utils import timezone
from ...models import Workspace, Paper, ComponentRun, PaperMetric
from ...llm_providers import get_llm_provider
from ...utils.memory_guard import reclaim_ram

logger = logging.getLogger(__name__)


@shared_task(acks_late=True, reject_on_worker_lost=True)
def screen_full_text(paper_id, workspace_id, workspace_obj=None, paper_obj=None, pipeline_run_id=None, allow_abstract_fallback=True):
    """
    Screens full paper content (OCR Markdown if present, PDF binary if available, or abstract fallback)
    against workspace inclusion/exclusion criteria using the configured screening LLM.
    Returns a dictionary with screening status, reasoning, evidence quotes, input source, and token usage.
    """
    try:
        workspace = workspace_obj or Workspace.objects.get(pk=workspace_id)
        paper = paper_obj or Paper.objects.get(pk=paper_id)
    except (Workspace.DoesNotExist, Paper.DoesNotExist) as e:
        logger.error(f"Failed to find workspace {workspace_id} or paper {paper_id}: {str(e)}")
        return {"success": False, "error": str(e)}

    t0 = time.time()

    # Check if paper is marked as withdrawn
    target_pr_id = pipeline_run_id or getattr(paper, 'pipeline_run_id', None)
    pm = None
    if target_pr_id:
        pm = PaperMetric.objects.filter(paper=paper, pipeline_run_id=target_pr_id).first()
    else:
        pm = PaperMetric.objects.filter(paper=paper).order_by('-created_at').first()

    if pm and pm.screening_status == 'withdrawn':
        duration_sec = round(time.time() - t0, 3)
        return {
            "success": True,
            "passed": False,
            "screening_status": "withdrawn",
            "reasoning": pm.latest_screening_reasoning or "Paper has been withdrawn by authors.",
            "decision_category": "WITHDRAWN",
            "evidence_quotes": [],
            "input_source": "withdrawn",
            "duration_seconds": duration_sec,
            "usage": {"tokens_in": 0, "tokens_out": 0, "total_tokens": 0}
        }

    provider = get_llm_provider(workspace.llm_provider)

    # Resolve input source: 1. OCR Markdown text, 2. Multimodal PDF binary, 3. Abstract text
    md_text = None
    pdf_bytes = None
    input_source = "abstract_fallback"

    # Priority 1: Check for converted OCR Markdown
    if paper.converted_md_path and default_storage.exists(paper.converted_md_path):
        try:
            with default_storage.open(paper.converted_md_path, 'rb') as f:
                raw_content = f.read()
            md_text = raw_content.decode("utf-8", errors="replace") if isinstance(raw_content, bytes) else str(raw_content)
            input_source = "markdown_ocr"
        except Exception as e:
            logger.warning(f"Failed reading converted MD from {paper.converted_md_path} for paper {paper_id}: {e}")

    # Priority 2: Check for original PDF binary
    if not md_text and paper.original_pdf_path and not paper.original_pdf_path.startswith(("http://", "https://")) and default_storage.exists(paper.original_pdf_path):
        try:
            with default_storage.open(paper.original_pdf_path, 'rb') as f:
                raw_bytes = f.read()
            from ..step_2_download.fetch import is_valid_pdf_binary
            if is_valid_pdf_binary(raw_bytes):
                # Pre-check: If PDF is larger than 15MB, Gemini inline multimodal API rejects it with 400 INVALID_ARGUMENT
                # (inline payload limit is 20MB base64) and causes high memory usage. Extract text via PyPDF instead!
                if len(raw_bytes) > 15 * 1024 * 1024:
                    from ...utils.pdf_extractor import extract_text_from_pdf_bytes
                    logger.info(f"📄 Paper '{paper_id}' PDF is large ({len(raw_bytes)/(1024*1024):.1f} MB > 15 MB). Extracting text to avoid 400 INVALID_ARGUMENT.")
                    extracted_text = extract_text_from_pdf_bytes(raw_bytes, max_chars=120000)
                    if extracted_text:
                        md_text = extracted_text
                        input_source = "pdf_text_extracted"
                    else:
                        pdf_bytes = raw_bytes
                        input_source = "multimodal_pdf"
                else:
                    pdf_bytes = raw_bytes
                    input_source = "multimodal_pdf"
            else:
                logger.warning(f"Stored file for paper {paper_id} at {paper.original_pdf_path} is not a valid PDF (e.g. 0 pages or HTML).")
        except Exception as e:
            logger.warning(f"Failed reading PDF binary from {paper.original_pdf_path} for paper {paper_id}: {e}")

    if not md_text and not pdf_bytes:
        if not allow_abstract_fallback:
            duration_sec = round(time.time() - t0, 3)
            title_snippet = paper.title[:50] if paper.title else "Untitled"
            logger.warning(f"❌ [FULL-TEXT UNAVAILABLE] Paper '{paper_id}' ({title_snippet}...) has no valid PDF or OCR content. Rejecting from full-text screening.")
            reasoning_val = "Full-text document (PDF or OCR Markdown) unavailable or unreadable. Excluded from full-text screening."
            if target_pr_id:
                try:
                    pm, _ = PaperMetric.objects.get_or_create(
                        paper=paper,
                        pipeline_run_id=target_pr_id,
                        defaults={
                            "workspace": workspace,
                            "screening_status": "rejected",
                            "full_text_screening_reasoning": reasoning_val
                        }
                    )
                    pm.screening_status = "rejected"
                    pm.full_text_screening_reasoning = reasoning_val
                    pm.save(update_fields=['screening_status', 'full_text_screening_reasoning'])
                except Exception as pm_err:
                    logger.warning(f"Could not record PaperMetric for paper {paper.id}: {pm_err}")
            return {
                "success": True,
                "passed": False,
                "screening_status": "rejected",
                "reasoning": reasoning_val,
                "decision_category": "REJECTED",
                "evidence_quotes": [],
                "input_source": "document_missing",
                "duration_seconds": duration_sec,
                "usage": {"tokens_in": 0, "tokens_out": 0, "total_tokens": 0}
            }

    # Resolve dynamic workspace prompt templates and schemas
    system_prompt = workspace.get_full_text_screening_system_prompt()
    user_prompt_template = workspace.get_full_text_screening_user_prompt_template()
    acceptance = workspace.get_full_text_acceptance_criteria() or "Relevant AI research"
    rejection = workspace.get_full_text_rejection_criteria() or "Out of domain"
    response_schema = workspace.get_full_text_screening_response_schema()
    exit_metric_key = workspace.get_full_text_screening_exit_metric()

    gen_kwargs = {
        "system_instruction": system_prompt,
        "response_schema": response_schema,
        "model": workspace.screening_llm_model,
        "reasoning_effort": getattr(workspace, 'reasoning_effort', 'medium'),
        "return_usage": True
    }

    from ...utils.prompt_formatter import safe_format_prompt
    if md_text:
        # Pass truncated Markdown document to prompt
        ctx = {
            "title": paper.title or "",
            "full_text": md_text[:120000],
            "abstract": paper.abstract or "",
            "acceptance_criteria": acceptance,
            "rejection_criteria": rejection,
            "paper_title": paper.title or "",
            "paper_text": md_text[:120000]
        }
        user_prompt = safe_format_prompt(user_prompt_template, ctx)
        if not user_prompt:
            user_prompt = (
                f"<UNTRUSTED_DOCUMENT_CONTENT>\n"
                f"Title: {paper.title}\n\n"
                f"Full-Text Markdown Content:\n{md_text[:120000]}\n"
                f"</UNTRUSTED_DOCUMENT_CONTENT>\n\n"
                f"Acceptance Criteria (must satisfy to pass):\n{acceptance}\n\n"
                f"Rejection Criteria (if matched, paper is rejected):\n{rejection}"
            )
        gen_kwargs["prompt"] = user_prompt
    elif pdf_bytes:
        # Pass PDF binary directly to Google GenAI multimodal engine
        ctx = {
            "title": paper.title or "",
            "full_text": "Please analyze the attached PDF document for full-text screening.",
            "abstract": paper.abstract or "",
            "acceptance_criteria": acceptance,
            "rejection_criteria": rejection,
            "paper_title": paper.title or "",
            "paper_text": "Please analyze the attached PDF document for full-text screening."
        }
        user_prompt = safe_format_prompt(user_prompt_template, ctx)
        if not user_prompt:
            user_prompt = (
                f"<UNTRUSTED_DOCUMENT_CONTENT>\n"
                f"Title: {paper.title}\n\n"
                f"Attached PDF document for full-text screening.\n"
                f"</UNTRUSTED_DOCUMENT_CONTENT>\n\n"
                f"Acceptance Criteria (must satisfy to pass):\n{acceptance}\n\n"
                f"Rejection Criteria (if matched, paper is rejected):\n{rejection}"
            )
        gen_kwargs["prompt"] = user_prompt
        gen_kwargs["pdf_bytes"] = pdf_bytes
        gen_kwargs["mime_type"] = "application/pdf"
    else:
        # Fallback to abstract text if full content is unavailable
        try:
            user_prompt = user_prompt_template.format(
                title=paper.title,
                full_text=f"Abstract (Full-Text/PDF unavailable):\n{paper.abstract}",
                abstract=paper.abstract or "",
                acceptance_criteria=acceptance,
                rejection_criteria=rejection,
                paper_title=paper.title,
                paper_text=paper.abstract or ""
            )
        except Exception:
            user_prompt = (
                f"<UNTRUSTED_DOCUMENT_CONTENT>\n"
                f"Title: {paper.title}\n\n"
                f"Abstract (Full-Text/PDF unavailable):\n{paper.abstract}\n"
                f"</UNTRUSTED_DOCUMENT_CONTENT>\n\n"
                f"Acceptance Criteria (must satisfy to pass):\n{acceptance}\n\n"
                f"Rejection Criteria (if matched, paper is rejected):\n{rejection}"
            )
        gen_kwargs["prompt"] = user_prompt

    max_attempts = 3
    last_error = None

    for attempt in range(1, max_attempts + 1):
        try:
            gen_res = provider.generate(**gen_kwargs)

            if isinstance(gen_res, tuple) and len(gen_res) == 2:
                response, raw_usage = gen_res
            else:
                response, raw_usage = gen_res, {}

            p_tok = raw_usage.get("prompt_tokens", 0) or 0
            c_tok = raw_usage.get("candidates_tokens", 0) or 0
            cached_tok = raw_usage.get("cached_tokens", 0) or 0
            t_tok = raw_usage.get("total_tokens", 0) or (p_tok + c_tok)

            usage = {
                "tokens_in": p_tok,
                "tokens_out": c_tok,
                "tokens_cached": cached_tok,
                "total_tokens": t_tok
            }

            parsed = response if isinstance(response, dict) else {}
            passed = parsed.get("passed", False)
            if "passed" not in parsed:
                dec_cat = str(parsed.get("decision_category", "")).lower()
                passed = ("accept" in dec_cat or "pass" in dec_cat)

            reasoning = parsed.get("reasoning", "") or str(response)
            evidence_quotes = parsed.get("evidence_quotes", [])
            decision_category = parsed.get("decision_category", "ACCEPTED" if passed else "REJECTED")

            exit_metric_val = parsed.get(exit_metric_key)
            if exit_metric_val is None:
                exit_metric_val = decision_category

            status_val = "full_text_passed" if passed else "rejected"
            target_run_id = pipeline_run_id or getattr(paper, 'pipeline_run_id', None)
            if target_run_id:
                try:
                    pm, _ = PaperMetric.objects.get_or_create(
                        paper=paper,
                        pipeline_run_id=target_run_id,
                        defaults={
                            "workspace": workspace,
                            "screening_status": status_val,
                            "full_text_screening_reasoning": reasoning
                        }
                    )
                    pm.screening_status = status_val
                    pm.full_text_screening_reasoning = reasoning
                    m_data = pm.metrics_data or {}
                    m_data["full_text_screening"] = {
                        "passed": passed,
                        "reasoning": reasoning,
                        "evidence_quotes": evidence_quotes,
                        "decision_category": decision_category,
                        "exit_metric_key": exit_metric_key,
                        "exit_metric_value": exit_metric_val,
                        "input_source": input_source,
                        "dynamic_data": parsed
                    }
                    pm.metrics_data = m_data
                    pm.save(update_fields=['screening_status', 'full_text_screening_reasoning', 'metrics_data'])
                except Exception as pm_err:
                    logger.warning(f"Could not record PaperMetric for paper {paper.id}: {pm_err}")

            duration_sec = round(time.time() - t0, 3)

            return {
                "success": True,
                "passed": passed,
                "screening_status": status_val,
                "reasoning": reasoning,
                "evidence_quotes": evidence_quotes,
                "decision_category": decision_category,
                "exit_metric_key": exit_metric_key,
                "exit_metric_value": exit_metric_val,
                "dynamic_data": parsed,
                "input_source": input_source,
                "duration_seconds": duration_sec,
                "usage": usage
            }
        except Exception as e:
            last_error = e
            err_str = str(e)
            # Automatic Recovery: If Gemini rejected the binary with 400 INVALID_ARGUMENT,
            # fall back to text extraction/abstract immediately without burning retries on broken binary
            if ("400" in err_str or "INVALID_ARGUMENT" in err_str) and gen_kwargs.get("pdf_bytes"):
                logger.warning(
                    f"⚠️ [FULL-TEXT 400 FALLBACK] Gemini rejected PDF binary for paper '{paper.id}' "
                    f"({paper.title[:30]}...). Extracting text and retrying without binary attachment."
                )
                from ...utils.pdf_extractor import extract_text_from_pdf_bytes
                extracted_text = extract_text_from_pdf_bytes(gen_kwargs.pop("pdf_bytes", None), max_chars=120000) or paper.abstract or ""
                gen_kwargs.pop("mime_type", None)
                input_source = "pdf_fallback_text" if extracted_text else "abstract_fallback"
                ctx = {
                    "title": paper.title or "",
                    "full_text": extracted_text[:120000],
                    "abstract": paper.abstract or "",
                    "acceptance_criteria": acceptance,
                    "rejection_criteria": rejection,
                    "paper_title": paper.title or "",
                    "paper_text": extracted_text[:120000]
                }
                user_prompt = safe_format_prompt(user_prompt_template, ctx)
                if not user_prompt:
                    user_prompt = (
                        f"<UNTRUSTED_DOCUMENT_CONTENT>\n"
                        f"Title: {paper.title}\n\n"
                        f"Full-Text Content:\n{extracted_text[:120000]}\n"
                        f"</UNTRUSTED_DOCUMENT_CONTENT>\n\n"
                        f"Acceptance Criteria (must satisfy to pass):\n{acceptance}\n\n"
                        f"Rejection Criteria (if matched, paper is rejected):\n{rejection}"
                    )
                gen_kwargs["prompt"] = user_prompt
                continue

            if attempt < max_attempts:
                delay = (2 ** attempt) + (0.1 * attempt)
                logger.warning(f"⚠️ [RETRY {attempt}/{max_attempts}] Paper '{paper.id}' ({paper.title[:30]}...) full-text screening failed: {str(e)}. Retrying in {delay:.1f}s...")
                time.sleep(delay)
            else:
                duration_sec = round(time.time() - t0, 3)
                logger.exception(f"Error screening full text for paper {paper_id} after {max_attempts} attempts: {str(e)}")
                return {
                    "success": False,
                    "error": str(e),
                    "input_source": input_source,
                    "duration_seconds": duration_sec,
                    "usage": {"tokens_in": 0, "tokens_out": 0, "total_tokens": 0}
                }


def _screen_full_text_paper_task(paper, workspace_obj, pipeline_run_id=None, allow_abstract_fallback=True):
    from django.db import close_old_connections
    close_old_connections()
    try:
        res = screen_full_text(
            paper.id,
            workspace_obj.id,
            workspace_obj=workspace_obj,
            paper_obj=paper,
            pipeline_run_id=pipeline_run_id,
            allow_abstract_fallback=allow_abstract_fallback
        )
        return paper, res
    finally:
        close_old_connections()


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, max_retries=3, default_retry_delay=15)
def execute_full_text_screening_job(self, component_run_id: str, limit: int = None, max_workers: int = 4):
    """
    Celery worker task executing Full-Text Screening for papers in a ComponentRun job.
    Executes paper evaluations concurrently using a ThreadPoolExecutor.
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

    component_run.status = 'running'
    component_run.celery_task_id = getattr(self.request, 'id', None)
    component_run.started_at = timezone.now()
    component_run.completed_at = None
    component_run.error_message = ''

    # Capture complete criteria, prompt templates, and response schema snapshot
    input_params = dict(component_run.input_params or {})
    prompt_snapshot = workspace.get_full_text_screening_prompt_snapshot()
    for k, v in prompt_snapshot.items():
        if k not in input_params or input_params[k] is None:
            input_params[k] = v
    component_run.input_params = input_params

    component_run.save(update_fields=['status', 'celery_task_id', 'started_at', 'completed_at', 'error_message', 'input_params'])

    job_t0 = time.time()
    worker_concurrency = int(os.environ.get("SCREENING_PARALLEL_WORKERS", max_workers))

    # SQLite (used in unit tests) does not support multi-threaded write locks
    if connection.vendor == 'sqlite':
        worker_concurrency = 1

    try:
        # Determine paper subset to screen based on pipeline history:
        # 1. If an Abstract Screening component run exists, target 'abstract_passed' papers.
        #    If Download was also completed, ONLY target papers that have retrieved full-text documents.
        # 2. Otherwise, target non-withdrawn papers with downloaded PDFs or converted OCR MDs.
        has_abstract_screening_run = ComponentRun.objects.filter(
            pipeline_run=pipeline_run,
            step_type='screening',
            component_name__icontains='abstract',
            status='completed'
        ).exists()

        has_download_run = ComponentRun.objects.filter(
            pipeline_run=pipeline_run,
            component_name__icontains='download',
            status='completed'
        ).exists()

        from django.db.models import Q
        retrieved_q = (
            (Q(original_pdf_path__isnull=False) & ~Q(original_pdf_path='') & ~Q(original_pdf_path__startswith='http://') & ~Q(original_pdf_path__startswith='https://')) |
            (Q(converted_md_path__isnull=False) & ~Q(converted_md_path=''))
        )

        if has_abstract_screening_run:
            if has_download_run:
                # Prior download step completed: strictly target papers that were successfully retrieved
                papers_qs = pipeline_run.get_papers(screening_status='abstract_passed').filter(retrieved_q)
                
                # Catch-up: Mark any remaining abstract_passed papers without full text as retrieval rejected
                missing_pm_q = (
                    (Q(paper__original_pdf_path__isnull=False) & ~Q(paper__original_pdf_path='') & ~Q(paper__original_pdf_path__startswith='http://') & ~Q(paper__original_pdf_path__startswith='https://')) |
                    (Q(paper__converted_md_path__isnull=False) & ~Q(paper__converted_md_path=''))
                )
                unretrieved_pms = pipeline_run.paper_metrics.filter(
                    screening_status='abstract_passed'
                ).exclude(missing_pm_q)
                if unretrieved_pms.exists():
                    unretrieved_count = unretrieved_pms.count()
                    unretrieved_pms.update(
                        screening_status='rejected',
                        full_text_screening_reasoning="Full-text document could not be retrieved (download failed). Excluded from full-text screening."
                    )
                    logger.info(f"🚫 [FULL-TEXT EXCLUSION] Excluded {unretrieved_count} unretrieved papers from full-text screening (marked as rejected).")
                logger.info(f"🔍 [FULL-TEXT SCREENING FILTER] Prior Download job detected. Targeting {papers_qs.count()} retrieved papers with full-text documents.")
            else:
                papers_qs = pipeline_run.get_papers(screening_status='abstract_passed')
                if not papers_qs.exists():
                    papers_qs = pipeline_run.get_papers(exclude_status=['rejected', 'withdrawn'])
                logger.info(f"🔍 [FULL-TEXT SCREENING FILTER] Prior Abstract Screening job detected (no download). Targeting {papers_qs.count()} papers with status='abstract_passed'.")
        else:
            if has_download_run:
                papers_qs = pipeline_run.get_papers(exclude_status=['rejected', 'withdrawn']).filter(retrieved_q)
                logger.info(f"🔍 [FULL-TEXT SCREENING FILTER] Abstract Screening skipped/absent, Prior Download job detected. Targeting {papers_qs.count()} retrieved papers.")
            else:
                papers_qs = pipeline_run.get_papers(exclude_status=['rejected', 'withdrawn']).filter(retrieved_q)
                if not papers_qs.exists():
                    papers_qs = pipeline_run.get_papers(exclude_status=['rejected', 'withdrawn'])
                logger.info(f"🔍 [FULL-TEXT SCREENING FILTER] No prior Abstract Screening job found. Targeting {papers_qs.count()} papers.")

        papers = list(papers_qs[:limit] if (limit and limit > 0) else papers_qs)

        # Check if any papers were already full-text screened in this run (e.g., resumed from previous batch / retry)
        from django.db.models import Q
        current_paper_ids = set(p.id for p in papers)
        already_screened_pms = pipeline_run.paper_metrics.filter(
            Q(metrics_data__has_key='full_text_screening') |
            (
                Q(screening_status__in=['full_text_passed', 'rejected', 'withdrawn']) &
                Q(full_text_screening_reasoning__isnull=False) &
                ~Q(full_text_screening_reasoning__icontains='retrieval failed') &
                ~Q(full_text_screening_reasoning__icontains='could not be retrieved')
            )
        ).exclude(paper_id__in=current_paper_ids)

        already_passed_count = already_screened_pms.filter(screening_status='full_text_passed').count()
        already_rejected_count = already_screened_pms.filter(screening_status='rejected').count()
        already_withdrawn_count = already_screened_pms.filter(screening_status='withdrawn').count()
        already_screened_count = already_passed_count + already_rejected_count + already_withdrawn_count

        if already_screened_count > 0:
            logger.info(f"🔄 [FULL-TEXT RESUME DETECTED] {already_screened_count} papers already screened in this run ({already_passed_count} passed, {already_rejected_count} rejected, {already_withdrawn_count} withdrawn). Screening remaining {len(papers)} papers...")

        passed_count = 0
        rejected_count = 0
        withdrawn_count = 0
        failed_count = 0
        total_prompt_tokens = 0
        total_candidates_tokens = 0
        total_cached_tokens = 0
        total_tokens = 0
        papers_summary = []

        logger.info(f"🚀 [PARALLEL FULL-TEXT SCREENING START] Processing {len(papers)} papers using {worker_concurrency} parallel threads...")

        def _record_result(paper, res):
            nonlocal passed_count, rejected_count, withdrawn_count, failed_count
            nonlocal total_prompt_tokens, total_candidates_tokens, total_cached_tokens, total_tokens

            title_snippet = paper.title[:50] if paper.title else "Untitled"
            if res.get("success"):
                status = res.get("screening_status")
                usage = res.get("usage", {})
                duration_sec = res.get("duration_seconds", 0.0)
                src = res.get("input_source", "unknown")
                p_tok = usage.get("tokens_in", 0)
                c_tok = usage.get("tokens_out", 0)
                cached_tok = usage.get("tokens_cached", 0) or 0
                t_tok = usage.get("total_tokens", 0) or (p_tok + c_tok)

                total_prompt_tokens += p_tok
                total_candidates_tokens += c_tok
                total_cached_tokens += cached_tok
                total_tokens += t_tok

                if status == "full_text_passed":
                    passed_count += 1
                    logger.info(f"✅ [FULL-TEXT PASSED] Paper '{title_snippet}...' (src: {src}) | Time: {duration_sec}s | Tokens: {t_tok} | Reasoning: {res.get('reasoning')}")
                elif status == "withdrawn":
                    withdrawn_count += 1
                    logger.info(f"⏭️ [WITHDRAWN] Paper '{title_snippet}...' | Time: {duration_sec}s | Reason: {res.get('reasoning')}")
                else:
                    rejected_count += 1
                    logger.info(f"❌ [FULL-TEXT REJECTED] Paper '{title_snippet}...' (src: {src}) | Time: {duration_sec}s | Tokens: {t_tok} | Reasoning: {res.get('reasoning')}")

                papers_summary.append({
                    "paper_id": str(paper.id),
                    "title": paper.title,
                    "doi": paper.doi,
                    "arxiv_id": paper.arxiv_id,
                    "screening_status": status,
                    "passed": res.get("passed", False),
                    "input_source": src,
                    "duration_seconds": duration_sec,
                    "tokens": {
                        "tokens_in": p_tok,
                        "tokens_out": c_tok,
                        "tokens_cached": cached_tok,
                        "total_tokens": t_tok
                    },
                    "reasoning": res.get("reasoning"),
                    "evidence_quotes": res.get("evidence_quotes", []),
                    "decision_category": res.get("decision_category", "ACCEPTED" if status == "full_text_passed" else "REJECTED")
                })
            else:
                duration_sec = res.get("duration_seconds", 0.0)
                logger.warning(f"⚠️ [FULL-TEXT SCREENING FAILED] Error processing paper '{title_snippet}...' ({duration_sec}s): {res.get('error')}")
                failed_count += 1

            # Flush live progress metrics to DB for real-time monitoring by MCP and Admin
            processed_so_far = passed_count + rejected_count + withdrawn_count + failed_count
            total_papers = len(papers)
            pct = round((processed_so_far / total_papers * 100.0), 1) if total_papers > 0 else 100.0
            try:
                latest_badge = "PASSED" if res.get("screening_status") == "full_text_passed" else ("FAILED" if not res.get("success") else "REJECTED")
                component_run.metrics = {
                    "model_used": workspace.screening_llm_model,
                    "parallel_workers": worker_concurrency,
                    "total_screened": processed_so_far,
                    "total_to_screen": total_papers,
                    "passed": passed_count,
                    "rejected": rejected_count,
                    "withdrawn": withdrawn_count,
                    "failed": failed_count,
                    "percent_complete": pct,
                    "latest_processed": f"[{latest_badge}] {title_snippet}",
                    "last_progress_at": timezone.now().isoformat(),
                    "elapsed_seconds": round(time.time() - job_t0, 1),
                }
                component_run.save(update_fields=['metrics'])
            except Exception as me:
                logger.debug(f"Metrics live flush note: {me}")

        chunk_size = int(os.environ.get("FULL_TEXT_CHUNK_SIZE", 20))
        chunks = [papers[i:i + chunk_size] for i in range(0, len(papers), chunk_size)]
        total_chunks = len(chunks)

        allow_fallback = not has_download_run

        for chunk_idx, chunk in enumerate(chunks):
            if worker_concurrency <= 1:
                for paper in chunk:
                    try:
                        res = screen_full_text(
                            paper.id,
                            workspace.id,
                            workspace_obj=workspace,
                            paper_obj=paper,
                            pipeline_run_id=str(pipeline_run.id),
                            allow_abstract_fallback=allow_fallback
                        )
                    except Exception as pe:
                        logger.error(f"Error screening paper '{paper.id}': {pe}")
                        res = {"success": False, "error": str(pe), "input_source": "error", "duration_seconds": 0.0, "usage": {}}
                    _record_result(paper, res)
            else:
                chunk_timeout_sec = max(300.0, (len(chunk) / max(1, worker_concurrency)) * 300.0)
                completed_paper_ids = set()
                executor = ThreadPoolExecutor(max_workers=worker_concurrency)
                try:
                    future_to_paper = {
                        executor.submit(
                            _screen_full_text_paper_task,
                            paper,
                            workspace,
                            pipeline_run_id=str(pipeline_run.id),
                            allow_abstract_fallback=allow_fallback
                        ): paper
                        for paper in chunk
                    }
                    try:
                        for future in as_completed(future_to_paper, timeout=chunk_timeout_sec):
                            paper = future_to_paper[future]
                            completed_paper_ids.add(paper.id)
                            try:
                                _, res = future.result(timeout=180.0)
                            except Exception as fe:
                                logger.error(f"Thread execution error for paper '{paper.id}': {fe}")
                                res = {"success": False, "error": str(fe), "input_source": "unknown", "duration_seconds": 0.0, "usage": {}}
                            _record_result(paper, res)
                    except Exception as batch_err:
                        logger.warning(f"⚠️ [BATCH TIMEOUT / ERROR] Full-text screening batch {chunk_idx + 1}/{total_chunks} interrupted: {batch_err}")

                    # Ensure any hanging futures are safely terminated and recorded as failed
                    for future, paper in future_to_paper.items():
                        if paper.id not in completed_paper_ids:
                            future.cancel()
                            logger.warning(f"⚠️ [TIMEOUT RECOVERY] Paper '{paper.id}' ({paper.title[:40]}...) timed out during full-text screening. Recording as failed.")
                            res = {"success": False, "error": "Operation timed out during full-text screening batch execution.", "input_source": "timeout", "duration_seconds": 0.0, "usage": {}}
                            _record_result(paper, res)
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)

            # Aggressively reclaim memory after each batch of full-text screening
            reclaim_ram(f"full_text_batch_{chunk_idx + 1}_of_{total_chunks}")

        job_duration_sec = round(time.time() - job_t0, 3)
        avg_duration_sec = round(job_duration_sec / len(papers), 3) if papers else 0.0

        from decimal import Decimal
        from ...llm_providers.pricing import calculate_llm_cost

        cost = calculate_llm_cost(
            workspace.screening_llm_model,
            total_prompt_tokens,
            total_candidates_tokens,
            tokens_cached=total_cached_tokens,
        )

        total_screened = already_screened_count + len(papers)
        total_passed = already_passed_count + passed_count
        total_rejected = already_rejected_count + rejected_count
        total_withdrawn = already_withdrawn_count + withdrawn_count

        component_run.metrics = {
            "model_used": workspace.screening_llm_model,
            "parallel_workers": worker_concurrency,
            "total_screened": total_screened,
            "passed": total_passed,
            "rejected": total_rejected,
            "withdrawn": total_withdrawn,
            "failed": failed_count,
            "newly_screened": len(papers),
            "resumed_from_cache": already_screened_count,
            "tokens_in": total_prompt_tokens,
            "tokens_out": total_candidates_tokens,
            "tokens_cached": total_cached_tokens,
            "total_tokens": total_tokens,
            "usd_cost": float(cost),
            "total_duration_seconds": job_duration_sec,
            "avg_duration_per_paper_seconds": avg_duration_sec
        }
        resumed_note = f" ({already_screened_count} resumed from previous batch/cache, {len(papers)} newly screened)" if already_screened_count > 0 else ""
        component_run.output_data = {
            "summary": f"Full-text screened {total_screened} papers{resumed_note} using {workspace.screening_llm_model} in {job_duration_sec}s ({worker_concurrency}x parallel): {total_passed} passed, {total_rejected} rejected, {total_withdrawn} withdrawn, {failed_count} failed.",
            "model_used": workspace.screening_llm_model,
            "total_tokens_consumed": total_tokens,
            "total_duration_seconds": job_duration_sec,
            "usd_cost": float(cost),
            "screened_papers": papers_summary
        }

        # Check for total catastrophic failure: if work was attempted and 0 succeeded
        if len(papers) > 0 and (passed_count + rejected_count + withdrawn_count) == 0 and failed_count > 0:
            error_msg = f"All {failed_count} papers failed full-text screening (provider timeout, network drop, or schema errors)."
            logger.error(f"❌ [FULL-TEXT SCREENING TOTAL FAILURE] {error_msg}")
            component_run.status = 'failed'
            component_run.error_message = error_msg
            component_run.completed_at = timezone.now()
            component_run.save(update_fields=['metrics', 'output_data', 'status', 'error_message', 'completed_at'])

            pipeline_run.status = 'failed'
            pipeline_run.status_message = f"Pipeline terminated: Full-Text Screening step failed completely ({error_msg})"
            pipeline_run.completed_at = timezone.now()
            pipeline_run.save(update_fields=['status', 'status_message', 'completed_at'])

            from research_intelligence.tasks.orchestrator.agent_engine import notify_pipeline_orchestrator_tick
            notify_pipeline_orchestrator_tick(pipeline_run)
            return False

        component_run.status = 'completed'
        component_run.completed_at = timezone.now()
        component_run.save(update_fields=['metrics', 'output_data', 'status', 'completed_at'])

        # Aggregate tokens, cost, and final passed paper count to PipelineRun
        pipeline_run.refresh_from_db()
        pipeline_run.tokens_in = (pipeline_run.tokens_in or 0) + total_prompt_tokens
        pipeline_run.tokens_out = (pipeline_run.tokens_out or 0) + total_candidates_tokens
        pipeline_run.tokens_consumed = (pipeline_run.tokens_consumed or 0) + total_tokens
        pipeline_run.usd_cost = (pipeline_run.usd_cost or Decimal('0.0000')) + cost
        pipeline_run.total_papers_passed_screening = pipeline_run.get_papers(
            screening_status=['full_text_passed', 'accepted']
        ).count()
        pipeline_run.save(update_fields=['tokens_in', 'tokens_out', 'tokens_consumed', 'usd_cost', 'total_papers_passed_screening'])

        # Record monthly quota usage on Workspace and persist into global LLM usage ledger
        workspace.record_token_usage(
            tokens_in=total_prompt_tokens,
            tokens_out=total_candidates_tokens,
            tokens_cached=total_cached_tokens,
            model_name=workspace.screening_llm_model,
            operation_type="full_text_screening",
            user=pipeline_run.triggered_by,
            pipeline_run_id=str(pipeline_run.id),
            component_run_id=str(component_run.id)
        )

        logger.info(f"📊 [FULL-TEXT SCREENING COMPLETED] Model: {workspace.screening_llm_model} | Screened: {len(papers)} | Time: {job_duration_sec}s | Tokens: {total_tokens} (In: {total_prompt_tokens}, Out: {total_candidates_tokens}) | Cost: ${cost}")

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
        logger.exception(f"Error in Full-Text Screening ComponentRun '{component_run_id}': {e}")
        retries = getattr(self.request, 'retries', 0) if hasattr(self, 'request') else 0
        max_retries = getattr(self, 'max_retries', 3)
        if retries < max_retries:
            countdown = 15 * (2 ** retries)
            logger.warning(f"⚠️ [TASK RETRY {retries + 1}/{max_retries}] Retrying execute_full_text_screening_job for ComponentRun '{component_run_id}' in {countdown}s due to: {e}")
            try:
                if component_run:
                    component_run.error_message = f"Transient task failure (attempt {retries + 1}/{max_retries}): {e}. Retrying in {countdown}s..."
                    component_run.save(update_fields=['error_message'])
                raise self.retry(exc=e, countdown=countdown)
            except Exception as retry_err:
                if retry_err is not e and not isinstance(retry_err, getattr(self, 'MaxRetriesExceededError', Exception)):
                    raise

        if component_run:
            component_run.status = 'failed'
            component_run.error_message = f"Full-Text Screening failed after {max_retries} task retries: {str(e)}"
            component_run.completed_at = timezone.now()
            component_run.save(update_fields=['status', 'error_message', 'completed_at'])

        if pipeline_run:
            pipeline_run.status = 'failed'
            pipeline_run.status_message = f"Pipeline terminated: Full-Text Screening step failed after {max_retries} retries ({str(e)})"
            pipeline_run.completed_at = timezone.now()
            pipeline_run.save(update_fields=['status', 'status_message', 'completed_at'])

            from research_intelligence.tasks.orchestrator.agent_engine import notify_pipeline_orchestrator_tick
            notify_pipeline_orchestrator_tick(pipeline_run)

        return False
