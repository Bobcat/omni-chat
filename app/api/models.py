"""List, load and select chat models and validate reply controls."""

import asyncio
import logging
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.agent.tool_loop import default_chat_settings
from app.api.access import (
    file_restriction, has_operator_access, is_direct_local_request, require_chat, require_same_origin,
    temporary_public_request,
)
from app.config import LIMITS, SANDBOX_CHAT_JSON
from app.upstreams.llm.client import LLMPool, ModelLoadRejected, PoolError

router = APIRouter()
logger = logging.getLogger(__name__)
LOADABLE_STATES = {"unloaded", "failed"}
TRANSITIONING_STATES = {"loading", "unloading"}


class ModelSwitchError(RuntimeError):
    pass


def loadable_models(models: dict[str, dict], locked_model: str) -> list[str]:
    if not models.get(locked_model, {}).get("is_loaded"):
        return []
    return [name for name, model in models.items()
            if model.get("runtime_state") in LOADABLE_STATES and name not in {".", ".."} and "/" not in name]


class ModelSwitch:
    def __init__(self, pool: LLMPool, locked_model: str):
        self.pool = pool
        self.locked_model = locked_model
        self.lock = asyncio.Lock()

    async def load(self, name: str) -> None:
        if self.lock.locked():
            raise ModelSwitchError("A model switch is already in progress.")
        async with self.lock:
            await self._load(name)

    async def _load(self, name: str) -> None:
        models = await self.pool.chat_models()
        if models.get(name, {}).get("is_loaded") is True:
            return
        if name not in loadable_models(models, self.locked_model):
            raise ModelSwitchError("That model cannot be loaded from OmniChat right now.")
        if any(model.get("runtime_state") in TRANSITIONING_STATES for model in models.values()):
            raise ModelSwitchError("The pool is already loading or unloading a model. Try again shortly.")

        victim = self._victim(models)
        if victim is not None:
            state = await self.pool.set_model_loaded(victim["name"], loaded=False)
            if state != "unloaded":
                raise ModelSwitchError("The previous model is still unloading. Try again shortly.")

        rejected = False
        try:
            if await self.pool.set_model_loaded(name, loaded=True) == "loaded":
                return
        except PoolError as exc:
            rejected = isinstance(exc, ModelLoadRejected)
            logger.warning("Model load did not return success for %s", name)

        models = await self.pool.chat_models()
        state = models.get(name, {}).get("runtime_state")
        if state == "loaded":
            return
        # A timed-out request may still start. Restore once the pool confirms
        # failure or the request was refused before any load and the target is idle.
        if state == "failed" or (rejected and state in {None, "unloaded"}):
            if victim is not None:
                await self._restore(victim, models)
                raise ModelSwitchError("The requested model failed to load. The previous model was restored.")
            raise ModelSwitchError("The requested model could not be loaded.")
        raise ModelSwitchError("The pool has not confirmed the model load. Check the model list shortly.")

    def _victim(self, models: dict[str, dict]) -> dict | None:
        switchable = [model for name, model in models.items()
                      if name != self.locked_model and model.get("runtime_state") == "loaded"]
        if not switchable:
            return None
        idle = [model for model in switchable
                if all(model.get(key) == 0 for key in ("inflight_requests", "queue_depth", "runtime_inflight"))]
        if not idle:
            raise ModelSwitchError("All switchable models are busy. Try again after the active replies finish.")
        if len(idle) == 1:
            return idle[0]
        measured = [model for model in idle if model.get("vram_estimate_source") == "observed_load_delta"
                    and isinstance(model.get("vram_estimate_mib"), int)]
        if not measured:
            raise ModelSwitchError("The pool has no measured VRAM use for the idle models.")
        return max(measured, key=lambda model: (model["vram_estimate_mib"], model["name"]))

    async def _restore(self, victim: dict, models: dict[str, dict]) -> None:
        name = victim["name"]
        if models.get(name, {}).get("is_loaded") is True:
            return
        pool_transitioning = any(model.get("runtime_state") in TRANSITIONING_STATES for model in models.values())
        if models.get(name, {}).get("runtime_state") in LOADABLE_STATES and not pool_transitioning:
            try:
                if await self.pool.set_model_loaded(name, loaded=True, overrides=victim["load_override"]) == "loaded":
                    return
            except PoolError:
                logger.warning("Could not restore model %s after a failed switch", name)
        raise ModelSwitchError("The requested model failed to load and the previous model could not be restored.")


class ModelChoice(BaseModel):
    model: str = Field(max_length=LIMITS.model_name_chars)


async def loaded_chat_models(pool: LLMPool, *, include_remote: bool = False) -> dict[str, dict]:
    try:
        return await pool.loaded_chat_models(include_remote=include_remote)
    except PoolError as exc:
        raise HTTPException(503, str(exc)) from exc


async def require_loaded_model(pool: LLMPool, model: str, *, include_remote: bool = False) -> dict:
    controls = (await loaded_chat_models(pool, include_remote=include_remote)).get(model)
    if controls is None or (not include_remote and controls.get("remote")):
        raise HTTPException(409, "That model is not available for chat. Select a loaded model.")
    return controls


def preferred_model(preferences: list[str], loaded: dict | list[str]) -> str | None:
    return next((name for name in preferences if name in loaded), None)


@router.get("/api/models")
async def list_models(request: Request, response: Response) -> dict:
    pool = request.app.state.llm_pool
    operator = has_operator_access(request)
    try:
        catalog = await pool.chat_models(include_remote=operator)
        models = LLMPool.loaded_controls(catalog)
    except (PoolError, KeyError, TypeError) as exc:
        raise HTTPException(503, "The model list is unavailable.") from exc
    response.headers["Cache-Control"] = "no-store"
    unloaded = [name for name, entry in catalog.items() if not entry["is_loaded"]]
    preferences = request.app.state.new_chat_models
    default = preferred_model(preferences, models)
    result = {"default_model": default, "models": list(models), "model_controls": models,
              "unloaded_models": unloaded, "chat_defaults": default_chat_settings(),
              "transcript_blocked": file_restriction(request) if SANDBOX_CHAT_JSON else "server"}
    switch = getattr(request.app.state, "model_switch", None)
    if switch is not None and operator:
        result.update(locked_model=switch.locked_model, loadable_models=loadable_models(catalog, switch.locked_model))
    display = {}
    for name in (*models, *unloaded):
        labels = catalog[name].get("display")
        if isinstance(labels, dict):
            display[name] = {key: labels[key] for key in ("display_name", "short_description")
                             if isinstance(labels.get(key), str) and labels[key]}
    result["model_display"] = display
    registry = getattr(request.app.state, "temporary", None)
    if registry is not None and (is_direct_local_request(request) or temporary_public_request(request)):
        allowed = registry.options.verified_models
        eligible = [name for name in models if not catalog[name].get("remote")
                    and not pool.is_remote_chat_model(name) and (allowed is None or name in allowed)]
        result["temporary_chat"] = {
            "models": eligible, "default_model": preferred_model(preferences, eligible),
            "idle_s": LIMITS.temporary_idle_s,
        }
    return result


@router.post("/api/models/load", status_code=204)
async def load_model(choice: ModelChoice, request: Request) -> Response:
    require_same_origin(request)
    switch = getattr(request.app.state, "model_switch", None)
    if switch is None or not has_operator_access(request):
        raise HTTPException(403, "Model loading is available only in the configured local OmniChat.")
    try:
        await switch.load(choice.model)
    except ModelSwitchError as exc:
        raise HTTPException(409, str(exc)) from exc
    except PoolError as exc:
        raise HTTPException(503, str(exc)) from exc
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


async def reply_controls(
    pool: LLMPool, model: str, thinking: str | None, reasoning_effort: str | None, *, include_remote: bool,
) -> dict[str, str | bool | int]:
    controls = await require_loaded_model(pool, model, include_remote=include_remote)
    options: dict[str, str | bool | int] = {
        "ordered_system_messages": controls["ordered_system_messages"],
        "max_output_tokens": controls["max_output_tokens"],
        "tool_loop_reasoning": controls["tool_loop_reasoning"],
    }
    for key in ("context_limit_tokens", "tool_image_tokens"):
        if key in controls:
            options[key] = controls[key]
    if controls.get("remote"):
        options["allow_remote"] = True
    elif controls.get("can_request_prompt"):
        options["can_request_prompt"] = True
    if reasoning_effort is None and thinking in (None, "default") and controls.get("reasoning_default"):
        if controls["reasoning_efforts"]:
            reasoning_effort = controls["reasoning_default"]
            thinking = None
        else:
            thinking = controls["reasoning_default"]
    if reasoning_effort is not None:
        if thinking is not None or reasoning_effort not in controls["reasoning_efforts"]:
            raise HTTPException(422, "That reasoning effort is not available for the selected model.")
        options["reasoning_effort"] = reasoning_effort
    elif thinking is not None:
        if thinking not in controls["thinking_modes"]:
            raise HTTPException(422, "That thinking mode is not available for the selected model.")
        options["thinking"] = thinking
    return options


@router.put("/api/conversations/{conversation_id}/model", status_code=204)
async def select_model(conversation_id: UUID, choice: ModelChoice, request: Request) -> Response:
    require_same_origin(request)
    require_chat(request, conversation_id)
    state = request.app.state
    await require_loaded_model(state.llm_pool, choice.model, include_remote=has_operator_access(request))
    owner, _ = require_chat(request, conversation_id)
    conversation = state.conversations.get(conversation_id)
    if conversation is not None and conversation.active:
        raise HTTPException(409, "Stop the active reply or voice session before changing model.")
    if not state.chat_store.set_model(owner, str(conversation_id), choice.model):
        raise HTTPException(404, "Chat not found.")
    if conversation is not None:
        conversation.model = choice.model
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
