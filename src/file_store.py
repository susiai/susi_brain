"""Filesystem operations rooted at the Compute data directory."""

import errno
import fcntl
import os
import shutil
import stat
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from werkzeug.utils import secure_filename

HISTORY = '.susi-history'
UPLOAD_PREFIX = '.susi-upload-'
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY


def private_name(name):
    name = name.casefold()
    return name == HISTORY or name.startswith(UPLOAD_PREFIX)


def document_path(value):
    path = Path(value)
    if path.is_absolute() or '\\' in value or '\0' in value or '..' in path.parts or any(map(private_name, path.parts)):
        raise HTTPException(403)
    return path


def stored_name(parent, name):
    """Use literal on-disk names and recognize names normalized by earlier uploads."""
    if file_mode(parent, name):
        return name
    return secure_filename(name) or name


def open_entry(name, flags, *, parent=None):
    """Report a forbidden symlink on both Linux and macOS."""
    try:
        return os.open(name, flags | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ENOTDIR, errno.ELOOP):
            if stat.S_ISLNK(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                raise HTTPException(403) from None
        raise


def open_directory(stack, name, *, parent=None, create=False, mode=0o777):
    if create:
        try:
            os.mkdir(name, mode, dir_fd=parent)
        except FileExistsError:
            pass
    fd = open_entry(name, DIRECTORY_FLAGS, parent=parent)
    stack.callback(os.close, fd)
    return fd


@contextmanager
def data_directory(root, relative, *, write=False, create=False, prune=False):
    """Pin each ancestor while accessing a path. Mutations share the data-root lock."""
    if create:
        root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        root_fd = open_directory(stack, root)
        if write:
            fcntl.flock(root_fd, fcntl.LOCK_EX)
        parents = []
        current = root_fd
        for part in relative.parts:
            name = stored_name(current, part)
            if current == root_fd:
                check_reserved_alias(root_fd, name)
            parents.append((current, name))
            current = open_directory(stack, name, parent=current, create=create)
        yield root_fd, current, Path(*(name for _, name in parents))
        if prune:
            for parent, name in reversed(parents):
                try:
                    os.rmdir(name, dir_fd=parent)
                except OSError as error:
                    if error.errno in (errno.EEXIST, errno.ENOTEMPTY):
                        break
                    raise


def check_reserved_alias(root, name):
    """Deny filesystem aliases to reserved directories on normalization-insensitive volumes."""
    try:
        actual = os.stat(name, dir_fd=root, follow_symlinks=False)
    except FileNotFoundError:
        return
    for reserved in (HISTORY, 'protected'):
        if name.casefold() == reserved:
            continue
        try:
            expected = os.stat(reserved, dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if os.path.samestat(actual, expected):
            raise HTTPException(403)


def file_mode(parent, name):
    try:
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return 0
    if stat.S_ISLNK(mode):
        raise HTTPException(403)
    return mode


def open_regular_file(parent, name):
    """Pin the selected file across concurrent replacements and reject special files."""
    fd = open_entry(name, os.O_RDONLY | os.O_NONBLOCK, parent=parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise FileNotFoundError
    return os.fdopen(fd, 'rb')


def publish_upload(root, path, source):
    if not path.name:
        raise IsADirectoryError
    with data_directory(root, path.parent, write=True, create=True) as (_, parent, _):
        name = stored_name(parent, path.name)
        mode = file_mode(parent, name)
        if mode and not stat.S_ISREG(mode):
            raise IsADirectoryError
        temp = UPLOAD_PREFIX + uuid4().hex
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as output:
                if mode:
                    os.fchmod(fd, stat.S_IMODE(mode) & 0o777)
                shutil.copyfileobj(source, output)
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=parent)
        return name


def delete_file(root, path):
    if not path.name:
        raise FileNotFoundError
    with data_directory(root, path.parent, write=True, prune=True) as (root_fd, parent, directory):
        name = stored_name(parent, path.name)
        if not stat.S_ISREG(file_mode(parent, name)):
            raise FileNotFoundError
        with ExitStack() as stack:
            archive = root_fd
            for part in (HISTORY, 'deleted', *directory.parts, name):
                archive = open_directory(stack, part, parent=archive, create=True, mode=0o700)
            os.replace(name, '.last-deleted', src_dir_fd=parent, dst_dir_fd=archive)
        return name
