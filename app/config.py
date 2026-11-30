import json
import os
from pathlib import Path

from dotenv import dotenv_values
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
