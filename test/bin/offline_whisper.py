"""Run local Whisper, or exercise the running Compute services with real inputs."""

import argparse
import asyncio
import json
import os
from contextlib import aclosing
from pathlib import Path
from uuid import uuid4

import httpx


async def check(client, kind, args):
    prefix = "/api/v1/compute"
    if kind == "status":
        response = await client.get(prefix + "/status")
        response.raise_for_status()
        assert response.json()["ready"] is True
        assert response.json()["stage"] == "migration-step-1"
    elif kind == "openapi":
        response = await client.get(prefix + "/openapi.json")
        response.raise_for_status()
        assert response.json()["openapi"].startswith("3.")
        assert "/v1/chat/completions" in response.json()["paths"]
        assert "/v1/audio/transcriptions" in response.json()["paths"]
    elif kind == "metrics":
        response = await client.get(prefix + "/system/status.json")
        response.raise_for_status()
        assert response.json()["cpu_count"] > 0
    elif kind == "chat":
        from susi_brain.chat.llm_client import Endpoint, Response, Task, openai_api_chat_async

        endpoint = Endpoint.from_api_base(str(client.base_url.join("v1/")), args.chat_model)
        task = Task(id=uuid4().hex, messages=[{"role": "user", "content": "Hello!"}])
        async with aclosing(await openai_api_chat_async(endpoint, task, client=client)) as response:
            response.raise_for_status()
            content = await response.aread()
            reply = Response.from_json(task, content, duration_seconds=response.elapsed.total_seconds())
        assert reply.payload["choices"]
        print(json.dumps(reply.payload, ensure_ascii=False))
    elif kind == "audio":
        model = args.model
        if not model:
            catalogue = await client.get(prefix + "/stt/models")
            catalogue.raise_for_status()
            available = catalogue.json()["data"]
            if not available:
                raise RuntimeError("Load a transcription model in Brain before running the audio check.")
            model = available[0]["id"]
        with args.file.open("rb") as audio:
            response = await client.post("/v1/audio/transcriptions", files={"file": (args.file.name, audio, "audio/wav")}, data={"model": model})
        response.raise_for_status()
        assert isinstance(response.json()["text"], str) and response.json()["text"].strip()
        print(json.dumps(response.json(), ensure_ascii=False))
    elif kind == "files":
        if not args.token:
            raise ValueError("Set SUSI_API_KEY or --token to test file mutations.")
        filename = "checks/" + uuid4().hex + "/sample.jsonl"
        route = prefix + "/data/" + filename
        headers = {"Authorization": "Bearer " + args.token}
        content = b'{"sku":"check","text_t":"file storage smoke test"}\n'
        response = await client.post(route, files={"file": ("sample.jsonl", content)}, headers=headers)
        response.raise_for_status()
        try:
            assert (await client.get(route)).content == content
            result = await client.post(prefix + "/data/search", json={"file": filename, "query": "smoke test"})
            result.raise_for_status()
            assert result.json() == [{"sku": "check", "text_t": "file storage smoke test"}]
            listing = await client.get(prefix + "/data/" + filename.rsplit("/", 1)[0] + "/index.json")
            listing.raise_for_status()
            assert listing.json()["dir"][0]["name"] == "sample.jsonl"
        finally:
            (await client.delete(route, headers=headers)).raise_for_status()
        assert (await client.get(route)).status_code == 404
    print(kind + ": passed")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=["offline", "all", "status", "openapi", "audio", "chat", "files", "metrics"], default="offline", nargs="?")
    parser.add_argument("--base-url", default="http://127.0.0.1:8042")
    parser.add_argument("--file", type=Path, default=Path(__file__).resolve().parents[1] / "wav/test_english_alex_how.wav")
    parser.add_argument("--model", help="Loaded STT model ID for HTTP, or a local Whisper model for offline mode.")
    parser.add_argument("--chat-model", choices=["smart", "small"], default="small")
    parser.add_argument("--token", default=os.environ.get("SUSI_API_KEY", ""))
    args = parser.parse_args()
    try:
        if args.kind == "offline":
            from susi_brain.stt.local import WhisperTranscriber
            print(WhisperTranscriber(args.model or "tiny").transcribe(str(args.file))["text"])
        else:
            async with httpx.AsyncClient(base_url=args.base_url.rstrip("/"), timeout=300, trust_env=False) as client:
                for kind in (["status", "openapi", "metrics", "files", "audio", "chat"] if args.kind == "all" else [args.kind]):
                    await check(client, kind, args)
    except (OSError, ValueError, AssertionError, httpx.HTTPError) as error:
        parser.exit(1, "Compute check failed: " + str(error) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
