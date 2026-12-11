"""Install offline Pocket TTS assets beside the server configuration."""

import errno
import shutil
import zipfile
import zlib
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .models import POCKET_VOICES
from ..shared.http.errors import ServiceError

MAX_BUNDLE_BYTES = 1024**3


class PocketBundles:
    def __init__(self, directory: Path, public_data: Path):
        self.directory = directory.parent.resolve() / directory.name
        self.public_data = public_data.resolve()

    def private(self):
        return not self.directory.is_symlink() and not self.directory.is_relative_to(self.public_data)

    def locate(self, language):
        folder = self.directory / language
        if self.private() and not folder.is_symlink() and folder.is_dir():
            return folder
        return None

    def inventory(self):
        installed = {}
        for voice, language in POCKET_VOICES.items():
            folder = self.locate(language)
            if folder and (folder / 'voices' / (voice + '.safetensors')).is_file():
                installed.setdefault(language, []).append(voice)
        return installed

    def install(self, upload, language):
        folder = self.directory / language
        if folder.exists():
            raise ServiceError(409, 'bundle_exists', 'Weights for this language are already installed.')
        accepted = {'voices/' + v + '.safetensors' for v, lang in POCKET_VOICES.items() if lang == language}
        required = {'model.safetensors', 'tokenizer.json'}
        try:
            with TemporaryDirectory(dir=self.directory) as stage, zipfile.ZipFile(upload) as archive:
                files = [entry for entry in archive.infolist() if entry.filename != 'voices/']
                names = {entry.filename for entry in files}
                if (len(names) != len(files) or names - (required | accepted) or required - names
                        or not names & accepted or any(not entry.file_size for entry in files)):
                    raise ServiceError(422, 'invalid_bundle', 'Include model.safetensors, tokenizer.json and matching voices/<name>.safetensors.')
                if sum(entry.file_size for entry in files) > MAX_BUNDLE_BYTES:
                    raise ServiceError(413, 'bundle_too_large', 'Unpacked weights exceed 1 GiB.')
                staged = Path(stage) / language
                (staged / 'voices').mkdir(parents=True)
                for entry in files:
                    with archive.open(entry) as source, (staged / entry.filename).open('xb') as output:
                        shutil.copyfileobj(source, output)
                try:
                    staged.rename(folder)
                except OSError as exc:
                    if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                        raise
                    raise ServiceError(409, 'bundle_exists', 'Weights for this language are already installed.') from None
        except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
            raise ServiceError(422, 'invalid_bundle', 'Choose an unencrypted Pocket TTS ZIP archive.') from exc


def load_bundle(folder, language):
    from pocket_tts import TTSModel
    from pocket_tts.utils.config import CONFIGS_DIR, load_config

    # Use the architecture shipped with the pinned Python package. An archive
    # supplies only tokenizer data, safetensors weights and voice embeddings.
    config = load_config(CONFIGS_DIR / (language + '.yaml'))
    config.weights_path = str(folder / 'model.safetensors')
    config.weights_path_without_voice_cloning = None
    config.flow_lm.lookup_table.tokenizer_path = str(folder / 'tokenizer.json')
    with NamedTemporaryFile(mode='w', suffix='.yaml') as temp:
        temp.write(config.model_dump_json())
        temp.flush()
        return TTSModel.load_model(config=temp.name)
