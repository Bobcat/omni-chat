import json
import os
from pathlib import Path
import re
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


class Limits(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    message_chars: PositiveInt
    chat_title_chars: PositiveInt
    message_envelope_bytes: PositiveInt
    upload_name_chars: PositiveInt
    model_name_chars: PositiveInt
    reasoning_effort_chars: PositiveInt
    reply_settle_s: PositiveInt
    guest_days: PositiveInt
    conversation_idle_s: PositiveInt
    llm_timeout_s: PositiveInt
    llm_connect_timeout_s: PositiveInt
    model_load_timeout_s: PositiveInt
    voice_frame_bytes: PositiveInt = Field(ge=2560, le=32000, multiple_of=2)
    reply_timeout_s: PositiveInt
    final_reply_reserve_s: PositiveInt
    csv_upload_rows: PositiveInt = Field(le=10000)
    csv_upload_columns: PositiveInt = Field(le=128)
    csv_upload_bytes: PositiveInt = Field(le=1048576)
    csv_name_chars: PositiveInt
    csv_output_name_chars: PositiveInt
    csv_output_bytes: PositiveInt = Field(ge=3)
    csv_output_rows: PositiveInt = Field(le=10000)
    csv_output_columns: PositiveInt = Field(le=128)
    csv_create_attempts: PositiveInt
    csv_uploads_per_guest: PositiveInt
    outputs_per_chat: PositiveInt
    outputs_per_guest: PositiveInt
    csv_files_total: PositiveInt
    csv_expiry_days: PositiveInt
    csv_sweep_s: PositiveInt
    upload_timeout_s: PositiveInt
    csv_inspection_timeout_s: PositiveInt
    mp3_inspection_timeout_s: PositiveInt
    mp3_upload_bytes: PositiveInt = Field(le=134217728)
    mp3_duration_ms: PositiveInt = Field(le=7200000)
    mp3_upload_timeout_s: PositiveInt
    mp3_unclaimed_s: PositiveInt
    mp3_sweep_s: PositiveInt
    transcription_pool_timeout_s: PositiveInt
    transcription_margin_s: PositiveInt
    transcription_parallel_jobs: PositiveInt
    transcription_speed: PositiveInt
    summary_section_chars: PositiveInt
    summary_excerpt_chars: PositiveInt
    summary_timeout_s: PositiveInt
    summary_words: PositiveInt
    mp3_per_guest: PositiveInt
    mp3_total: PositiveInt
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
    output_file_bytes: PositiveInt
    output_chat_bytes: PositiveInt
    output_guest_bytes: PositiveInt
    output_total_bytes: PositiveInt

    @model_validator(mode="after")
    def consistent(self):
        if self.temporary_public_sessions_total >= self.temporary_sessions_total:
            raise ValueError("Reserve at least one Temporary Chat slot for local use.")
        if self.final_reply_reserve_s >= self.reply_timeout_s:
            raise ValueError("The reply timeout must leave time for tools.")
        if self.summary_section_chars < 2 * self.summary_excerpt_chars + 2:
            raise ValueError("Summarizing two sections must reduce the transcript size.")
        if self.csv_output_rows > self.csv_upload_rows or self.csv_output_columns > self.csv_upload_columns:
            raise ValueError("Generated CSVs must fit the inspection dimensions.")
        # Reserve 64 bytes for the writer. Each minimal row in ascii(rows)
        # costs six bytes, and each additional cell costs four.
        if max(6 * self.csv_output_rows, 2 + 4 * self.csv_output_columns) + 64 > self.code_bytes:
            raise ValueError("The CSV dimensions cannot fit the sandbox program limit.")
        # A quoted cell can double each quote in the output, plus quotes and CRLF.
        quoted_cell_bytes = 2 * (self.code_bytes - 64 - 6) + 4
        if self.csv_output_bytes > min(self.code_bytes, quoted_cell_bytes, self.csv_upload_bytes, self.output_file_bytes):
            raise ValueError("Generated CSVs must fit the program, inspection and output limits.")
        if self.csv_output_bytes < max(3 * self.csv_output_rows, self.csv_output_columns + 1):
            raise ValueError("The CSV dimensions cannot fit the output byte limit.")
        return self


class TemporaryChatOptions(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    enabled: bool
    python: bool
    bash: bool
    csv_upload: bool
    create_csv: bool
    public_origin: str | None = None
    verified_models: list[str] | None = None


def _process_settings() -> tuple[Limits, int]:
    settings = load_settings()
    port = settings["loopback_port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("loopback_port must be a TCP port from 1 to 65535.")
    return Limits.model_validate(settings["limits"]), port


# Tool schemas and their validators must use the same settings for the process lifetime.
LIMITS, LOOPBACK_PORT = _process_settings()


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
