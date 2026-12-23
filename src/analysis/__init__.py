"""Analysis boundary: LLM JSON contract, classifiers, and the review engine."""

from src.analysis.classify.classifier import (
    ClassificationOutcome,
    HubClassifier,
    StubClassifier,
    TracedClassifier,
    build_stage2_classifier,
)
from src.analysis.classify.contract import AnalysisResult, ContractError, parse_analysis
from src.analysis.scanning.pipeline import ScanOutcome, scan

__all__ = [
    "AnalysisResult",
    "ContractError",
    "parse_analysis",
    "TracedClassifier",
    "ClassificationOutcome",
    "StubClassifier",
    "HubClassifier",
    "build_stage2_classifier",
    "ScanOutcome",
    "scan",
]
