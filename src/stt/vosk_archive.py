"""Install a local Vosk model from an official ZIP or an archive of its contents."""

import errno
import shutil
import stat
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from ..shared.http.errors import ServiceError


def install_vosk(upload, destination: Path, limit: int):
    def invalid():
        return ServiceError(422, 'invalid_vosk_archive', 'Choose a Vosk ZIP containing one acoustic model.')

    try:
        with zipfile.ZipFile(upload) as archive, TemporaryDirectory(dir=destination.parent, prefix='.install-') as stage:
            entries = archive.infolist()
            if len(entries) > 20000 or sum(item.file_size for item in entries) > limit:
                raise ServiceError(413, 'checkpoint_too_large', 'Unpacked Vosk archives must fit within 4 GiB and 20,000 entries.')
            root = Path(stage)
            for entry in entries:
                path = PurePosixPath(entry.filename)
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if (not path.parts or path.is_absolute() or '..' in path.parts or '\\' in entry.filename
                        or mode not in (0, stat.S_IFREG, stat.S_IFDIR)):
                    raise invalid()
                target = root.joinpath(*path.parts)
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(entry) as src, target.open('xb') as dst:
                        shutil.copyfileobj(src, dst)
            children = list(root.iterdir())
            model = children[0] if len(children) == 1 and children[0].is_dir() else root
            if not ((model / 'am/final.mdl').is_file() or (model / 'final.mdl').is_file()):
                raise invalid()
            try:
                model.rename(destination)
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
                raise ServiceError(409, 'checkpoint_exists', 'This model directory already exists.') from None
    except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error, FileExistsError, NotADirectoryError, IsADirectoryError):
        raise invalid() from None
