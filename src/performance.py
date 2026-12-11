"""Process-local performance estimates for successful inference."""

import math
from datetime import UTC, datetime

from pydantic import BaseModel, Field


class MovingAverage(BaseModel):
    value: float | None = None
    samples: int = 0
    updated_at: datetime | None = None

    def observe(self, sample):
        if type(sample) not in (float, int) or not math.isfinite(sample) or sample < 0:
            return
        self.value = sample if self.value is None else .9 * self.value + .1 * sample
        self.samples += 1
        self.updated_at = datetime.now(UTC)


class ChatPerformance(BaseModel):
    tokens_per_second: MovingAverage = Field(default_factory=MovingAverage)
    ttft_seconds: MovingAverage = Field(default_factory=MovingAverage)
