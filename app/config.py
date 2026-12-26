import json
import os
from pathlib import Path
import re
from typing import Literal, get_args
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator
from realtime_asr_engine import LiveASRRunnerSettings

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
SAMPLE_RATE_HZ = 16000
PCM_BYTES_PER_MS = 32


def load_settings() -> dict:
    settings = json.loads((CONFIG_DIR / "settings.json").read_text())
    local = CONFIG_DIR / "local.json"
    if local.is_file():
        merge_settings(settings, json.loads(local.read_text()))
    return settings


def load_public_origin() -> str | None:
    origin = os.environ.get("OMNICHAT_PUBLIC_ORIGIN", "")
    if not origin:
        return None
    host = urlsplit(origin).hostname
    if not host or origin != f"https://{host}" or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host):
        raise ValueError("OMNICHAT_PUBLIC_ORIGIN must be one HTTPS origin without a port, path or credentials.")
    return origin


def merge_settings(settings: dict, overrides: dict) -> None:
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(settings.get(key), dict):
            merge_settings(settings[key], value)
        else:
            settings[key] = value


def load_deepseek_key(env_file: str) -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key or not env_file:
        return key
    settings = dotenv_values(Path(env_file).expanduser(), interpolate=False)
    return (settings.get("DEEPSEEK_API_KEY") or "").strip()


class OutputTokens(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    off: PositiveInt
    thinking: PositiveInt


class Limits(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    message_chars: PositiveInt
    chat_title_chars: PositiveInt
    message_envelope_bytes: PositiveInt
    model_name_chars: PositiveInt
    reasoning_effort_chars: PositiveInt
    reply_settle_s: PositiveInt
    guest_days: PositiveInt
    public_guest_file_bytes: PositiveInt
    public_guest_turn_bytes: PositiveInt
    total_file_bytes: PositiveInt
    local_file_reserve_bytes: int = Field(ge=0)
    download_timeout_s: PositiveInt
    conversation_idle_s: PositiveInt
    llm_timeout_s: PositiveInt
    llm_connect_timeout_s: PositiveInt
    compaction_trigger_pct: PositiveInt = Field(lt=100)
    compaction_target_pct: PositiveInt
    output_tokens: list[OutputTokens] = Field(min_length=1)
    model_load_timeout_s: PositiveInt
    voice_frame_bytes: PositiveInt = Field(ge=2560, le=32000, multiple_of=2)
    reply_timeout_s: PositiveInt
    final_reply_reserve_s: PositiveInt
    message_timeout_s: PositiveInt
    code_bytes: PositiveInt = Field(le=4096)
    code_calls_per_reply: PositiveInt
    code_diagnostic_bytes: PositiveInt = Field(le=512)
    tool_argument_overhead_chars: PositiveInt
    search_calls_per_reply: PositiveInt
    search_timeout_s: PositiveInt
    search_query_chars: PositiveInt
    search_days: PositiveInt = Field(le=365)
    search_results: PositiveInt = Field(le=5)
    search_summary_chars: PositiveInt
    temporary_sessions_per_guest: PositiveInt
    temporary_sessions_total: PositiveInt
    temporary_public_sessions_total: PositiveInt
    temporary_content_bytes: PositiveInt
    temporary_idle_s: PositiveInt
    temporary_sweep_s: PositiveInt = Field(le=60)

    @model_validator(mode="after")
    def consistent(self):
        if self.compaction_target_pct >= self.compaction_trigger_pct:
            raise ValueError("The compaction target must be below its trigger.")
        if self.local_file_reserve_bytes >= self.total_file_bytes:
            raise ValueError("The local file reserve must be smaller than the total storage limit.")
        if self.temporary_public_sessions_total >= self.temporary_sessions_total:
            raise ValueError("Reserve at least one Temporary Chat slot for local use.")
        if self.final_reply_reserve_s >= self.reply_timeout_s:
            raise ValueError("The reply timeout must leave time for tools.")
        return self


class TemporaryChatOptions(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    enabled: bool
    python: bool
    bash: bool
    public_origin: str | None = None
    verified_models: list[str] | None = None


ToolHistoryMode = Literal["auto", "none", "minimal", "placeholder", "full"]


class ChatSettings(BaseModel, extra="forbid", frozen=True):
    tool_history_mode: ToolHistoryMode
    transcript_access: bool = Field(strict=True)


def _process_settings() -> tuple[Limits, int, bool, ToolHistoryMode]:
    settings = load_settings()
    port = settings["loopback_port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("loopback_port must be a TCP port from 1 to 65535.")
    chat_json = settings["sandbox_chat_json"]
    if type(chat_json) is not bool:
        raise ValueError("sandbox_chat_json must be true or false.")
    mode = settings["tool_history_mode"]
    if mode not in get_args(ToolHistoryMode):
        raise ValueError("tool_history_mode must be 'auto', 'none', 'minimal', 'placeholder' or 'full'.")
    return Limits.model_validate(settings["limits"]), port, chat_json, mode


# Tool schemas and their validators must use the same settings for the process lifetime.
LIMITS, LOOPBACK_PORT, SANDBOX_CHAT_JSON, TOOL_HISTORY_MODE = _process_settings()


class VoiceSettings:
    def __init__(self, live: dict):
        self.asr = dict(live["asr"])
        self.language = self.asr.pop("language")
        timing = live["timing"]
        self.turn_silence_ms = int(timing["turn_silence_ms"])
        self.interrupt_ms = int(timing["interrupt_ms"])
        self.vad_window_bytes = int(timing["vad_window_ms"]) * PCM_BYTES_PER_MS
        if min(self.turn_silence_ms, self.interrupt_ms, self.vad_window_bytes) <= 0:
            raise ValueError("Voice timing values must be positive.")
        self.runner = LiveASRRunnerSettings.from_live_config(live)
