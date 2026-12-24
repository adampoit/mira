# pyright: standard

"""Provider selection for Mira's review pipeline."""

from __future__ import annotations

from mira.config import MiraConfig
from mira.llm import create_llm
from mira.llm.base import LLMProviderProtocol


def create_review_llms(
    config: MiraConfig,
) -> tuple[LLMProviderProtocol, LLMProviderProtocol]:
    """Create the review and indexing providers used by the existing pipeline."""
    from mira.dashboard.models_config import llm_config_for

    review_config = llm_config_for("review", config.llm)
    indexing_config = llm_config_for("indexing", config.llm)
    return create_llm(review_config), create_llm(indexing_config)
