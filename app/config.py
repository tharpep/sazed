"""Application configuration via pydantic-settings."""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # App
    debug: bool = False
    allowed_origins: list[str] = ["https://sazed-frontend.vercel.app", "http://localhost:3000", "http://localhost:3001"]
    # API key (optional): if set, required on all routes except /health
    api_key: str = ""

    # Upstream gateway — single URL, single key for all integrations
    gateway_url: str = ""
    gateway_api_key: str = ""
    kokoro_tts_url: str = "http://192.168.50.117:8880/v1"
    fish_audio_api_key: str = ""
    default_tts_engine: str = "kokoro"
    default_tts_voice: str = "am_adam"
    # Fish speaks first when chosen; any error or no first byte within
    # fish_first_byte_timeout_seconds sends that reply to Kokoro, and a 5xx, 429, timeout or
    # connection error also rests Fish for new replies for fish_rest_seconds. "normal" latency
    # measured ~1.1 s to first audio against ~0.25 s for "balanced", so never make it the default.
    fish_tts_model: str = "drama-3"
    fish_tts_latency: Literal["low", "balanced", "normal"] = "balanced"
    fish_first_byte_timeout_seconds: float = 1.5
    # How long a request waits for a free Fish slot before that reply goes to Kokoro.
    fish_slot_wait_seconds: float = 1.0
    fish_rest_seconds: float = 300.0
    # Fish limits concurrent requests per account; pay-as-you-go allows 5
    # (docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits).
    fish_max_concurrent: int = Field(default=5, ge=1)
    whisper_stt_url: str = "http://192.168.50.117:8008/v1"
    whisper_stt_prompt: str = "Hey Sazed, Pryce."
    whisper_stt_model: str = "systran/faster-whisper-base.en"
    # Optional first-try speech-to-text engine with the same OpenAI-style API (e.g. Parakeet);
    # empty means Whisper only. On error or timeout the request falls back to Whisper; a timeout
    # also skips the primary for stt_primary_cooloff_seconds so a stuck engine costs one wait.
    # Widen the Display's wake match before setting it: Parakeet writes "Sazd" for "Sazed".
    stt_primary_url: str = ""
    stt_primary_model: str = ""
    stt_primary_timeout_floor_seconds: float = 5.0
    stt_primary_cooloff_seconds: float = 300.0

    # Anthropic
    anthropic_api_key: str = ""
    # Automations v2 scheduler (app/automations/runner.py); off = rows stay but nothing fires
    automations_scheduler: bool = True
    # Pushover when an automation run errors or stops at an approval gate, regardless of
    # its outputs (app/automations/runner.py:_alert).
    automation_alerts: bool = True

    # Worker jobs (plans/07, app/jobs/). The sazed-worker container authenticates with
    # X-Worker-Key; empty disables the worker API (as on GCP).
    worker_key: str = ""
    claude_usage_key: str = ""
    # Models the worker may run, per agent (allowlist: anything else is refused, no Fable).
    agy_models: list[str] = [
        "gemini-3.8-flash-high",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-low",
        "claude-sonnet-4-6",
        "claude-opus-4-6-thinking",
        "gpt-oss-120b-medium",
    ]
    claude_models: list[str] = ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"]
    # Jobs per agent per rolling 24h; protects the subscriptions for Pryce's own use (Claude Pro).
    jobs_daily_cap_agy: int = 20
    jobs_daily_cap_claude: int = 5
    # Bake-off arms (requested_by bakeoff:*) have their own cap, so comparing models can't eat
    # the quota real jobs use (My-AI plans/14).
    jobs_daily_cap_bakeoff: int = 12
    research_wait_seconds: int = 60  # how long the research tool waits before handing back a job id
    # Stuck-run reaper (app/jobs/reaper.py). Grace plus interval must stay under five minutes, so
    # a dead run leaves `running` within that. Workers beat every 20 s, dispatch tasks every 30 s.
    job_heartbeat_grace_s: int = 120
    dispatch_heartbeat_grace_s: int = 150
    reaper_interval_s: int = 60
    # Claude Code sessions (app/sessions/). Hooks report only on activity, so a session waiting
    # on Pryce (idle) is quiet by design. Past these a running or idle session reads "not heard
    # from", computed on read, never reaped.
    session_running_silent_s: int = 900
    session_idle_silent_s: int = 86_400
    # How far back GET /sessions, /board/command and the cards' session links look.
    session_live_hours: int = 24
    # Which agent runs a review task, by who asked (ai-context research/agent-stack.md, D1):
    # automatic PR reviews from the GitHub webhook go to agy; any source not listed runs Claude.
    review_agent_by_source: dict[str, str] = {"webhook": "agy"}
    # The model a job gets when its agent is not its registry profile's engine (a review moved to
    # agy above). Pryce's call (2026-10-18): Gemini 3.8 Flash at its highest effort suits research
    # best; the effort is part of the model id, and agy rejects a conflicting --effort.
    default_model_by_engine: dict[str, str] = {
        "agy": "gemini-3.8-flash-high",
        "claude": "claude-sonnet-5-5",
    }
    enable_pr_auto_reviews: bool = False
    # Repos Sazed never runs code tasks on (dormant; the gateway's bot refuses them too).
    code_task_excluded_repos: list[str] = [
        "tharpep/Trusted-Model-Registry",
        "tharpep/gotenberg-fork",
    ]

    # Scout and triage agents (app/agents/scout.py, app/backlog/pipelines.py; plans/07 9b, 12)
    # Repos the scout thinks about and approved ideas may target
    scout_repos: list[str] = [
        "tharpep/sazed",
        "tharpep/api-gateway",
        "tharpep/knowledge-base",
        "tharpep/sazed-frontend",
        "tharpep/sazed-worker",
        "tharpep/sazed-mcp",
    ]
    # Generates on Gemini; filters and ranks on a different family so one model's blind spots
    # don't decide both steps.
    scout_research_model: str = "gemini-3.8-flash-high"
    scout_judge_model: str = "claude-opus-4-6-thinking"
    scout_max_ideas: int = 3
    backlog_stale_days: int = 30

    # Public architecture map for the portfolio (app/activity/public_map.py): Upstash Redis REST
    # URL and a write token. Empty = publisher off.
    public_map_redis_url: str = ""
    public_map_redis_token: str = ""
    public_map_key: str = "homelab:map"

    # Monthly Anthropic API spend alert (app/spend_alert.py). Month-to-date cost from llm_calls
    # past this many USD sends one Pushover per step; empty or 0 = off. Steps are percents of the
    # limit, e.g. [75, 100] for an early warning plus the limit itself. A string so an empty
    # env var is valid; spend_alert.monthly_limit() parses it.
    spend_alert_monthly_usd: str = ""
    spend_alert_steps_pct: list[int] = [100]
    spend_alert_timezone: str = "America/New_York"

    # Per-model request settings (thinking, effort) live in agent/client.py:model_params
    # Routing (plans/11 phase 1): Sonnet is the front door for every chat turn, Opus takes a
    # turn over on request_escalation and runs the think loop, Haiku does background calls.
    haiku_model: str = "claude-haiku-5-5"
    sonnet_model: str = "claude-sonnet-5-5"
    opus_model: str = "claude-opus-5-5"

    # Postgres (Cloud SQL or local)
    database_url: str = ""

    # KB ingestion
    # DEPRECATED: no longer read anywhere. Session-summary KB ingestion now goes
    # through a direct /kb/ingest/text call (see session_kb_ingest_enabled below),
    # not a Drive-write-then-sync round-trip — kept here, not deleted, since it's
    # still a real Drive folder ID that may be referenced by other tooling.
    conversations_folder_id: str = "109Nh8yA11PpQ4iWbJ6LHGIL-2roCn5Ok"  # Drive folder ID for Knowledge Base/Conversations/

    # Feature flags
    session_summarization: bool = True  # Generate agent_memory summary after each session
    session_kb_ingest_enabled: bool = True  # Ingest each session's structured summary into the KB
    idle_session_hours: int = 2  # Process a chat session (memory, KB) once idle this long
    notes_sweep_seconds: int = 0  # File inbox notes this often; 0 leaves the sweep off
    notes_sweep_batch: int = 20  # Notes per sweep, so a backlog or an outage stays bounded

    # Context window
    session_window_size: int = 15  # Recent messages to keep verbatim; older messages are compressed

    # Memory
    memory_facts_per_type_limit: int = 15  # Max facts per fact_type injected into the prompt

    # Agent loop
    agent_max_turns: int = 20  # Maximum tool-call turns per request (AGENT_MAX_TURNS in .env)
    turn_timeout_seconds: int = 300  # Max seconds per LLM call before timing out (TURN_TIMEOUT_SECONDS in .env)

    # Tool result cache
    tool_cache_ttl_seconds: int = 60  # TTL for read-only tool result cache (TOOL_CACHE_TTL_SECONDS in .env)

    # Write tools: a session that used at least procedure_min_write_tools of these (and no
    # errors) gets a procedure proposal. The name predates routing; it no longer picks models.
    sonnet_write_tools: list[str] = [
        # Calendar
        "create_event", "update_event", "delete_event",
        # Tasks
        "create_task", "update_task", "delete_task", "create_task_list", "rename_task_list",
        # Email
        "draft_email",
        # Drive
        "create_file", "update_file", "delete_file", "create_folder",
        "append_to_file", "move_file", "copy_file", "copy_file_from_github",
        # Sheets
        "create_spreadsheet", "write_sheet", "append_sheet_rows", "clear_sheet_range",
        # GitHub
        "create_issue", "update_issue", "create_pr", "add_issue_comment", "add_pr_comment",
        # Knowledge base — mutates the index the agent itself retrieves from
        "delete_kb_source", "ingest_text", "ingest_url",
        # Finance — precision matters for figures/dates
        "add_balance", "correct_balance", "add_account", "update_account",
        "add_recurring_charge", "update_recurring_charge", "delete_recurring_charge",
        "add_income_source", "delete_income",
        # Journal — precision matters for dates/contributions
        "create_journal_entry", "update_journal_entry", "delete_journal_entry",
        "sync_journal_to_kb",
    ]

    # Security: prompt-injection hardening
    confirmation_required: bool = True
    sensitive_tools: list[str] = [
        # Worker code tasks spend Claude Pro limits and (later) open PRs
        "delegate_code_task", "resume_job",
        "draft_email", "send_email", "reply_to_email",
        "delete_event", "delete_task", "delete_file",
        "delete_kb_source", "delete_journal_entry", "delete_recurring_charge",
        "delete_income",
        # Homelab power actions: confirmed via pending_actions before Proxmox ever sees them
        "restart_container", "start_container",
        "delete_automation",
    ]
    untrusted_content_tools: list[str] = [
        "get_email", "list_emails", "search_emails", "read_file", "fetch_url",
        "web_search", "aggregate_search", "search_knowledge_base", "get_kb_index",
        "read_kb_source", "get_github_file", "search_code", "search_places",
    ]
    email_recipient_allowlist: list[str] = []  # empty = allow all

    # Procedural memory
    procedural_memory_enabled: bool = True
    procedure_min_write_tools: int = 2   # min write tools in a session to propose a procedure
    max_procedures_in_prompt: int = 3

    # Observability — LLM cost/token tracking
    llm_cost_tracking: bool = True

    # Observability — error tracking (Sentry). Empty DSN = fully disabled, no-op;
    # nothing to configure unless/until a Sentry project exists.
    sentry_dsn: str = ""
    sentry_traces_sample_rate: float = 0.1

    # Reflection loop
    reflection_enabled: bool = True
    max_lessons_per_session: int = 2


settings = Settings()
