import os
import time
import logging
from django.utils import timezone
from celery import shared_task
from ...models import Workspace, Paper, PaperMetric
from ...llm_providers import get_llm_provider

logger = logging.getLogger(__name__)

@shared_task(acks_late=True, reject_on_worker_lost=True)
def screen_abstract(paper_id, workspace_id, workspace_obj=None, paper_obj=None, pipeline_run_id=None):
    """
    Screens a paper abstract against workspace inclusion/exclusion criteria
    using the configured screening LLM.
    Returns a dictionary with screening status, reasoning, and evidence quotes.
    """
    try:
        workspace = workspace_obj or Workspace.objects.get(pk=workspace_id)
        paper = paper_obj or Paper.objects.get(pk=paper_id)
    except (Workspace.DoesNotExist, Paper.DoesNotExist) as e:
        logger.error(f"Failed to find workspace {workspace_id} or paper {paper_id}: {str(e)}")
        return {"success": False, "error": str(e)}

    import time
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
            "reasoning": pm.screening_reasoning or "Paper has been withdrawn by authors.",
            "evidence_quotes": [],
            "decision_category": "WITHDRAWN",
            "duration_seconds": duration_sec,
            "usage": {"tokens_in": 0, "tokens_out": 0, "total_tokens": 0}
        }

    # Google Patents bypass: patents often lack conventional academic abstracts and proceed directly
    # to PDF download and multimodal full-text screening.
    source_db = (getattr(paper, 'source_database', '') or '').lower()
    is_patent = (
        source_db in ('google_patents', 'google patents', 'patents')
        or bool((getattr(paper, 'meta', None) or {}).get('patent_id'))
    )
    if is_patent:
        duration_sec = round(time.time() - t0, 3)
        status_val = "abstract_passed"
        reasoning = (
            "Patent document automatically bypassed abstract screening to proceed directly "
            "to full-text retrieval and screening."
        )
        exit_metric_key = workspace.get_abstract_screening_exit_metric()
        if target_pr_id:
            try:
                pm_obj, _ = PaperMetric.objects.get_or_create(
                    paper=paper,
                    pipeline_run_id=target_pr_id,
                    defaults={
                        "workspace": workspace,
                        "screening_status": status_val,
                        "abstract_screening_reasoning": reasoning
                    }
                )
                pm_obj.screening_status = status_val
                pm_obj.abstract_screening_reasoning = reasoning
                m_data = dict(pm_obj.metrics_data or {})
                m_data["abstract_screening"] = {
                    "passed": True,
                    "reasoning": reasoning,
                    "evidence_quotes": [],
                    "decision_category": "BYPASS_PATENT",
                    "exit_metric_key": exit_metric_key,
                    "exit_metric_value": "BYPASS_PATENT",
                    "dynamic_data": {"bypassed": True, "source": "google_patents"}
                }
                pm_obj.metrics_data = m_data
                pm_obj.save(update_fields=['screening_status', 'abstract_screening_reasoning', 'metrics_data'])
            except Exception as pm_err:
                logger.warning(f"Could not record PaperMetric for patent paper {paper.id}: {pm_err}")

        logger.info(f"⏩ [PATENT BYPASS] Paper '{paper.id}' ({paper.title[:40]}...) bypassed abstract screening -> abstract_passed.")
        return {
            "success": True,
            "passed": True,
            "screening_status": status_val,
            "reasoning": reasoning,
            "evidence_quotes": [],
            "decision_category": "BYPASS_PATENT",
            "exit_metric_key": exit_metric_key,
            "exit_metric_value": "BYPASS_PATENT",
            "duration_seconds": duration_sec,
            "usage": {"tokens_in": 0, "tokens_out": 0, "total_tokens": 0}
        }

    provider = get_llm_provider(workspace.llm_provider)
    
    system_prompt = workspace.get_abstract_screening_system_prompt()
    user_prompt_template = workspace.get_abstract_screening_user_prompt_template()
    acceptance = workspace.get_abstract_acceptance_criteria() or "Relevant AI research"
    rejection = workspace.get_abstract_rejection_criteria() or "Out of domain"
    response_schema = workspace.get_abstract_screening_response_schema()
    exit_metric_key = workspace.get_abstract_screening_exit_metric()

    from ...utils.prompt_formatter import safe_format_prompt
    format_context = {
        "title": paper.title or "",
        "abstract": paper.abstract or "",
        "acceptance_criteria": acceptance,
        "rejection_criteria": rejection,
        "paper_title": paper.title or "",
        "paper_abstract": paper.abstract or ""
    }
    user_prompt = safe_format_prompt(user_prompt_template, format_context)
    if not user_prompt:
        user_prompt = (
            f"<UNTRUSTED_DOCUMENT_CONTENT>\n"
            f"Title: {paper.title}\n"
            f"Abstract:\n{paper.abstract}\n"
            f"</UNTRUSTED_DOCUMENT_CONTENT>\n\n"
            f"Acceptance Criteria (must satisfy to pass):\n{acceptance}\n\n"
            f"Rejection Criteria (if matched, paper is rejected):\n{rejection}"
        )

    max_attempts = 3
    last_error = None

    for attempt in range(1, max_attempts + 1):
        try:
            gen_res = provider.generate(
                prompt=user_prompt,
                system_instruction=system_prompt,
                response_schema=response_schema,
                model=workspace.screening_llm_model,
                reasoning_effort=getattr(workspace, 'reasoning_effort', 'medium'),
                return_usage=True
            )
            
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

            status_val = "abstract_passed" if passed else "rejected"
            target_run_id = pipeline_run_id or getattr(paper, 'pipeline_run_id', None)
            if target_run_id:
                try:
                    pm, _ = PaperMetric.objects.get_or_create(
                        paper=paper,
                        pipeline_run_id=target_run_id,
                        defaults={
                            "workspace": workspace,
                            "screening_status": status_val,
                            "abstract_screening_reasoning": reasoning
                        }
                    )
                    pm.screening_status = status_val
                    pm.abstract_screening_reasoning = reasoning
                    m_data = pm.metrics_data or {}
                    m_data["abstract_screening"] = {
                        "passed": passed,
                        "reasoning": reasoning,
                        "evidence_quotes": evidence_quotes,
                        "decision_category": decision_category,
                        "exit_metric_key": exit_metric_key,
                        "exit_metric_value": exit_metric_val,
                        "dynamic_data": parsed
                    }
                    pm.metrics_data = m_data
                    pm.save(update_fields=['screening_status', 'abstract_screening_reasoning', 'metrics_data'])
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
                "duration_seconds": duration_sec,
                "usage": usage
            }
        except Exception as e:
            last_error = e
            if attempt < max_attempts:
                delay = (2 ** attempt) + (0.1 * attempt)
                logger.warning(f"⚠️ [RETRY {attempt}/{max_attempts}] Paper '{paper.id}' ({paper.title[:30]}...) abstract screening failed: {str(e)}. Retrying in {delay:.1f}s...")
                time.sleep(delay)
            else:
                duration_sec = round(time.time() - t0, 3)
                logger.exception(f"Error screening abstract for paper {paper_id} after {max_attempts} attempts: {str(e)}")
                return {"success": False, "error": str(e), "duration_seconds": duration_sec, "usage": {"tokens_in": 0, "tokens_out": 0, "total_tokens": 0}}


def _screen_paper_task(paper, workspace_obj, pipeline_run_id=None):
    from django.db import close_old_connections
    close_old_connections()
    try:
        res = screen_abstract(paper.id, workspace_obj.id, workspace_obj=workspace_obj, paper_obj=paper, pipeline_run_id=pipeline_run_id)
        return paper, res
    finally:
        close_old_connections()


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, max_retries=3, default_retry_delay=15)
def execute_screening_job(self, component_run_id: str, limit: int = None, max_workers: int = 4):
    """
    Celery worker task executing Abstract Screening for papers in a ComponentRun job.
    Executes paper screening concurrently using a ThreadPoolExecutor.
    """
    import os
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from django.db import connection, close_old_connections
    from django.utils import timezone
    from ...models import ComponentRun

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
    prompt_snapshot = workspace.get_abstract_screening_prompt_snapshot()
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
        papers_qs = pipeline_run.get_papers()
        papers = list(papers_qs[:limit] if (limit and limit > 0) else papers_qs)
        passed_count = 0
        rejected_count = 0
        withdrawn_count = 0
        failed_count = 0
        total_prompt_tokens = 0
        total_candidates_tokens = 0
        total_cached_tokens = 0
        total_tokens = 0
        papers_summary = []

        logger.info(f"🚀 [PARALLEL SCREENING START] Processing {len(papers)} papers using {worker_concurrency} parallel threads...")

        def _record_result(paper, res):
            nonlocal passed_count, rejected_count, withdrawn_count, failed_count
            nonlocal total_prompt_tokens, total_candidates_tokens, total_cached_tokens, total_tokens

            title_snippet = paper.title[:50] if paper.title else "Untitled"
            if res.get("success"):
                status = res.get("screening_status")
                usage = res.get("usage", {})
                duration_sec = res.get("duration_seconds", 0.0)
                p_tok = usage.get("tokens_in", 0)
                c_tok = usage.get("tokens_out", 0)
                cached_tok = usage.get("tokens_cached", 0) or 0
                t_tok = usage.get("total_tokens", 0) or (p_tok + c_tok)

                total_prompt_tokens += p_tok
                total_candidates_tokens += c_tok
                total_cached_tokens += cached_tok
                total_tokens += t_tok

                if status == "abstract_passed":
                    passed_count += 1
                    logger.info(f"✅ [ACCEPTED] Paper '{title_snippet}...' | Time: {duration_sec}s | Tokens: {t_tok} (In: {p_tok}, Out: {c_tok}) | Reasoning: {res.get('reasoning')}")
                elif status == "withdrawn":
                    withdrawn_count += 1
                    logger.info(f"⏭️ [WITHDRAWN] Paper '{title_snippet}...' | Time: {duration_sec}s | Reason: {res.get('reasoning')}")
                else:
                    rejected_count += 1
                    logger.info(f"❌ [REJECTED] Paper '{title_snippet}...' | Time: {duration_sec}s | Tokens: {t_tok} (In: {p_tok}, Out: {c_tok}) | Reasoning: {res.get('reasoning')}")

                papers_summary.append({
                    "paper_id": str(paper.id),
                    "title": paper.title,
                    "doi": paper.doi,
                    "arxiv_id": paper.arxiv_id,
                    "screening_status": status,
                    "passed": res.get("passed", False),
                    "duration_seconds": duration_sec,
                    "tokens": {
                        "tokens_in": p_tok,
                        "tokens_out": c_tok,
                        "tokens_cached": cached_tok,
                        "total_tokens": t_tok
                    },
                    "reasoning": res.get("reasoning"),
                    "evidence_quotes": res.get("evidence_quotes", []),
                    "decision_category": res.get("decision_category", "ACCEPTED" if status == "abstract_passed" else "REJECTED")
                })
            else:
                duration_sec = res.get("duration_seconds", 0.0)
                logger.warning(f"⚠️ [SCREENING FAILED] Error processing paper '{title_snippet}...' ({duration_sec}s): {res.get('error')}")
                failed_count += 1

            # Flush live progress metrics to DB for real-time monitoring by MCP and Admin
            processed_so_far = passed_count + rejected_count + withdrawn_count + failed_count
            total_papers = len(papers)
            pct = round((processed_so_far / total_papers * 100.0), 1) if total_papers > 0 else 100.0
            try:
                latest_badge = "PASSED" if res.get("screening_status") == "abstract_passed" else ("FAILED" if not res.get("success") else "REJECTED")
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

        if worker_concurrency <= 1:
            for paper in papers:
                try:
                    res = screen_abstract(paper.id, workspace.id, workspace_obj=workspace, paper_obj=paper, pipeline_run_id=str(pipeline_run.id))
                except Exception as pe:
                    logger.error(f"Error screening paper '{paper.id}': {pe}")
                    res = {"success": False, "error": str(pe), "duration_seconds": 0.0, "usage": {}}
                _record_result(paper, res)
        else:
            batch_timeout_sec = max(600.0, (len(papers) / max(1, worker_concurrency)) * 300.0)
            completed_paper_ids = set()
            executor = ThreadPoolExecutor(max_workers=worker_concurrency)
            try:
                future_to_paper = {
                    executor.submit(_screen_paper_task, paper, workspace, pipeline_run_id=str(pipeline_run.id)): paper
                    for paper in papers
                }
                try:
                    for future in as_completed(future_to_paper, timeout=batch_timeout_sec):
                        paper = future_to_paper[future]
                        completed_paper_ids.add(paper.id)
                        try:
                            _, res = future.result(timeout=180.0)
                        except Exception as fe:
                            logger.error(f"Thread execution error for paper '{paper.id}': {fe}")
                            res = {"success": False, "error": str(fe), "duration_seconds": 0.0, "usage": {}}
                        _record_result(paper, res)
                except Exception as batch_err:
                    logger.warning(f"⚠️ [BATCH TIMEOUT / ERROR] Abstract screening batch interrupted: {batch_err}")

                # Ensure any hanging futures are safely terminated and recorded as failed
                for future, paper in future_to_paper.items():
                    if paper.id not in completed_paper_ids:
                        future.cancel()
                        logger.warning(f"⚠️ [TIMEOUT RECOVERY] Paper '{paper.id}' ({paper.title[:40]}...) timed out during abstract screening. Recording as failed.")
                        res = {"success": False, "error": "Operation timed out during abstract screening batch execution.", "duration_seconds": 0.0, "usage": {}}
                        _record_result(paper, res)
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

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

        component_run.metrics = {
            "model_used": workspace.screening_llm_model,
            "parallel_workers": worker_concurrency,
            "total_screened": len(papers),
            "passed": passed_count,
            "rejected": rejected_count,
            "withdrawn": withdrawn_count,
            "failed": failed_count,
            "tokens_in": total_prompt_tokens,
            "tokens_out": total_candidates_tokens,
            "tokens_cached": total_cached_tokens,
            "total_tokens": total_tokens,
            "usd_cost": float(cost),
            "total_duration_seconds": job_duration_sec,
            "avg_duration_per_paper_seconds": avg_duration_sec
        }
        component_run.output_data = {
            "summary": f"Screened {len(papers)} papers using {workspace.screening_llm_model} in {job_duration_sec}s (8x parallel): {passed_count} passed, {rejected_count} rejected, {withdrawn_count} withdrawn, {failed_count} failed.",
            "model_used": workspace.screening_llm_model,
            "total_tokens_consumed": total_tokens,
            "total_duration_seconds": job_duration_sec,
            "usd_cost": float(cost),
            "screened_papers": papers_summary
        }

        # Check for total catastrophic failure: if work was attempted and 0 succeeded
        if len(papers) > 0 and (passed_count + rejected_count + withdrawn_count) == 0 and failed_count > 0:
            error_msg = f"All {failed_count} papers failed abstract screening (provider timeout, network drop, or schema errors)."
            logger.error(f"❌ [ABSTRACT SCREENING TOTAL FAILURE] {error_msg}")
            component_run.status = 'failed'
            component_run.error_message = error_msg
            component_run.completed_at = timezone.now()
            component_run.save(update_fields=['metrics', 'output_data', 'status', 'error_message', 'completed_at'])

            pipeline_run.status = 'failed'
            pipeline_run.status_message = f"Pipeline terminated: Abstract Screening step failed completely ({error_msg})"
            pipeline_run.completed_at = timezone.now()
            pipeline_run.save(update_fields=['status', 'status_message', 'completed_at'])

            from research_intelligence.tasks.orchestrator.agent_engine import notify_pipeline_orchestrator_tick
            notify_pipeline_orchestrator_tick(pipeline_run)
            return False

        component_run.status = 'completed'
        component_run.completed_at = timezone.now()
        component_run.save(update_fields=['metrics', 'output_data', 'status', 'completed_at'])

        # Aggregate tokens and cost to PipelineRun
        pipeline_run.refresh_from_db()
        pipeline_run.tokens_in = (pipeline_run.tokens_in or 0) + total_prompt_tokens
        pipeline_run.tokens_out = (pipeline_run.tokens_out or 0) + total_candidates_tokens
        pipeline_run.tokens_consumed = (pipeline_run.tokens_consumed or 0) + total_tokens
        pipeline_run.usd_cost = (pipeline_run.usd_cost or Decimal('0.0000')) + cost
        pipeline_run.total_papers_passed_screening = pipeline_run.get_papers(
            screening_status=['abstract_passed', 'accepted', 'full_text_passed']
        ).count()
        pipeline_run.save(update_fields=['tokens_in', 'tokens_out', 'tokens_consumed', 'usd_cost', 'total_papers_passed_screening'])

        # Record monthly quota usage on Workspace and persist into global LLM usage ledger
        workspace.record_token_usage(
            tokens_in=total_prompt_tokens,
            tokens_out=total_candidates_tokens,
            tokens_cached=total_cached_tokens,
            model_name=workspace.screening_llm_model,
            operation_type="abstract_screening",
            user=pipeline_run.triggered_by,
            pipeline_run_id=str(pipeline_run.id),
            component_run_id=str(component_run.id)
        )

        logger.info(f"📊 [SCREENING COMPLETED] Model: {workspace.screening_llm_model} | Screened: {len(papers)} | Tokens: {total_tokens} (In: {total_prompt_tokens}, Out: {total_candidates_tokens}) | Cost: ${cost}")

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
        logger.exception(f"Error in Screening ComponentRun '{component_run_id}': {e}")
        retries = getattr(self.request, 'retries', 0) if hasattr(self, 'request') else 0
        max_retries = getattr(self, 'max_retries', 3)
        if retries < max_retries:
            countdown = 15 * (2 ** retries)
            logger.warning(f"⚠️ [TASK RETRY {retries + 1}/{max_retries}] Retrying execute_screening_job for ComponentRun '{component_run_id}' in {countdown}s due to: {e}")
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
            component_run.error_message = f"Screening failed after {max_retries} task retries: {str(e)}"
            component_run.completed_at = timezone.now()
            component_run.save(update_fields=['status', 'error_message', 'completed_at'])

        if pipeline_run:
            pipeline_run.status = 'failed'
            pipeline_run.status_message = f"Pipeline terminated: Screening step failed after {max_retries} retries ({str(e)})"
            pipeline_run.completed_at = timezone.now()
            pipeline_run.save(update_fields=['status', 'status_message', 'completed_at'])

            from research_intelligence.tasks.orchestrator.agent_engine import notify_pipeline_orchestrator_tick
            notify_pipeline_orchestrator_tick(pipeline_run)

        return False
