"""Config schemas. They validate parsed JSON and never read files."""
from typing import Annotated, Literal, Union
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .domain import ScheduledPost

NAME_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
Name = Annotated[str, Field(pattern=NAME_PATTERN)]
NonEmpty = Annotated[str, Field(min_length=1)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False, hide_input_in_errors=True)


class Targets(Strict):
    topics: list[NonEmpty] = Field(min_length=1)
    profiles: list[NonEmpty] = Field(min_length=1)


class Collect(Strict):
    type: Literal["collect"]
    posts_per_profile: int = Field(ge=1, le=100)
    max_age_hours: float = Field(gt=0)


class Score(Strict):
    type: Literal["score"]
    prompt_file: NonEmpty
    min_score: float = Field(ge=0, le=1)


class Choose(Strict):
    type: Literal["choose"]
    max_likes: int = Field(ge=0)
    max_replies: int = Field(ge=0)


class Draft(Strict):
    type: Literal["draft"]
    prompt_file: NonEmpty
    max_chars: int = Field(260, ge=1)
    allow_links: bool = False


class Propose(Strict):
    type: Literal["propose"]


Step = Annotated[Union[Collect, Score, Choose, Draft, Propose], Field(discriminator="type")]


class Flow(Strict):
    accounts: list[Name] = Field(min_length=1)
    run_at: list[Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]] = Field(default_factory=list)
    timezone: str
    steps: list[Step]

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ValueError, KeyError, OSError):
            raise ValueError("unknown timezone") from None
        return value

    @field_validator("accounts")
    @classmethod
    def _unique_accounts(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("accounts repeat")
        return value

    @model_validator(mode="after")
    def _step_order(self):
        order = ["collect", "score", "choose", "draft", "propose"]
        names = [step.type for step in self.steps]
        if "draft" not in names:
            order.remove("draft")
            if any(step.type == "choose" and step.max_replies for step in self.steps):
                raise ValueError("draft is required when max_replies is above 0")
        if names != order:
            raise ValueError("steps must be collect, score, choose, draft, propose, each once")
        return self

    def step(self, kind: str):
        return next((step for step in self.steps if step.type == kind), None)


class Generate(Strict):
    prompt_file: NonEmpty
    topic: str | None = None
    max_chars: int = Field(260, ge=1)
    allow_links: bool = False


class PostEntry(Strict):
    id: Name
    account: Name
    at: AwareDatetime
    text: NonEmpty | None = None
    generate: Generate | None = None

    @model_validator(mode="after")
    def _one_source(self):
        if (self.text is None) == (self.generate is None):
            raise ValueError("exactly one of text and generate is required")
        return self

    def to_domain(self) -> ScheduledPost:
        extra = self.generate.model_dump() if self.generate else {}
        return ScheduledPost(self.id, self.account, self.at, self.text, **extra)


class Schedule(Strict):
    posts: list[PostEntry]

    @model_validator(mode="after")
    def _unique(self):
        if len({post.id for post in self.posts}) != len(self.posts):
            raise ValueError("post ids repeat")
        texts = [(post.account, post.text) for post in self.posts if post.text is not None]
        if len(set(texts)) != len(texts):
            raise ValueError("the same account and text appear twice")
        return self


class FarmSettings(Strict):
    profiles_data_dir: NonEmpty = "cpm/data"
    poll_seconds: float = Field(30, gt=0)
    max_late_hours: float = Field(2, gt=0)
    approval_ttl_hours: float = Field(24, gt=0)
    max_unknown_outcomes: int = Field(3, ge=1)
    max_post_chars: int = Field(280, ge=1)  # a ready text from posts.json; raise for a longer-post account
    e2e_text: NonEmpty = "Automated check of my own posting tool"
