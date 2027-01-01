"""Hold one fully resident NVFP4 transformer across benchmark arms."""

from collections.abc import Iterator
from contextlib import contextmanager
from itertools import chain
from logging import getLogger
from pathlib import Path

import torch

from invokeai.app.services.config import InvokeAIAppConfig
from invokeai.backend.model_manager.configs.factory import AnyModelConfig
from invokeai.backend.model_manager.load.load_default import ModelLoader
from invokeai.backend.model_manager.load.model_cache.model_cache import ModelCache
from invokeai.backend.model_manager.taxonomy import SubModelType
from invokeai.backend.quantization.nvfp4 import NVFP4Linear
from invokeai.backend.util.devices import TorchDevice


@contextmanager
def resident_nvfp4(
    loader: type[ModelLoader], model_config: AnyModelConfig, device: torch.device, *, calibrated: bool
) -> Iterator[torch.nn.Module]:
    device = TorchDevice.normalize(device)
    previous_device = TorchDevice.get_session_device()
    app_config = InvokeAIAppConfig(device=str(device), precision="bfloat16", models_dir=Path(model_config.path).parent)
    TorchDevice.set_session_device(device)
    try:
        cache = ModelCache(
            execution_device_working_mem_gb=app_config.device_working_mem_gb,
            enable_partial_loading=False,
            keep_ram_copy_of_weights=False,
            execution_device=device,
            shared_cpu_weights=None,
        )
        try:
            with (
                loader(app_config, getLogger(__name__), cache)
                .load_model(model_config, SubModelType.Transformer)
                .model_on_device() as (_, model)
            ):
                if not isinstance(model, torch.nn.Module) or any(
                    tensor.device != device for tensor in chain(model.parameters(), model.buffers())
                ):
                    raise RuntimeError("Expected all transformer weights resident on the measured device")
                packed = [module for module in model.modules() if isinstance(module, NVFP4Linear)]
                if not packed or any(
                    (getattr(module, "input_scale", None) is not None) != calibrated for module in packed
                ):
                    raise RuntimeError("Loaded transformer did not preserve the expected packed NVFP4 calibration mode")
                if any(getattr(module, "_patches_and_weights", ()) for module in model.modules()):
                    raise RuntimeError("Expected an unpatched transformer")
                yield model
        finally:
            cache.shutdown()
    finally:
        if previous_device is None:
            TorchDevice.clear_session_device()
        else:
            TorchDevice.set_session_device(previous_device)
