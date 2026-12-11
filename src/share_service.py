"""Serve Compute files and search uploaded JSON Lines documents."""

import json
import logging
import os
import stat
import sys
import time
from html import escape
from itertools import islice
from urllib.parse import quote

from fastapi import Body, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from werkzeug.utils import secure_filename

from .file_store import (
    check_reserved_alias, data_directory, delete_file, document_path, file_mode, open_entry, open_regular_file, private_name,
    publish_upload, stored_name,
)
from .shared.http.auth import bearer_header

logger = logging.getLogger(__name__)


def verify_token(request: Request, authorization: str | None = Depends(bearer_header)):
    scheme, _, token = (authorization or '').partition(' ')
    key = request.app.state.settings.susi_api_key.get_secret_value()
    if not key or scheme.lower() != 'bearer' or token != key:
        raise HTTPException(401, headers={'WWW-Authenticate': 'Bearer realm="Authentication Required"'})


def check_read_access(request, path, authorization):
    if path.parts and secure_filename(path.parts[0]).casefold() == 'protected':
        verify_token(request, authorization)


def error_response(message, status):
    return JSONResponse({'error': message}, status_code=status)


class OpenFileResponse(FileResponse):
    """Keep range and conditional reads on the inode selected before a concurrent mutation."""

    def __init__(self, source, filename):
        self.source = source
        fd = source.fileno()
        super().__init__(f'/dev/fd/{fd}', filename=filename, stat_result=os.fstat(fd), content_disposition_type='inline')

    async def __call__(self, scope, receive, send):
        # The descriptor belongs to Brain and must be read in this process.
        extensions = dict(scope.get('extensions', {}))
        extensions.pop('http.response.pathsend', None)
        try:
            if StaticFiles().is_not_modified(self.headers, Headers(scope=scope)):
                await NotModifiedResponse(self.headers)(scope, receive, send)
            else:
                await super().__call__({**scope, 'extensions': extensions}, receive, send)
        finally:
            self.source.close()


def directory_listing(directory, path, request, *, metadata):
    rows = []
    links = []
    for name in sorted(os.listdir(directory)):
        if private_name(name):
            continue
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            continue
        if metadata:
            rows.append({'name': name, 'size': info.st_size, 'atime': int(info.st_atime * 1000),
                         'mtime': int(info.st_mtime * 1000), 'last_accessed': time.ctime(info.st_atime),
                         'last_modified': time.ctime(info.st_mtime)})
        else:
            url = quote(request.url.path.rstrip('/') + '/' + name)
            links.append(f'<li><a href="{url}">{escape(name)}</a></li>')
    if metadata:
        return {'path': path.as_posix(), 'dir': rows}
    return HTMLResponse('<ul>' + ''.join(links) + '</ul>')


class FileResource:
    def get(self, request: Request, req_path: str, authorization: str | None = Depends(bearer_header)):
        root = request.app.state.settings.data_path
        path = document_path(req_path)
        check_read_access(request, path, authorization)
        try:
            with data_directory(root, path.parent) as (root_fd, parent, _):
                name = stored_name(parent, path.name) if path.name else '.'
                if path.name and parent == root_fd:
                    check_reserved_alias(root_fd, name)
                mode = file_mode(parent, name)
                if stat.S_ISREG(mode):
                    return OpenFileResponse(open_regular_file(parent, name), name)
                if path.name == 'index.json' and not mode:
                    return directory_listing(parent, path, request, metadata=True)
                if stat.S_ISDIR(mode):
                    directory = open_entry(name, os.O_RDONLY | os.O_DIRECTORY, parent=parent)
                    try:
                        return directory_listing(directory, path, request, metadata=False)
                    finally:
                        os.close(directory)
        except (FileNotFoundError, NotADirectoryError):
            if path.name == 'index.json':
                return {'path': path.as_posix(), 'dir': []}
        return JSONResponse(f'File or directory {req_path} does not exist.', status_code=404)

    def post(self, request: Request, req_path: str, file: UploadFile | None = File(default=None),
             authorized=Depends(verify_token)):
        path = document_path(req_path)
        if file is None:
            return JSONResponse('No file part in the request', status_code=400)
        if file.filename == '':
            return JSONResponse('No file selected for uploading', status_code=400)
        try:
            name = publish_upload(request.app.state.settings.data_path, path, file.file)
        except (IsADirectoryError, NotADirectoryError):
            return error_response('Choose a file path for the upload.', 400)
        except OSError:
            logger.exception('File upload failed.')
            return error_response('Failed to save file due to server error', 500)
        return {'message': f'File {name} uploaded successfully', 'status': 201}

    def delete(self, request: Request, req_path: str, authorized=Depends(verify_token)):
        path = document_path(req_path)
        try:
            name = delete_file(request.app.state.settings.data_path, path)
        except (FileNotFoundError, NotADirectoryError):
            return JSONResponse(f'File {req_path} does not exist.', status_code=404)
        except OSError:
            logger.exception('File deletion failed.')
            return error_response('Failed to delete file due to server error', 500)
        return {'message': f'File {name} deleted successfully', 'status': 200}


def matching_documents(source, query):
    tokens = set(query.lower().split())
    for line in source:
        document = json.loads(line.decode('utf-8'))
        if not isinstance(document, dict) or not isinstance(document.get('text_t'), str):
            raise ValueError('Missing text_t')
        if tokens.issubset(document['text_t'].lower().split()):
            yield document


class SearchResource:
    def post(self, request: Request, search_data: dict | None = Body(default=None),
             authorization: str | None = Depends(bearer_header)):
        data = search_data or {}
        filename, query, limit = data.get('file'), data.get('query'), data.get('max_rerank')
        if not isinstance(filename, str) or not filename or not isinstance(query, str):
            return error_response('Provide a file path and a search query.', 400)
        if limit is not None and (type(limit) is not int or limit < 0):
            return error_response('max_rerank must be a non-negative integer.', 400)
        path = document_path(filename)
        check_read_access(request, path, authorization)
        try:
            with data_directory(request.app.state.settings.data_path, path.parent) as (_, parent, _):
                name = stored_name(parent, path.name) if path.name else '.'
                with open_regular_file(parent, name) as source:
                    matches = matching_documents(source, query)
                    return list(matches if limit is None else islice(matches, min(limit, sys.maxsize)))
        except (FileNotFoundError, NotADirectoryError):
            return error_response('File not found', 404)
        except (ValueError, RecursionError):
            return error_response('Expected UTF-8 JSON Lines with a text_t string on each row.', 400)
