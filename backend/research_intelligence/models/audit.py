import uuid
import logging
from django.db import models
from django.conf import settings

logger = logging.getLogger(__name__)


class UserActivityLog(models.Model):
    """
    Immutable audit log capturing user actions across FastMCP tools and REST API endpoints.
    Preserves historical traceability even after User or Workspace deletion via denormalized fields.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    
    # Foreign keys (SET_NULL on deletion to maintain audit record)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="activity_logs")
    workspace = models.ForeignKey('Workspace', on_delete=models.SET_NULL, null=True, blank=True, related_name="activity_logs")
    
    # Denormalized historical strings (Preserved even if user/workspace row is deleted!)
    user_username = models.CharField(max_length=255, blank=True, help_text="Historical username at action execution")
    user_email = models.CharField(max_length=255, blank=True, help_text="Historical email at action execution")
    workspace_name = models.CharField(max_length=255, blank=True, help_text="Historical workspace name at action execution")
    
    # Action Metadata
    interface = models.CharField(max_length=50, help_text="'mcp' or 'rest_api'")
    action_name = models.CharField(max_length=255, help_text="e.g. 'start_research_agent', 'POST /api/agents/'")
    status = models.CharField(max_length=50, default="success", help_text="'success', 'failed', 'unauthorized'")
    
    # Payloads & Execution Trace
    input_params = models.JSONField(blank=True, null=True, help_text="Parameters / request body sent by user")
    output_summary = models.JSONField(blank=True, null=True, help_text="Response payload or summary returned")
    error_message = models.TextField(blank=True, null=True, help_text="Error traceback or failure reason if status != success")
    execution_time_ms = models.FloatField(default=0.0, help_text="Duration of operation in milliseconds")
    
    # Client Context
    api_key_id = models.CharField(max_length=255, blank=True, null=True, help_text="MCP API Key ID used")
    ip_address = models.CharField(max_length=100, blank=True, null=True)
    user_agent = models.CharField(max_length=512, blank=True, null=True)
    
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        app_label = 'research_intelligence'
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['-timestamp']),
            models.Index(fields=['workspace', '-timestamp']),
            models.Index(fields=['user', '-timestamp']),
            models.Index(fields=['interface', 'action_name']),
            models.Index(fields=['status']),
        ]

    # What an audit row may keep from a response: what identifies the call and
    # how it ended. Everything else — a transcript, a paper, a profile — stays
    # out; admins read these rows, and redacting secrets by key name never
    # covered content that simply is not a secret's name.
    OUTPUT_SUMMARY_KEYS = (
        'id', 'workspace', 'workspace_id', 'pipeline_run_id',
        'session_id', 'message_id', 'status', 'success',
    )

    @classmethod
    def summarise_output(cls, payload) -> dict:
        """The allow-listed scalar fields of a response payload; {} for anything else."""
        if not isinstance(payload, dict):
            return {}
        return {
            key: payload[key]
            for key in cls.OUTPUT_SUMMARY_KEYS
            if isinstance(payload.get(key), (str, int, float, bool))
        }

    @classmethod
    def log_action(
        cls,
        user=None,
        workspace=None,
        interface: str = "mcp",
        action_name: str = "",
        status: str = "success",
        input_params: dict = None,
        output_summary: dict = None,
        error_message: str = None,
        execution_time_ms: float = 0.0,
        api_key_id: str = None,
        ip_address: str = None,
        user_agent: str = None
    ):
        """Helper factory creating UserActivityLog entries with automatic workspace resolution and denormalization."""
        from .workspace import Workspace, Scraper
        from .pipeline import PipelineRun, ResearchAgentProcess, ComponentRun
        from .paper import Paper
        from .extraction import ExtractionDefinition, Extraction

        # 1. Resolve Workspace if passed directly as Workspace instance or UUID/str
        ws_obj = None
        if isinstance(workspace, Workspace):
            ws_obj = workspace
        elif isinstance(workspace, (str, uuid.UUID)):
            try:
                ws_obj = Workspace.objects.filter(id=workspace).first()
            except Exception:
                ws_obj = None

        # 2. Intelligent workspace resolution from input_params / kwargs (prioritized early-exit)
        if not ws_obj and isinstance(input_params, dict):
            try:
                ws_val = input_params.get('workspace_id') or input_params.get('workspace')
                if ws_val:
                    if isinstance(ws_val, Workspace):
                        ws_obj = ws_val
                    else:
                        ws_obj = Workspace.objects.filter(id=ws_val).first()
                elif input_params.get('pipeline_run_id'):
                    pr = PipelineRun.objects.filter(id=input_params['pipeline_run_id']).select_related('workspace').first()
                    if pr:
                        ws_obj = pr.workspace
                elif input_params.get('process_id') or input_params.get('agent_process_id'):
                    p_id = input_params.get('process_id') or input_params.get('agent_process_id')
                    proc = ResearchAgentProcess.objects.filter(id=p_id).select_related('workspace').first()
                    if proc:
                        ws_obj = proc.workspace
                elif input_params.get('paper_id'):
                    paper = Paper.objects.filter(id=input_params['paper_id']).select_related('workspace').first()
                    if paper:
                        ws_obj = paper.workspace
                elif input_params.get('scraper_id'):
                    scraper = Scraper.objects.filter(id=input_params['scraper_id']).select_related('workspace').first()
                    if scraper:
                        ws_obj = scraper.workspace
                elif input_params.get('definition_id'):
                    ext_def = ExtractionDefinition.objects.filter(id=input_params['definition_id']).select_related('workspace').first()
                    if ext_def:
                        ws_obj = ext_def.workspace
                elif input_params.get('extraction_id'):
                    ext = Extraction.objects.filter(id=input_params['extraction_id']).select_related('workspace').first()
                    if ext:
                        ws_obj = ext.workspace
                elif input_params.get('component_run_id'):
                    cr = ComponentRun.objects.filter(id=input_params['component_run_id']).select_related('pipeline_run__workspace').first()
                    if cr and cr.pipeline_run:
                        ws_obj = cr.pipeline_run.workspace
            except Exception:
                pass

        # 3. Intelligent workspace resolution from output_summary (e.g. create_workspace returns workspace_id)
        if not ws_obj and isinstance(output_summary, dict):
            try:
                out_ws = output_summary.get('workspace_id') or output_summary.get('workspace')
                if not out_ws and action_name in ('create_workspace', 'POST /api/workspaces/'):
                    out_ws = output_summary.get('id')
                if out_ws:
                    ws_obj = Workspace.objects.filter(id=out_ws).first()
            except Exception:
                pass

        # 4. Intelligent workspace resolution from REST API URL path only for REST endpoints
        if not ws_obj and action_name and ('/api/' in action_name or action_name.startswith(('GET ', 'POST ', 'PUT ', 'PATCH ', 'DELETE '))):
            try:
                import re
                uuid_match = re.search(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', action_name)
                if uuid_match:
                    matched_id = uuid_match.group(0)
                    if '/workspaces/' in action_name:
                        ws_obj = Workspace.objects.filter(id=matched_id).first()
                    elif '/agents/' in action_name:
                        proc = ResearchAgentProcess.objects.filter(id=matched_id).select_related('workspace').first()
                        if proc:
                            ws_obj = proc.workspace
                    elif '/pipeline-runs/' in action_name:
                        pr = PipelineRun.objects.filter(id=matched_id).select_related('workspace').first()
                        if pr:
                            ws_obj = pr.workspace
                    elif '/extractions/' in action_name:
                        ext = Extraction.objects.filter(id=matched_id).select_related('workspace').first()
                        if ext:
                            ws_obj = ext.workspace
            except Exception:
                pass

        user_id = getattr(user, 'pk', None) if user else None
        username = getattr(user, 'username', '') if user else ''
        email = getattr(user, 'email', '') if user else ''
        ws_name = getattr(ws_obj, 'name', '') if ws_obj else ''

        logger.info(
            f"📝 [USER ACTIVITY LOG] [{interface.upper()}] {action_name} | "
            f"User ID: {user_id if user_id is not None else 'Anonymous'} | "
            f"Workspace: '{ws_name or 'N/A'}' | "
            f"Status: {status.upper()} ({execution_time_ms:.1f}ms)"
        )

        return cls.objects.create(
            user=user,
            workspace=ws_obj,
            user_username=username,
            user_email=email,
            workspace_name=ws_name,
            interface=interface,
            action_name=action_name,
            status=status,
            input_params=input_params,
            output_summary=output_summary,
            error_message=error_message,
            execution_time_ms=execution_time_ms,
            api_key_id=api_key_id,
            ip_address=ip_address,
            user_agent=user_agent
        )

    def __str__(self):
        user_str = self.user_username or (str(self.user) if self.user else "Anonymous")
        return f"[{self.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] {user_str} executed {self.action_name} ({self.status})"


class LLMUsageRecord(models.Model):
    """
    Immutable global ledger tracking every LLM inference call and token usage across the platform.
    Preserves historical token counts and financial costs even if Workspaces, Pipelines, or Users are deleted.
    """
    OPERATION_CHOICES = [
        ('abstract_screening', 'Abstract Screening'),
        ('full_text_screening', 'Full-Text Screening'),
        ('extraction', 'Parameter Extraction'),
        ('signal_score', 'Signal Score Evaluation'),
        ('reporting', 'Narrative Reporting'),
        ('chat', 'Paper Chat Q&A'),
        ('mcp', 'FastMCP Tool Call'),
        ('other', 'Other LLM Inference'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Foreign Keys (SET_NULL on deletion to guarantee permanent financial audit trail)
    workspace = models.ForeignKey('Workspace', on_delete=models.SET_NULL, null=True, blank=True, related_name="llm_usage_records")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="llm_usage_records")

    # Denormalized immutable snapshots (Survive Workspace/User hard deletion)
    workspace_name_snapshot = models.CharField(max_length=255, blank=True, default="", help_text="Historical workspace name")
    workspace_id_snapshot = models.CharField(max_length=100, blank=True, default="", help_text="Historical workspace UUID")
    user_username_snapshot = models.CharField(max_length=255, blank=True, default="", help_text="Historical user username")

    pipeline_run_id = models.CharField(max_length=100, blank=True, default="", help_text="Associated PipelineRun UUID")
    component_run_id = models.CharField(max_length=100, blank=True, default="", help_text="Associated ComponentRun UUID")

    operation_type = models.CharField(max_length=50, choices=OPERATION_CHOICES, default='other', db_index=True)
    llm_model = models.CharField(max_length=100, default='google/gemini-3.8-flash', db_index=True)
    llm_provider = models.CharField(max_length=50, default='google')

    tokens_in = models.BigIntegerField(default=0, help_text="Prompt / Input tokens consumed")
    tokens_cached = models.BigIntegerField(default=0, help_text="Cached prompt tokens served from Context Cache (subset of tokens_in)")
    tokens_out = models.BigIntegerField(default=0, help_text="Completion / Thought / Output tokens consumed")
    total_tokens = models.BigIntegerField(default=0, help_text="Total tokens (in + out)")
    usd_cost = models.DecimalField(max_digits=12, decimal_places=6, default=0.000000, help_text="Financial cost in USD")
    eur_cost = models.DecimalField(max_digits=12, decimal_places=6, default=0.000000, help_text="Financial cost in EUR")
    exchange_rate_applied = models.DecimalField(max_digits=10, decimal_places=6, default=0.945000, help_text="USD->EUR rate applied")

    context_metadata = models.JSONField(blank=True, null=True, help_text="Optional execution details or parameters")
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        app_label = 'research_intelligence'
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['-timestamp']),
            models.Index(fields=['operation_type', '-timestamp']),
            models.Index(fields=['llm_model', '-timestamp']),
            models.Index(fields=['workspace_id_snapshot', '-timestamp']),
        ]

    def __str__(self):
        return f"{self.operation_type} | {self.llm_model} | {self.total_tokens:,} tok (€{self.eur_cost:.4f} / ${self.usd_cost:.4f}) at {self.timestamp:%Y-%m-%d %H:%M}"

    @classmethod
    def record_usage(
        cls,
        tokens_in: int,
        tokens_out: int,
        llm_model: str = "google/gemini-3.8-flash",
        llm_provider: str = "google",
        operation_type: str = "other",
        workspace=None,
        user=None,
        pipeline_run_id=None,
        component_run_id=None,
        usd_cost=None,
        eur_cost=None,
        exchange_rate_applied=None,
        context_metadata: dict = None,
        tokens_cached: int = 0
    ):
        """
        Creates an immutable LLMUsageRecord entry with automatic denormalization, USD and EUR cost calculation.
        """
        from decimal import Decimal
        from .workspace import Workspace
        from ..llm_providers.pricing import calculate_llm_cost_eur
        from ..services.exchange_rate_service import get_usd_to_eur_rate

        ws_obj = None
        ws_name = ""
        ws_id = ""

        if isinstance(workspace, Workspace):
            ws_obj = workspace
            ws_name = workspace.name or ""
            ws_id = str(workspace.id)
        elif isinstance(workspace, (str, uuid.UUID)):
            ws_id = str(workspace)
            try:
                ws_obj = Workspace.objects.filter(id=workspace).first()
                if ws_obj:
                    ws_name = ws_obj.name or ""
            except Exception:
                ws_obj = None

        user_obj = user if (user and hasattr(user, 'is_authenticated') and user.is_authenticated) else None
        user_name = user_obj.username if user_obj else ""

        p_in = int(tokens_in or 0)
        p_cached = int(tokens_cached or 0)
        p_out = int(tokens_out or 0)
        tot_tok = p_in + p_out

        rate = exchange_rate_applied if exchange_rate_applied is not None else get_usd_to_eur_rate()
        if usd_cost is None or eur_cost is None:
            calc_usd, calc_eur, rate = calculate_llm_cost_eur(
                llm_model, p_in, p_out, tokens_cached=p_cached, exchange_rate=rate
            )
            if usd_cost is not None:
                calc_usd = Decimal(str(usd_cost))
                calc_eur = (calc_usd * rate).quantize(Decimal("0.000001"))
        else:
            calc_usd = Decimal(str(usd_cost))
            calc_eur = Decimal(str(eur_cost))

        record = cls.objects.create(
            workspace=ws_obj,
            workspace_name_snapshot=ws_name,
            workspace_id_snapshot=ws_id,
            user=user_obj,
            user_username_snapshot=user_name,
            pipeline_run_id=str(pipeline_run_id or ""),
            component_run_id=str(component_run_id or ""),
            operation_type=operation_type,
            llm_model=llm_model,
            llm_provider=llm_provider,
            tokens_in=p_in,
            tokens_cached=p_cached,
            tokens_out=p_out,
            total_tokens=tot_tok,
            usd_cost=calc_usd,
            eur_cost=calc_eur,
            exchange_rate_applied=rate,
            context_metadata=context_metadata
        )

        logger.info(
            f"💎 [LLM USAGE LEDGER] Op: '{operation_type}' | Model: '{llm_model}' | "
            f"Tokens: {tot_tok:,} (In: {p_in:,}, Cached: {p_cached:,}, Out: {p_out:,}) | Cost: €{calc_eur:.5f} (${calc_usd:.5f}) | "
            f"Workspace: '{ws_name or ws_id or 'Global'}'"
        )
        return record


class DailyExchangeRate(models.Model):
    """
    Historical exchange rate ledger. Records daily reference conversion rates
    (e.g., from the European Central Bank / ECB) to guarantee deterministic financial reporting.
    """
    id = models.AutoField(primary_key=True)
    date = models.DateField(db_index=True, help_text="Date of exchange rate")
    from_currency = models.CharField(max_length=3, default='USD', db_index=True)
    to_currency = models.CharField(max_length=3, default='EUR', db_index=True)
    rate = models.DecimalField(max_digits=12, decimal_places=6, help_text="Multiplier: from_currency * rate = to_currency")
    source = models.CharField(max_length=50, default='ECB', help_text="Data source (e.g. ECB, Manual, System)")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'research_intelligence'
        unique_together = ('date', 'from_currency', 'to_currency')
        ordering = ['-date']

    def __str__(self):
        return f"{self.date}: 1 {self.from_currency} = {self.rate} {self.to_currency} ({self.source})"
