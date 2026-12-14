"""Verify PyTorch inference and one update in the ML environment."""

import argparse
import os
import sys
from importlib.util import find_spec

SUPPORTED_DEVICES = ("cpu", "cuda", "mps", "xpu")
DEVICE_UNAVAILABLE = 69


def _check_update(device: str) -> None:
    import torch
    from torch import nn

    if (
        (device == "cuda" and not torch.cuda.is_available())
        or (device == "mps" and not torch.backends.mps.is_available())
        or (device == "xpu" and not torch.xpu.is_available())
    ):
        print(f"Device {device!r} is unavailable in PyTorch {torch.__version__}.", file=sys.stderr)
        raise SystemExit(DEVICE_UNAVAILABLE)

    from duckietown_machine_learning import __version__

    model = nn.Linear(1, 1, bias=False, device=device)
    with torch.no_grad():
        model.weight.zero_()
    before = model.weight.detach().cpu().clone()
    optimizer = torch.optim.SGD(model.parameters(), lr=0.25)
    prediction = model(torch.ones((1, 1), device=device))
    (prediction - 1.0).square().mean().backward()
    optimizer.step()

    weight = model.weight.detach()
    if prediction.device.type != device or weight.device.type != device:
        raise RuntimeError(
            f"Expected {device}; got output on {prediction.device} and weights on {weight.device}."
        )
    after = weight.cpu()
    if torch.equal(before, after) or not torch.isfinite(after).all().item():
        raise RuntimeError(f"No finite weight update on {device}.")
    print(
        f"PASS: forward and weight update on {prediction.device} "
        f"(Duckietown ML {__version__}, PyTorch {torch.__version__})."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("device", choices=SUPPORTED_DEVICES)
    device = parser.parse_args().device
    if sys.version_info < (3, 12):
        raise SystemExit("The ML smoke test requires Python 3.12 or newer.")
    if device == "mps" and os.environ.get("PYTORCH_ENABLE_MPS_FALLBACK") != "0":
        raise SystemExit("Set PYTORCH_ENABLE_MPS_FALLBACK=0 before running.")
    if find_spec("numpy") is None:
        raise SystemExit("NumPy is missing from the ML environment.")
    try:
        _check_update(device)
    except ImportError as error:
        raise SystemExit(f"Could not import Duckietown ML or PyTorch: {error}.") from error


if __name__ == "__main__":
    main()
