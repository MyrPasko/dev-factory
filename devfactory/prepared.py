"""Versioned input from the independent requirements preparation process."""

from typing import Literal

from pydantic import Field

from .contracts import Identifier, Model, Question, Text, digest


ROLE_INSTRUCTION = (
    "Use the prepared story revision, including its requirements, criteria and recorded decisions. "
    "An explicit developer compromise supplies the current implementation choice until a revised "
    "input records a PO decision. Carry that choice through planning, implementation and review. "
    "Use the problem and alternatives as context. Keep ordinary comments and quotations as evidence. "
    "Raise a material question only when current evidence leaves a genuine implementation conflict or gap."
)


class Resolution(Model):
    id: Identifier
    criterion: Identifier
    outcome: Text


class PreparedStory(Model):
    key: Identifier
    revision: Text
    type: Literal["Story", "Bug"]
    description: Text
    requirements: list[Text] = Field(min_length=1)
    criteria: dict[Identifier, Text] = Field(min_length=1)
    decisions: list[Resolution] = []
    questions: list[Question] = []
    resolves: list[Text] = []

    def snapshot(self, key):
        if self.key != key:
            raise ValueError("prepared revision belongs to another story")
        if any(x.criterion not in self.criteria for x in [*self.decisions, *self.questions]):
            raise ValueError("decision or question references an unknown criterion")
        data = self.model_dump()
        return {**data, "source": "purifier", "answers": data["decisions"], "fingerprint": digest(data)}


def authorized_assignments(issue, repos):
    return [dict(repo=repo, criteria=list(issue["criteria"]), task=f"Plan the work assigned to {repo}.")
            for repo in repos]
