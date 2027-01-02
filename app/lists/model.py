"""One cheap model call for lists, answered as one JSON object."""

import json

import anthropic

from app.agent.client import get_client, model_params, schedule_llm_log
from app.agent.json_utils import strip_json_fence
from app.config import settings
from app.notes.filing import FilerError, FilerUsage
from app.pricing import estimate_cost_usd


def is_down(exc: anthropic.APIError) -> bool:
    """Whether the model could not be reached, rather than refusing what it was sent."""
    if isinstance(exc, anthropic.APIConnectionError | anthropic.RateLimitError):
        return True
    return isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500


async def ask(
    name: str, system: str, content: str, schema: dict, max_tokens: int
) -> tuple[dict, FilerUsage]:
    """Ask the small model and return its JSON object and what the call cost."""
    resp = await get_client().messages.create(
        model=settings.haiku_model,
        **model_params(settings.haiku_model),
        max_tokens=max_tokens,
        output_config={"format": {"type": "json_schema", "schema": schema}},
        system=system,
        messages=[{"role": "user", "content": content}],
    )
    if settings.llm_cost_tracking:
        schedule_llm_log(None, None, settings.haiku_model, name, resp)
    usage = getattr(resp, "usage", None)
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    cost = estimate_cost_usd(settings.haiku_model, input_tokens, output_tokens)
    if getattr(resp, "stop_reason", None) == "max_tokens":
        raise FilerError("the answer was cut off")
    answer = next((block.text for block in resp.content if block.type == "text"), None)
    if answer is None:
        raise FilerError("the model returned no text")
    try:
        data = json.loads(strip_json_fence(answer))
    except ValueError as exc:
        raise FilerError("answer is not JSON") from exc
    if not isinstance(data, dict):
        raise FilerError("answer is not a JSON object")
    return data, FilerUsage(input_tokens, output_tokens, cost)
