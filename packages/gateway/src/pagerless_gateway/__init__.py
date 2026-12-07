"""OpenAI-compatible gateway: model routing, fallback, semantic cache and rate limits.

Every model call in Pagerless goes through this service, so cost, caching, limits and
tracing live in one place instead of in each caller.
"""
