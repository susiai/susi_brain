"""Reuse one identical acoustic window during Whisper inference."""

import torch
from whisper.model import MultiHeadAttention


class WindowEncoder(torch.nn.Module):
    def __init__(self, encoder):
        super().__init__()
        self.encoder = encoder
        self.clear()

    def clear(self):
        self.window = self.features = None

    def forward(self, mel):
        # Whisper temporarily switches attention kernels to align word timestamps.
        if not MultiHeadAttention.use_sdpa:
            return self.encoder(mel)
        # Language detection and decoding retries can encode the same
        # window. Short clips can have different padding for detection and decoding.
        if self.window is not None and mel.dtype == self.window.dtype and torch.equal(mel, self.window):
            return self.features
        self.clear()
        features = self.encoder(mel)
        self.window, self.features = mel, features
        return features
