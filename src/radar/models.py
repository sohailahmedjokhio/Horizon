"""Data exchanged between the radar stages and stored in its report archive."""

from pydantic import BaseModel, ConfigDict, Field

CRITERIA = {
    "originality": 0.25,
    "usefulness": 0.15,
    "technical_innovation": 0.15,
    "market_potential": 0.15,
    "timeliness": 0.10,
    "evidence": 0.10,
    "buildability": 0.10,
}


class Discovery(BaseModel):
    """A collected item. Links and numbers come from sources, never from the model."""

    id: str
    name: str
    url: str
    source: str
    text: str = ""
    kind: str = "other"  # project, ai_tool, technology or other
    score: float = 0.0
    criteria: dict[str, int] = Field(default_factory=dict)
    reason: str = ""
    # Verified evidence
    repo: str | None = None
    stars: int | None = None
    stack: list[str] = Field(default_factory=list)
    status_facts: str = ""
    page_text: str = ""
    page_verified: bool = False
    development: str = ""  # Why a previously covered project is back
    # Written by the model from the evidence above
    what: str = ""
    problem: str = ""
    why: str = ""
    status: str = ""


class Opportunity(BaseModel):
    title: str
    problem: str
    solution: str
    customers: str
    business_model: str
    why: str
    inspired_by: list[str] = Field(default_factory=list)


class Technology(BaseModel):
    name: str
    what: str
    why: str
    opportunities: str
    evidence: list[str] = Field(min_length=1)


class Insights(BaseModel):
    opportunities: list[Opportunity]
    technologies: list[Technology]
    top_id: str
    top_reason: str


class Reference(BaseModel):
    name: str
    url: str


class Report(BaseModel):
    """Everything needed to render a day again. Contains no private data."""

    model_config = ConfigDict(extra="forbid")

    date: str
    collected: int
    evaluated: int
    failed_sources: list[str] = Field(default_factory=list)
    projects: list[Discovery]
    tools: list[Discovery]
    github: list[Discovery]
    opportunities: list[Opportunity]
    technologies: list[Technology]
    top: Discovery
    top_reason: str
    references: dict[str, Reference] = Field(default_factory=dict)

    @property
    def discoveries(self) -> list[Discovery]:
        return [*self.projects, *self.tools, *self.github]
