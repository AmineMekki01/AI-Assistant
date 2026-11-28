"""Memory subsystem - intelligent extraction, retrieval, and lifecycle management.

Exports:
    remember_new_facts - Save durable facts from a finished turn (LLM, deduped)
    smart_recall - Semantic retrieval with ranking and context
    should_prime_memory - Check if task warrants memory priming

Usage:
    from app.memory import remember_new_facts, smart_recall
"""

from .extractor import remember_new_facts
from .retrieval import smart_recall, should_prime_memory

__all__ = ["remember_new_facts", "smart_recall", "should_prime_memory"]
