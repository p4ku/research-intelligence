import logging
from decimal import Decimal
from celery import shared_task
from django.utils import timezone

logger = logging.getLogger(__name__)


@shared_task(name="research_intelligence.tasks.auxiliary.quota_reset.reset_monthly_workspace_quotas_task")
def reset_monthly_workspace_quotas_task():
    """
    Idempotent periodic task (scheduled via Celery Beat) that resets monthly
    token and USD counters for any Workspace whose quota_reset_month is behind
    the current UTC YYYY-MM billing month.
    """
    from research_intelligence.models.workspace import Workspace

    current_ym = timezone.now().strftime("%Y-%m")
    updated_count = Workspace.objects.exclude(quota_reset_month=current_ym).update(
        tokens_in_consumed_this_month=0,
        tokens_out_consumed_this_month=0,
        tokens_consumed_this_month=0,
        usd_spent_this_month=Decimal("0.0000"),
        quota_reset_month=current_ym,
    )
    if updated_count:
        logger.info(
            f"🔄 [MONTHLY QUOTA RESET TASK] Reset monthly quota counters for {updated_count} workspace(s) -> period {current_ym}."
        )
    return {"reset_count": updated_count, "billing_month": current_ym}
