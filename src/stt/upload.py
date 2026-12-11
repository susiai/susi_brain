"""Receive a bounded multipart recording directly into a private worker input file."""

from starlette.formparsers import MultiPartException, MultiPartParser

from ..shared.http.errors import ServiceError

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_OVERHEAD_BYTES = 64 * 1024


def too_large():
    return ServiceError(413, 'audio_too_large', 'Allow up to 25 MiB of audio and 64 KiB of multipart metadata.')


class RecordingParser(MultiPartParser):
    def __init__(self, request, recording):
        self.recording = recording
        self.file_bytes = 0
        self.complete = False
        super().__init__(request.headers, self.bounded_stream(request), max_files=1, max_fields=16)

    async def bounded_stream(self, request):
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > MAX_FILE_BYTES + MAX_OVERHEAD_BYTES:
                raise too_large()
            # Bound metadata accumulation even when the transport delivers a large chunk.
            for start in range(0, len(chunk), MAX_OVERHEAD_BYTES):
                end = min(start + MAX_OVERHEAD_BYTES, len(chunk))
                yield chunk[start:end]
                if received - len(chunk) + end - self.file_bytes > MAX_OVERHEAD_BYTES:
                    raise too_large()

    def on_headers_finished(self):
        super().on_headers_finished()
        upload = self._current_part.file
        if upload:
            # Starlette's parser handles file writes and seeks. Use a named file so
            # the already-running worker can open it without another full copy.
            upload.file.close()
            upload.file = self.recording

    def on_part_data(self, data, start, end):
        if self._current_part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > MAX_FILE_BYTES:
                raise too_large()
        super().on_part_data(data, start, end)

    def on_end(self):
        self.complete = True

    async def parse(self):
        try:
            form = await super().parse()
            if not self.complete:
                raise MultiPartException('Missing final multipart boundary.')
        except (MultiPartException, ValueError) as exc:
            raise ServiceError(400, 'invalid_multipart', 'Send a complete multipart form with one audio file.') from exc
        return form
