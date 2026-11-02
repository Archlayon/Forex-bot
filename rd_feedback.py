"""Minimal R&D feedback loop adapted from RD-Agent."""

from dataclasses import dataclass


@dataclass
class ExperimentResult:
    hypothesis: str
    score: float
    accepted: bool


def evaluate_hypothesis(hypothesis: str, score: float, baseline: float) -> ExperimentResult:
    return ExperimentResult(hypothesis=hypothesis, score=score, accepted=score > baseline)
