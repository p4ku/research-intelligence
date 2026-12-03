"""
Modular Django Models package for Schwarz Research Intelligence.
Preserves 100% backwards compatibility by re-exporting all models and helper classes.
"""

from .workspace import (
    Workspace,
    Subscriber,
    Scraper,
    WorkspaceMember,
    APIKey,
)
from .pipeline import (
    PipelineRun,
    ResearchAgentProcess,
    ComponentRun,
)
from .paper import (
    DocumentRegistry,
    Paper,
    PaperMetric,
)
from .extraction import (
    ExtractionDefinition,
    Extraction,
    HITLCorrection,
)
from .report import (
    NarrativeReport,
)
from .audit import (
    UserActivityLog,
    LLMUsageRecord,
    DailyExchangeRate,
)
from .schedule import (
    WorkflowSchedule,
)
from .star import (
    Star,
)
from .comment import (
    PaperComment,
    PaperCommentReaction,
)

# Re-export ejected Chat application models for backwards compatibility
from chat.models import PaperChatSession, PaperChatMessage

__all__ = [
    "Workspace",
    "Subscriber",
    "Scraper",
    "WorkspaceMember",
    "APIKey",
    "WorkflowSchedule",
    "PipelineRun",
    "ResearchAgentProcess",
    "ComponentRun",
    "DocumentRegistry",
    "Paper",
    "PaperMetric",
    "ExtractionDefinition",
    "Extraction",
    "HITLCorrection",
    "NarrativeReport",
    "UserActivityLog",
    "LLMUsageRecord",
    "DailyExchangeRate",
    "PaperChatSession",
    "PaperChatMessage",
    "Star",
    "PaperComment",
    "PaperCommentReaction",
]

