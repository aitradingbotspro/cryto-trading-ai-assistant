"""
Emotion detector: revenge trading, overtrading, size increase after loss.
"""
from .behavior_model import detect_emotional_patterns
from .crowd_attention import check_crowd_attention

__all__ = ["detect_emotional_patterns", "check_crowd_attention"]
