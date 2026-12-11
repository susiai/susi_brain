"""Choose an inference device lazily and retry unsupported accelerator operations."""

import logging
from contextlib import closing

logger = logging.getLogger(__name__)


def torch_candidates(current=None):
    import torch

    devices = []
    if torch.cuda.is_available():
        devices.append('cuda')
    if torch.backends.mps.is_available():
        devices.append('mps')
    devices.append('cpu')
    return devices[devices.index(current):] if current in devices else devices


def device_failure(error):
    while error is not None:
        if isinstance(error, (MemoryError, NotImplementedError)):
            return True
        message = str(error).lower()
        if any(word in message for word in ('cuda', 'cudnn', 'cublas', 'mps', 'metal', 'coreml',
                                             'execution provider', 'same device', 'out of memory')):
            return True
        error = error.__cause__
    return False


def on_device(devices, operation):
    for device in devices:
        try:
            return operation(device)
        except Exception as exc:
            if device == 'cpu' or not device_failure(exc):
                raise
            logger.warning('Inference on %s failed, trying the next device: %s', device, exc)


def stream_on_device(devices, generate):
    """Retry only before emitting audio. Never replay a partially delivered stream."""
    def start(device):
        stream = generate(device)
        try:
            return next(stream, None), stream
        except BaseException:
            stream.close()
            raise

    first, stream = on_device(devices, start)
    with closing(stream):
        if first is not None:
            yield first
            yield from stream
