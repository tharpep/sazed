"""Automation shapes: a trigger (when), an action (what), and outputs (where results go)."""

from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.cron import CronTrigger as _ApsCron
from pydantic import BaseModel, Field, field_validator, model_validator

from app.policy import GatewayWrite, decide

DEFAULT_TIMEZONE = "America/New_York"


# Index = standard cron weekday number; cron allows both 0 and 7 for Sunday.
_DOW_NAMES = ["sun", "mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _cron_dow_to_names(field: str) -> str:
    """Standard cron numbers weekdays 0=Sunday, but APScheduler 3 numbers them 0=Monday (and
    from_crontab doesn't convert), so '1-5' would mean Tue-Sat. Day names mean the same to both,
    so rewrite numbers as names: '1-5' -> 'mon-fri', '0,6' -> 'sun,sat'."""

    def name(token: str) -> str:
        return _DOW_NAMES[int(token)] if token.isdigit() else token

    parts = []
    for part in field.split(","):
        base, slash, step = part.partition("/")
        if base != "*":
            base = "-".join(name(t) for t in base.split("-"))
        parts.append(base + slash + step)
    return ",".join(parts)


class CronSchedule(BaseModel):
    type: Literal["cron"] = "cron"
    cron: str = Field(..., description="5-field crontab, e.g. '0 8 * * 1-5'")
    timezone: str = DEFAULT_TIMEZONE

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"unknown timezone '{v}'") from e
        return v

    @model_validator(mode="after")
    def _valid_cron(self):
        self._trigger()  # raises ValueError on a bad expression
        return self

    def _trigger(self) -> _ApsCron:
        fields = self.cron.split()
        if len(fields) != 5:
            raise ValueError(f"invalid cron '{self.cron}': expected 5 fields")
        minute, hour, day, month, dow = fields
        try:
            return _ApsCron(
                minute=minute,
                hour=hour,
                day=day,
                month=month,
                day_of_week=_cron_dow_to_names(dow),
                timezone=ZoneInfo(self.timezone),
            )
        except (ValueError, IndexError) as e:
            raise ValueError(f"invalid cron '{self.cron}': {e}") from e

    def next_after(self, moment: datetime) -> datetime:
        """First fire time strictly after `moment`."""
        nxt = self._trigger().get_next_fire_time(None, moment + timedelta(seconds=1))
        if nxt is None:
            raise ValueError(f"cron '{self.cron}' never fires")
        return nxt

    def upcoming(self, start: datetime, count: int = 3) -> list[datetime]:
        times, moment = [], start
        for _ in range(count):
            moment = self.next_after(moment)
            times.append(moment)
        return times


class PromptAction(BaseModel):
    type: Literal["sazed_prompt"] = "sazed_prompt"
    prompt: str = Field(..., min_length=1, max_length=4000)


def check_gateway_call(method: str, path: str) -> None:
    """Raise ValueError unless this is a gateway path whose method the policy allows."""
    if not path.startswith("/") or "://" in path or ".." in path:
        raise ValueError("path must be a gateway path like '/homelab/services'")
    decision = decide(GatewayWrite(method, path))
    if decision.verdict != "allow":
        raise ValueError(decision.reason)


class GatewayAction(BaseModel):
    type: Literal["gateway_call"] = "gateway_call"
    method: Literal["GET", "POST"] = "GET"
    path: str = Field(..., min_length=1, max_length=300)
    body: dict | None = None

    @model_validator(mode="after")
    def _safe_path(self):
        check_gateway_call(self.method, self.path)
        return self


class JobAction(BaseModel):
    """Run a worker job directly (plans/07): research, a second opinion, or a code task.

    Deterministic: no Sazed turn decides anything; the job runs with this exact input. Change
    tasks still wait for Pryce's approval in the console before they start.
    """

    type: Literal["job"] = "job"
    kind: Literal["research", "second_opinion", "code_task"]
    # The question (research), the thing to judge (second_opinion) or the instruction (code_task)
    input: str = Field(..., min_length=3, max_length=8000)
    depth: Literal["quick", "deep"] = "quick"
    save_to_kb: bool = False
    repo: str | None = Field(None, max_length=200)
    mode: Literal["review", "change"] = "review"

    @model_validator(mode="after")
    def _repo_for_code(self):
        if self.kind == "code_task" and not self.repo:
            raise ValueError("code_task automations need a repo")
        return self


class AgentAction(BaseModel):
    """A multi-step agent run by the step runner (app/agents, plans/12): the daily scout that
    files new ideas, the weekly triage that ranks them, or the weekly architecture map check.
    Code does every step it can; models only judge and write."""

    type: Literal["agent"] = "agent"
    name: Literal["scout", "triage", "map"]
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _scout_params(self):
        if self.name == "scout" and "max_ideas" in self.params:
            max_ideas = self.params["max_ideas"]
            if not isinstance(max_ideas, int) or not 1 <= max_ideas <= 5:
                raise ValueError("scout max_ideas must be a whole number from 1 to 5")
        return self


Action = Annotated[
    PromptAction | GatewayAction | JobAction | AgentAction, Field(discriminator="type")
]


class PushoverOutput(BaseModel):
    title: str | None = Field(None, max_length=100, description="Defaults to the automation name")


class JournalOutput(BaseModel):
    category: Literal["career", "personal"] = "personal"
    subcategory: str = Field("Automations", min_length=1, max_length=100)


class Outputs(BaseModel):
    pushover: PushoverOutput | None = None
    journal: JournalOutput | None = None
    # Sazed may answer NOTHING on a quiet day; the run is then 'skipped' and nothing is sent.
    skip_if_nothing: bool = False


class AutomationCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field("", max_length=1000)
    enabled: bool = True
    trigger: CronSchedule
    action: Action
    outputs: Outputs = Outputs()
    created_by: Literal["console", "sazed", "claude"] = "console"


class AutomationUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    description: str | None = Field(None, max_length=1000)
    enabled: bool | None = None
    trigger: CronSchedule | None = None
    action: Action | None = None
    outputs: Outputs | None = None


class SchedulePreview(BaseModel):
    cron: str
    timezone: str = DEFAULT_TIMEZONE
