"""Viral content discovery pipeline.

Collects short-form video content (Instagram Reels + TikTok) via Apify, normalizes it
into one schema, scores it for virality-within-a-niche, stores it, and emits a ranked
digest. See ../plan.md (spec) and ../roadmap.md (build order).
"""

from pipeline.config import Config, ConfigError, load_config

__all__ = ["Config", "ConfigError", "load_config"]
