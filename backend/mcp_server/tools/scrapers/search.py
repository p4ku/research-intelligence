import json
import uuid
from django.core.serializers.json import DjangoJSONEncoder
from research_intelligence.models import Scraper
from research_intelligence.services import (
    check_workspace_access,
    preview_search_query,
    list_workspace_papers,
)


def preview_search_query_logic(
    user,
    provider: str,
    search_query: str,
    limit: int = 10,
    start_date: str = None,
    end_date: str = None,
    n_last_days: int = None,
    workspace_id: str = None,
    api_key: str = None,
    extra_n_days: int = 0,
) -> str:
    """Executes a live search query against a scientific provider (arXiv, OpenAlex, Lens.org, Google Patents) without downloading PDFs or storing DB runs."""
    valid_providers = [choice[0] for choice in Scraper.PROVIDER_CHOICES]
    if provider not in valid_providers:
        return f"Error: Invalid provider '{provider}'. Must be one of: {valid_providers}"

    if not search_query or not search_query.strip():
        return "Error: search_query is required."

    try:
        payload = preview_search_query(
            provider=provider,
            search_query=search_query,
            limit=limit,
            start_date=start_date,
            end_date=end_date,
            n_last_days=n_last_days,
            api_key=api_key,
            workspace_id=workspace_id,
            extra_n_days=extra_n_days,
        )
        return json.dumps(payload, indent=2, cls=DjangoJSONEncoder)
    except Exception as e:
        return f"Error previewing scraper query: {e}"



def list_papers_logic(user, workspace_id: str, pipeline_run_id: str = None, limit: int = 2000) -> str:
    """
    List fetched paper records for a workspace (optionally filtered by pipeline_run_id).
    Returns title, authors, DOI, abstract, source_url (canonical external link), paths, dual screening reasonings, benchmark flags, and signal score.
    """
    workspace, membership, error = check_workspace_access(user, workspace_id)
    if error:
        return error

    if pipeline_run_id:
        try:
            uuid.UUID(pipeline_run_id)
        except ValueError:
            return f"Error: '{pipeline_run_id}' is not a valid UUID format."

    results = list_workspace_papers(
        user=user,
        workspace_id=str(workspace.id),
        pipeline_run_id=pipeline_run_id,
        limit=limit
    )
    if not results:
        return json.dumps({"message": f"No papers found for workspace '{workspace.name}'."}, indent=2)

    return json.dumps(results, indent=2, cls=DjangoJSONEncoder)

