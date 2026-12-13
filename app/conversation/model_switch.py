import asyncio
import logging

from app.upstreams.llm_pool import LLMPool, PoolError


logger = logging.getLogger(__name__)
LOADABLE_STATES = {"unloaded", "failed"}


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
        if any(model.get("runtime_state") in {"loading", "unloading"} for model in models.values()):
            raise ModelSwitchError("The pool is already loading or unloading a model. Try again shortly.")

        victim = self._victim(models)
        if victim is not None:
            state = await self.pool.set_model_loaded(victim["name"], loaded=False)
            if state != "unloaded":
                raise ModelSwitchError("The previous model is still unloading. Try again shortly.")

        try:
            if await self.pool.set_model_loaded(name, loaded=True) == "loaded":
                return
        except PoolError:
            # A request timeout alone cannot tell whether the pool is still loading.
            logger.warning("Model load did not return success for %s", name)

        models = await self.pool.chat_models()
        state = models.get(name, {}).get("runtime_state")
        if state == "loaded":
            return
        if state == "failed" and victim is not None:
            await self._restore(victim, models)
            raise ModelSwitchError("The requested model failed to load. The previous model was restored.")
        if state in LOADABLE_STATES:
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
        if models.get(name, {}).get("runtime_state") in LOADABLE_STATES:
            overrides = {**victim["load_override"], "replicas": victim["loaded_replicas"]}
            try:
                if await self.pool.set_model_loaded(name, loaded=True, overrides=overrides) == "loaded":
                    return
            except PoolError:
                logger.warning("Could not restore model %s after a failed switch", name)
        raise ModelSwitchError("The requested model failed to load and the previous model could not be restored.")
