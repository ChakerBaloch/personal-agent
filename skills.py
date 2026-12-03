"""Skills: reusable instructions that the agent's steps load.

Each skill is a Markdown file in skills/. A step composes the skills it needs into its
Gemini instruction, so each skill is written once and applied wherever it matters:

    Read the source   engineering reasoning, evidence verification
    Write the post    simplification, audience, engineering reasoning, intent preservation
    Verify the post   intent preservation, evidence verification
    Review the post   critical editorial review, plus every writing skill, scored below
    Suggest a visual  technical visualization
    Answer questions  simplification, audience, evidence verification
"""
from functools import cache
from pathlib import Path


SKILLS_DIR = Path(__file__).with_name("skills")

SIMPLIFICATION = "technical-simplification"
INTENT = "original-intent-preservation"
REASONING = "engineering-reasoning"
EVIDENCE = "evidence-verification"
AUDIENCE = "audience-aware-communication"
VISUALIZATION = "technical-visualization"
REVIEW = "critical-editorial-review"

# Quality evaluation framework: key -> (criterion, weight). Weights sum to 1.
QUALITY_CRITERIA = {
    "intent": ("Original intent preservation", 0.20),
    "accuracy": ("Technical accuracy", 0.20),
    "clarity": ("Clarity and accessibility", 0.20),
    "depth": ("Engineering depth", 0.15),
    "originality": ("Originality and insight", 0.10),
    "evidence": ("Evidence and credibility", 0.10),
    "presentation": ("Presentation and formatting", 0.05),
}
PASS_SCORE = 8.0  # Weighted score out of 10 a draft needs to pass review.
PASS_FLOOR = {"intent": 8, "accuracy": 8}  # Criteria that must pass on their own.


class SkillError(RuntimeError):
    pass


@cache
def load(name: str) -> str:
    path = SKILLS_DIR / f"{name}.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        raise SkillError(f"Missing skill file skills/{name}.md.") from None


def compose(*names: str) -> str:
    """Join skills into one instruction block."""
    return "Apply these skills.\n\n" + "\n\n".join(load(name) for name in names)


def clamp_score(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return min(max(float(value), 0.0), 10.0)


def weighted_score(scores: dict) -> float:
    """Compute the weighted score in code rather than trusting the model's arithmetic."""
    return round(sum(weight * clamp_score(scores.get(key)) for key, (_, weight) in QUALITY_CRITERIA.items()), 1)


def passes(scores: dict) -> bool:
    return weighted_score(scores) >= PASS_SCORE and all(
        clamp_score(scores.get(key)) >= floor for key, floor in PASS_FLOOR.items()
    )


def criteria_list() -> str:
    return "\n".join(f"- {key}: {label} ({weight:.0%})" for key, (label, weight) in QUALITY_CRITERIA.items())
