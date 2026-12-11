"""Public chat completion groups."""

from typing import Literal, get_args

ChatModelID = Literal['small', 'smart']
CHAT_MODEL_IDS = get_args(ChatModelID)
