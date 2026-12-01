"""SITREP quality evaluation (deterministic regression gate)."""

from sitrep_eval.harness import (  # noqa: F401
    PASS_SCORE,
    Check,
    Report,
    evaluate,
    evaluate_dir,
    evaluate_file,
    extract_sources,
    extract_text,
)

__all__ = [
    "PASS_SCORE",
    "Check",
    "Report",
    "evaluate",
    "evaluate_dir",
    "evaluate_file",
    "extract_sources",
    "extract_text",
]
