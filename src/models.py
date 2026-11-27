from dataclasses import dataclass
from datetime import datetime


@dataclass
class BugReport:
    id: int
    title: str
    description: str
    product: str
    component: str
    created_at: datetime

    @property
    def text(self) -> str:
        return f"{self.title}\n\n{self.description}"


@dataclass
class DuplicateLabel:
    query_id: int
    target_id: int
