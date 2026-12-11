"""Configuration for Compute's chat proxy and existing audio/file services."""

import ipaddress
import json
import os
import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, field_validator, model_validator
from .chat.llm_client import Endpoint
from .stt.models import TranscriptionModels
from .tts.models import SynthesisSettings
from .shared.config.settings import AppSettings, read_config


def default_data_path():
    package = Path(__file__).resolve().parent
    return package.parent / "data" if package.name == "src" else Path("data")


def default_config_path():
    directory = Path(os.environ.get('SUSI_CONFIG_DIR') or default_data_path().parent)
    return (directory / 'config.json').resolve()


def startup_config(path, seed=None):
    """Legacy --config files supply startup settings; web-managed routing lives at the root."""
    saved = read_config(path) if path.exists() else {}
    if not seed or Path(seed).resolve() == path:
        if seed and not path.exists():
            raise FileNotFoundError(path)
        data = saved
    else:
        data = read_config(seed)
    for document in (data, saved):
        if set(document) - {'server', 'compute'} or any(not isinstance(v, dict) for v in document.values()):
            raise ValueError('Configuration groups must be known JSON objects.')
    if data is not saved:
        compute = data.setdefault('compute', {})
        stored = saved.get('compute', {})
        compute.update({k: v for k, v in stored.items()
                        if k in ('endpoints', 'smart', 'small', 'rankings', 'stt', 'tts')})
        if 'speech' in stored:
            compute.setdefault('speech', stored['speech'])
    return data


class ChatEndpoint(BaseModel):
    """An operator-configured API base URL and its own optional Bearer key."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    url: str = Field(min_length=1, max_length=2048)
    provider: Literal['openai', 'ollama'] = 'openai'
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(""), exclude=True, repr=False)
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    _resolved_api_key: SecretStr = PrivateAttr(default_factory=lambda: SecretStr(""))

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value):
        try:
            if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
                raise ValueError()
            parsed = urlsplit(value)
            host, port = parsed.hostname, parsed.port
            if (parsed.scheme not in {"http", "https"} or not host
                    or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment or "?" in value or "#" in value
                    or port is not None and not 1 <= port <= 65535):
                raise ValueError()
            if ":" in host:
                host = "[" + ipaddress.IPv6Address(host).compressed + "]"
            elif len(host) > 253 or not all(re.fullmatch(
                    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part) for part in host.split(".")):
                raise ValueError()
            path = parsed.path.rstrip("/")
            if "%" in path or "//" in path or any(part in {".", ".."} for part in path.split("/")):
                raise ValueError()
            for resource in ("/chat/completions", "/audio/transcriptions", "/audio/speech"):
                if path.endswith(resource):
                    path = path[:-len(resource)]
                    break
            default_port = 443 if parsed.scheme == "https" else 80
            authority = host.lower() + (f":{port}" if port is not None and port != default_port else "")
            return f"{parsed.scheme}://{authority}{path}"
        except ValueError:
            raise ValueError("Use an HTTP(S) API base URL without embedded credentials, queries or fragments.") from None

    @model_validator(mode="after")
    def resolve_api_key(self):
        if self.provider == 'ollama' and not self.url.endswith('/v1'):
            self.url += '/v1'
        value = self.api_key.get_secret_value()
        if self.api_key_env is not None:
            if value:
                raise ValueError("Choose api_key or api_key_env, not both.")
            value = os.getenv(self.api_key_env, "")
            if not value:
                raise ValueError("The endpoint API key environment variable must be set and nonempty.")
        if len(value) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in value):
            raise ValueError("API keys must be bounded printable ASCII tokens without whitespace.")
        self._resolved_api_key = SecretStr(value)
        return self

    def authorization_headers(self):
        key = self._resolved_api_key.get_secret_value()
        return {"Authorization": "Bearer " + key} if key else {}

    def completion_endpoint(self, model_name: str, *, alias: str | None = None) -> Endpoint:
        return Endpoint.from_api_base(self.url, model_name, key=self._resolved_api_key.get_secret_value(),
                                      store_name=alias)

    def model_key(self, name):
        return speech_model_key(name) if self.provider == 'ollama' else name.casefold()


class ChatModel(BaseModel):
    """A concrete model name and an operator-assigned quality ranking."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    name: str = Field(min_length=1, max_length=256)
    ranking: float = Field(default=0, strict=True, allow_inf_nan=False)
    endpoints: list[str] | None = Field(default=None, max_length=32, exclude_if=lambda value: value is None,
        description='Allowed API base URLs. Omit for every endpoint, or use an empty list to disable this route.')

    @field_validator('endpoints')
    @classmethod
    def normalize_endpoints(cls, urls):
        if urls is None:
            return None
        urls = [ChatEndpoint.normalize_url(url) for url in urls]
        if len(set(urls)) != len(urls):
            raise ValueError('Select each endpoint only once.')
        return urls

    @field_validator("name")
    @classmethod
    def validate_name(cls, value):
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Model names must not contain whitespace or control characters.")
        return value

    def allows_endpoint(self, endpoint):
        return self.endpoints is None or endpoint.url in self.endpoints


def speech_model_key(name):
    """Ollama treats a missing tag as :latest."""
    return name.casefold() + (':latest' if ':' not in name.rsplit('/', 1)[-1] else '')


RankingName = Annotated[str, Field(min_length=1, max_length=256), AfterValidator(ChatModel.validate_name),
                        AfterValidator(str.lower)]
ChatRankings = dict[RankingName, Annotated[float, Field(strict=True, allow_inf_nan=False)]]


class SpeechModel(BaseModel):
    """An explicitly allowed Ollama speech model and its default voice."""

    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=256)
    voice: str = Field(default='default', min_length=1, max_length=256)
    realtime_voices: dict[str, str] = Field(default_factory=dict, max_length=32)

    @field_validator('name')
    @classmethod
    def validate_name(cls, value):
        return ChatModel.validate_name(value)

    @field_validator('voice')
    @classmethod
    def validate_voice(cls, value):
        if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError('Voice names must be nonempty and contain no control characters.')
        return value

    @field_validator('realtime_voices')
    @classmethod
    def validate_realtime_voices(cls, values):
        for alias, voice in values.items():
            if not alias.isascii() or not alias.isalnum() or len(alias) > 32 or len(voice) > 256:
                raise ValueError('Specify short Realtime voice IDs and valid Ollama voice names.')
            cls.validate_voice(voice)
        return values


class ComputeSettings(AppSettings):
    openai_api_key: SecretStr = SecretStr("")
    susi_api_key: SecretStr = SecretStr("")
    data_path: Path = Field(default_factory=default_data_path)
    endpoints: list[str | ChatEndpoint] = Field(default_factory=lambda: ['localhost:11434'], max_length=32)
    smart: list[str | ChatModel] = Field(default_factory=list, max_length=128)
    small: list[str | ChatModel] = Field(default_factory=list, max_length=128)
    rankings: ChatRankings = Field(default_factory=dict)
    speech: list[str | SpeechModel] = Field(default_factory=list, max_length=128)
    builtin_transcription: dict[str, str] | None = Field(default=None, exclude=True)
    stt: TranscriptionModels = Field(default_factory=lambda: TranscriptionModels([]))
    tts: SynthesisSettings = Field(default_factory=SynthesisSettings)
    model_probe_timeout_seconds: float = Field(default=3, gt=0, le=30)
    chat_timeout_seconds: float = Field(default=120, gt=0, le=600)
    speech_timeout_seconds: float = Field(default=120, gt=0, le=600)
    transcription_max_waiting: int = Field(default=4, ge=0, le=32)
    transcription_queue_timeout_seconds: float = Field(default=15, gt=0, le=300)
    transcription_upload_timeout_seconds: float = Field(default=60, gt=0, le=600)
    transcription_max_audio_seconds: int = Field(default=600, ge=1, le=3600)
    transcription_timeout_seconds: float = Field(default=120, gt=0, le=1800)
    transcription_load_timeout_seconds: float = Field(default=600, gt=0, le=3600)
    calibration_timeout_seconds: float = Field(default=60, gt=0, le=600)
    calibration_max_pairs: int = Field(default=1024, ge=1, le=16384)
    request_log_capacity: int = Field(default=10000, ge=1, le=100000)
    request_log_directory: Path = Path('logs/compute')

    @model_validator(mode='after')
    def validate_service_settings(self):
        if self.request_log_directory.resolve().is_relative_to(self.data_path.resolve()):
            raise ValueError('The request log directory must be outside the public file-service data path.')
        # Import explicit ranks from older route records. Smart ranks govern chat selection.
        for model in (*self.smart, *self.small):
            if isinstance(model, ChatModel) and 'ranking' in model.model_fields_set:
                self.rankings.setdefault(model.name.lower(), model.ranking)
        urls = {endpoint.url for endpoint in self.chat_endpoints}
        for group in ('smart', 'small'):
            if any(set(model.endpoints or ()) - urls for model in self.chat_models(group)):
                raise ValueError('Model routes must reference configured endpoint URLs.')
        return self

    @field_validator("endpoints", "smart", "small", "rankings", "speech", "stt", "tts", mode="before")
    @classmethod
    def parse_lists(cls, value):
        if isinstance(value, str):
            if len(value.encode()) > 64 * 1024:
                raise ValueError("Chat configuration lists must fit within 64 KiB.")
            value = json.loads(value)
        return value

    @model_validator(mode='before')
    @classmethod
    def migrate_local_audio(cls, values):
        values = dict(values)

        tts = cls.parse_lists(values.get('tts'))
        if (isinstance(tts, dict) and set(tts) == {'endpoints', 'models'}
                and isinstance(tts['endpoints'], list) and isinstance(tts['models'], list)):
            # Previously disabled fleets stay disabled. External endpoints are retired.
            values['tts'] = {'enabled': bool(tts['endpoints'] and any(
                isinstance(row, dict) and row.get('endpoints') != [] for row in tts['models']))}
        elif isinstance(tts, dict) and ('neutts_enabled' in tts or tts.get('default_model') == 'neutts-nano-german'):
            # We exclude NeuTTS Nano German because access to its NeuCodec decoder is gated.
            tts = tts.copy()
            tts.pop('neutts_enabled', None)
            if tts.get('default_model') == 'neutts-nano-german':
                if tts.get('pocket_enabled', True):
                    tts['default_model'] = 'pocket-tts'
                elif isinstance(tts.get('piper_models'), dict) and tts['piper_models']:
                    tts['default_model'] = 'piper/' + next(iter(tts['piper_models']))
                elif tts.get('chatterbox_enabled'):
                    tts['default_model'] = 'chatterbox-multilingual'
                else:
                    # The retired model was the only selection. Leave synthesis offline.
                    tts.update(enabled=False, pocket_enabled=True, default_model='pocket-tts')
            values['tts'] = tts
        elif tts is None:
            values['tts'] = {'enabled': cls.parse_lists(values.get('speech')) != []}

        legacy = cls.parse_lists(values.pop('builtin_transcription', None))
        stt = cls.parse_lists(values.get('stt'))
        if isinstance(stt, dict) and set(stt) == {'endpoints', 'models'}:
            stt = None
        if stt is None:
            stt = legacy if legacy is not None else []
        if isinstance(stt, dict) and set(stt) <= {'small', 'smart'}:
            # Migrate old slots to their concrete weights, preserving an explicit selection once.
            weights = []
            for slot, default in [('small', 'tiny'), ('smart', 'base')]:
                if slot not in stt:
                    continue
                name = stt[slot]
                if name in ('de', 'en-us', 'gpt-transcribe'):
                    name = default
                if name not in weights:
                    weights.append(name)
            stt = weights
        values['stt'] = stt
        return values

    @field_validator("endpoints")
    @classmethod
    def validate_endpoints(cls, values):
        normalized = []
        for value in values:
            if isinstance(value, ChatEndpoint):
                normalized.append(value)
                continue
            try:
                if len(value) > 260 or any(c.isspace() or ord(c) < 32 for c in value):
                    raise ValueError()
                parsed = urlsplit("//" + value)
                host, port = parsed.hostname, parsed.port
                if (not host or port is None or not 1 <= port <= 65535
                        or parsed.username is not None or parsed.password is not None
                        or parsed.path or parsed.query or parsed.fragment
                        or "?" in value or "#" in value):
                    raise ValueError()
                if ":" in host:
                    ipaddress.IPv6Address(host)
                    host = "[" + host + "]"
                elif not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                             for part in host.split(".")):
                    raise ValueError()
                endpoint = f"{host.lower()}:{port}"
                normalized.append(endpoint)
            except ValueError:
                raise ValueError("Use unique host:port endpoints, without schemes, credentials or paths.") from None
        urls = [cls.endpoint_config(value).url for value in normalized]
        if len(set(urls)) != len(urls):
            raise ValueError("Chat endpoint API base URLs must be unique.")
        return normalized

    @staticmethod
    def endpoint_config(value):
        return ChatEndpoint(url=f"http://{value}/v1", provider='ollama') if isinstance(value, str) else value

    @property
    def chat_endpoints(self):
        return tuple(self.endpoint_config(value) for value in self.endpoints)

    @field_validator("smart", "small")
    @classmethod
    def validate_models(cls, values):
        names = [cls.configured_model(value).name for value in values]
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError("Use unique, nonempty model names without whitespace or control characters.")
        return values

    @staticmethod
    def configured_model(value):
        return ChatModel(name=value) if isinstance(value, str) else value

    def chat_models(self, group, endpoint=None):
        result = []
        for value in getattr(self, group):
            model = self.configured_model(value)
            if endpoint is not None and not model.allows_endpoint(endpoint):
                continue
            ranking = self.rankings.get(model.name.lower(), model.ranking)
            if ranking != model.ranking:
                model = model.model_copy(update={'ranking': ranking})
            result.append(model)
        return tuple(result)

    @field_validator('speech')
    @classmethod
    def validate_speech_models(cls, values):
        names = [SpeechModel(name=value).name if isinstance(value, str) else value.name for value in values]
        if len({speech_model_key(name) for name in names}) != len(names):
            raise ValueError('Use unique speech model names.')
        return values

    @property
    def speech_models(self):
        return tuple(SpeechModel(name=value) if isinstance(value, str) else value for value in self.speech)

    @classmethod
    def from_env(cls, **overrides):
        base = dict(overrides.pop("base", None) or {})
        for environment, field in (("OPENAI_API_KEY", "openai_api_key"),
                                   ("SUSI_API_KEY", "susi_api_key")):
            if environment in os.environ:
                base[field] = os.environ[environment]
        return super().from_env("SUSI_COMPUTE_", base=base, **overrides)
