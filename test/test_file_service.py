"""Exercise the Compute file API against an isolated data directory."""

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from src.config import ComputeSettings
from src.main import PREFIX, create_compute_app


def test_file_upload_read_listing_search_and_overwrite_match_original(tmp_path):
    base = PREFIX + '/data'
    settings = ComputeSettings(data_path=tmp_path / 'data', susi_api_key='file-key')
    headers = {'Authorization': 'Bearer file-key'}
    content = b'{"sku":"1","text_t":"Hello world"}\n{"sku":"2","text_t":"Hello again"}\n'
    with TestClient(create_compute_app(settings)) as client:
        paths = client.get(PREFIX + '/openapi.json').json()['paths']
        search_schema = paths[base + '/search']['post']['responses']['200']['content']['application/json']['schema']
        response = client.post(base + '/folder/documents.jsonl', files={'file': ('documents.jsonl', content)}, headers=headers)
        assert response.status_code == 200
        assert response.json() == {'message': 'File documents.jsonl uploaded successfully', 'status': 201}
        downloaded = client.get(base + '/folder/documents.jsonl')
        assert downloaded.content == content
        assert downloaded.headers['content-disposition'] == 'inline; filename="documents.jsonl"'
        assert downloaded.headers['accept-ranges'] == 'bytes'
        assert client.get(base + '/folder/documents.jsonl', headers={'If-None-Match': downloaded.headers['etag']}).status_code == 304
        assert client.get(base + '/folder/documents.jsonl', headers={'If-Modified-Since': downloaded.headers['last-modified']}).status_code == 304
        partial = client.get(base + '/folder/documents.jsonl', headers={'Range': 'bytes=0-9'})
        assert partial.status_code == 206
        assert partial.content == content[:10]
        assert partial.headers['content-range'] == f'bytes 0-9/{len(content)}'
        ranges = paths[base + '/{req_path}']['get']
        assert any(p.get('name') == 'Range' and p['in'] == 'header' for p in ranges['parameters'])
        unsatisfiable = client.get(base + '/folder/documents.jsonl', headers={'Range': 'bytes=10000-'})
        assert unsatisfiable.status_code == 416
        assert 'Content-Range' in ranges['responses']['416']['headers']
        assert unsatisfiable.headers['content-range'] == f'bytes */{len(content)}'
        listing = client.get(base + '/folder/index.json').json()
        assert listing['path'] == 'folder/index.json'
        assert listing['dir'][0]['name'] == 'documents.jsonl'
        assert listing['dir'][0]['size'] == len(content)
        assert 'documents.jsonl</a>' in client.get(base + '/folder').text
        for query, limit, expected in (
            ('HELLO world', None, [{'sku': '1', 'text_t': 'Hello world'}]),
            ('hello', 1, [{'sku': '1', 'text_t': 'Hello world'}]), ('hello', 0, []), ('missing', 5, []),
        ):
            payload = {'file': 'folder/documents.jsonl', 'query': query}
            if limit is not None:
                payload['max_rerank'] = limit
            matches = client.post(base + '/search', json=payload).json()
            Draft202012Validator(search_schema).validate(matches)
            assert matches == expected
        replacement = b'replacement bytes'
        assert client.post(base + '/folder/documents.jsonl', files={'file': ('documents.jsonl', replacement)}, headers=headers).status_code == 200
        assert client.get(base + '/folder/documents.jsonl').content == replacement
        assert not (settings.data_path / '.susi-history').exists()


@pytest.mark.parametrize('token', [None, 'Bearer wrong', 'Bearer '])
def test_original_file_authorization_and_no_configured_key(tmp_path, token):
    settings = ComputeSettings(data_path=tmp_path / 'data', susi_api_key='correct-key')
    headers = {'Authorization': token} if token else {}
    with TestClient(create_compute_app(settings)) as client:
        response = client.post(PREFIX + '/data/file', files={'file': ('file', b'data')}, headers=headers)
        assert response.status_code == 401
        assert response.headers['www-authenticate'] == 'Bearer realm="Authentication Required"'
    assert not settings.data_path.exists()
    with TestClient(create_compute_app(ComputeSettings(data_path=settings.data_path))) as client:
        assert client.post(PREFIX + '/data/file', files={'file': ('file', b'data')}).status_code == 401


def test_delete_requires_key_preserves_last_file_and_keeps_data_root(tmp_path):
    settings = ComputeSettings(data_path=tmp_path, susi_api_key='key')
    folder = tmp_path / 'nested'
    folder.mkdir()
    (folder / 'sample.txt').write_text('kept')
    base = PREFIX + '/data'
    path = base + '/nested/sample.txt'
    headers = {'Authorization': 'Bearer key'}
    with TestClient(create_compute_app(settings)) as client:
        assert client.delete(path).status_code == 401
        assert client.delete(base + '/nested', headers=headers).status_code == 404
        assert client.delete(base + '/', headers=headers).status_code == 404
        response = client.delete(path, headers=headers)
        assert response.status_code == 200
        assert response.json() == {'message': 'File sample.txt deleted successfully', 'status': 200}
        assert client.get(path).status_code == client.delete(path, headers=headers).status_code == 404
        assert not folder.exists()
        assert client.get(base + '/index.json').json()['dir'] == []
        assert client.get(base + '/.susi-history/deleted/nested/sample.txt/.last-deleted').status_code == 403
        assert client.post(base + '/search', json={'file': '.susi-history/any', 'query': ''}).status_code == 403
    assert (tmp_path / '.susi-history/deleted/nested/sample.txt/.last-deleted').read_text() == 'kept'


def test_server_boundary_rejects_paths_outside_data_and_symbolic_links(tmp_path):
    root = tmp_path / 'data'
    root.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.txt').write_text('outside content')
    (root / 'link').symlink_to(outside, target_is_directory=True)
    (root / 'direct.txt').symlink_to(outside / 'secret.txt')
    headers = {'Authorization': 'Bearer key'}
    with TestClient(create_compute_app(ComputeSettings(data_path=root, susi_api_key='key'))) as client:
        for path in ('%2e%2e/outside/secret.txt', 'link/secret.txt', 'direct.txt'):
            assert client.get(PREFIX + '/data/' + path).status_code == 403
            assert client.delete(PREFIX + '/data/' + path, headers=headers).status_code == 403
            assert client.post(PREFIX + '/data/' + path, files={'file': ('x', b'x')}, headers=headers).status_code == 403
        for file in ('../outside/secret.txt', str(outside / 'secret.txt'), 'link/secret.txt'):
            assert client.post(PREFIX + '/data/search', json={'file': file, 'query': 'outside'}).status_code == 403
    assert (outside / 'secret.txt').read_text() == 'outside content'


def test_directory_index_links_and_private_reads(tmp_path):
    root = tmp_path / 'data'
    folder = root / 'folder' / 'nested'
    folder.mkdir(parents=True)
    (folder / 'sample.txt').write_text('sample')
    (folder / 'a&b.txt').write_text('another file')
    (folder / 'link').symlink_to(tmp_path / 'elsewhere')
    protected = root / 'protected'
    protected.mkdir()
    (protected / 'doc.jsonl').write_text('{"text_t":"hello"}\n')
    settings = ComputeSettings(data_path=root, susi_api_key='key')
    headers = {'Authorization': 'Bearer key'}
    base = '/proxy' + PREFIX + '/data'
    with TestClient(create_compute_app(settings), root_path='/proxy') as client:
        directory = base + '/folder/nested'
        assert [row['name'] for row in client.get(directory + '/index.json').json()['dir']] == ['a&b.txt', 'sample.txt']
        assert client.get(directory + '/other-index.json').status_code == 404
        assert f'href="{directory}/sample.txt"' in client.get(directory).text
        assert f'href="{directory}/a%26b.txt">a&amp;b.txt</a>' in client.get(directory).text
        assert client.get(directory + '/a%26b.txt').text == 'another file'
        for path in ('/protected', '/protected/index.json', '/protected/doc.jsonl'):
            assert client.get(base + path).status_code == 401
            assert client.get(base + path, headers=headers).status_code == 200
        search = {'file': 'protected/doc.jsonl', 'query': 'hello'}
        assert client.post(base + '/search', json=search).status_code == 401
        assert client.post(base + '/search', json=search, headers=headers).json() == [{'text_t': 'hello'}]


def test_search_checks_fields_and_only_scans_through_the_requested_matches(tmp_path):
    root = tmp_path / 'data'
    root.mkdir()
    (root / 'rows.jsonl').write_text('{"text_t":"one"}\n{"text_t":"two"}\ninvalid\n')
    query = {'file': 'rows.jsonl', 'query': 'two'}
    with TestClient(create_compute_app(ComputeSettings(data_path=root))) as client:
        path = PREFIX + '/data/search'
        assert client.post(path, json={**query, 'max_rerank': 1}).json() == [{'text_t': 'two'}]
        for body in (query, {'query': 'two'}, {**query, 'query': 2},
                     {**query, 'max_rerank': '1'}, {**query, 'max_rerank': -1}):
            assert client.post(path, json=body).status_code == 400


def test_interrupted_overwrite_preserves_original_and_removes_partial_upload(tmp_path, monkeypatch):
    from src import file_store

    root = tmp_path / 'data'
    root.mkdir()
    path = root / 'file.txt'
    path.write_text('original')

    def interrupted(source, destination):
        destination.write(b'partial')
        raise OSError('interrupted')

    monkeypatch.setattr(file_store.shutil, 'copyfileobj', interrupted)
    settings = ComputeSettings(data_path=root, susi_api_key='key')
    with TestClient(create_compute_app(settings)) as client:
        response = client.post(PREFIX + '/data/file.txt', files={'file': ('file.txt', b'new contents')},
                               headers={'Authorization': 'Bearer key'})
        assert response.status_code == 500
        assert client.get(PREFIX + '/data/file.txt').content == b'original'
    assert list(root.iterdir()) == [path]


def test_range_download_uses_original_file_across_replacement(tmp_path, monkeypatch):
    from src.share_service import OpenFileResponse

    document = tmp_path / 'recording.wav'
    document.write_bytes(b'original')
    send_file = OpenFileResponse.__call__

    async def replace_before_send(response, scope, receive, send):
        replacement = tmp_path / 'replacement'
        replacement.write_bytes(b'updated bytes')
        replacement.replace(document)
        await send_file(response, scope, receive, send)

    monkeypatch.setattr(OpenFileResponse, '__call__', replace_before_send)
    with TestClient(create_compute_app(ComputeSettings(data_path=tmp_path))) as client:
        response = client.get(PREFIX + '/data/recording.wav', headers={'Range': 'bytes=0-3'})
    assert response.status_code == 206
    assert response.headers['content-range'] == 'bytes 0-3/8'
    assert response.content == b'orig'
    assert document.read_bytes() == b'updated bytes'
