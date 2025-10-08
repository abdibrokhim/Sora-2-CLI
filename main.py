import argparse
import base64
import json
import mimetypes
import os
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from dotenv import load_dotenv


load_dotenv()

DEFAULT_BASE_URL = "https://api.openai.com"
VIDEOS_BASE_PATH = "/v1/videos"


class SoraApiError(Exception):
    def __init__(self, status_code: int, message: str, payload: Optional[Dict[str, Any]] = None):
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code
        self.payload = payload or {}


@dataclass
class SoraVideo:
    id: str
    status: str
    progress: Optional[float] = None
    model: Optional[str] = None
    prompt: Optional[str] = None
    size: Optional[str] = None
    seconds: Optional[str] = None


def _is_truthy(value: Optional[str]) -> bool:
    return value is not None and str(value).strip() != ""


def _json_dumps(data: Dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _guess_mime_type(file_path: str) -> str:
    mime, _ = mimetypes.guess_type(file_path)
    return mime or "application/octet-stream"


def _build_multipart(fields: Dict[str, str], files: Optional[Dict[str, Tuple[str, bytes, str]]] = None) -> Tuple[bytes, str]:
    boundary = f"----SoraFormBoundary{uuid.uuid4().hex}"
    lines: list[bytes] = []

    for name, value in fields.items():
        lines.append(f"--{boundary}".encode())
        lines.append(f"Content-Disposition: form-data; name=\"{name}\"".encode())
        lines.append(b"")
        lines.append(value.encode("utf-8"))

    if files:
        for name, (filename, file_bytes, content_type) in files.items():
            lines.append(f"--{boundary}".encode())
            disposition = (
                f"Content-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\""
            )
            lines.append(disposition.encode())
            lines.append(f"Content-Type: {content_type}".encode())
            lines.append(b"")
            lines.append(file_bytes)

    lines.append(f"--{boundary}--".encode())
    lines.append(b"")
    body = b"\r\n".join(lines)
    content_type = f"multipart/form-data; boundary={boundary}"
    return body, content_type


class SoraClient:
    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = 300,
        max_retries: int = 3,
    ) -> None:
        self.api_key = api_key or os.getenv("OPENAI_API_KEY")
        if not _is_truthy(self.api_key):
            raise ValueError("Missing API key. Set OPENAI_API_KEY or pass --api-key.")
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries

    # ----------------------- HTTP Core -----------------------
    def _full_url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    def _request(self, method: str, path: str, *,
                 headers: Optional[Dict[str, str]] = None,
                 data: Optional[bytes] = None,
                 expected_binary: bool = False) -> Any:
        url = self._full_url(path)
        req = Request(url=url, method=method, headers=self._headers(headers or {}), data=data)

        backoff = 1.0
        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                with urlopen(req, timeout=self.timeout_seconds) as resp:
                    content_type = resp.headers.get("Content-Type", "")
                    body = resp.read()
                    if expected_binary:
                        return body
                    if "application/json" in content_type or body.startswith(b"{"):
                        return json.loads(body.decode("utf-8"))
                    return body
            except HTTPError as e:
                status = e.code
                body = e.read() or b""
                if status == 429 and attempt < self.max_retries:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 10)
                    continue
                try:
                    payload = json.loads(body.decode("utf-8")) if body else {}
                except Exception:
                    payload = {"raw": base64.b64encode(body).decode("ascii") if body else None}
                message = payload.get("error", {}).get("message") if isinstance(payload, dict) else None
                raise SoraApiError(status, message or "Request failed", payload)
            except URLError as e:
                last_error = e
                if attempt < self.max_retries:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 10)
                    continue
                raise
        if last_error:
            raise last_error

    # ----------------------- API Methods -----------------------
    def create_video(
        self,
        *,
        model: str,
        prompt: str,
        size: str,
        seconds: str,
        input_reference_path: Optional[str] = None,
    ) -> SoraVideo:
        if input_reference_path:
            with open(input_reference_path, "rb") as f:
                file_bytes = f.read()
            fields = {
                "model": model,
                "prompt": prompt,
                "size": size,
                "seconds": str(seconds),
            }
            filename = os.path.basename(input_reference_path)
            mime = _guess_mime_type(filename)
            body, content_type = _build_multipart(fields, {
                "input_reference": (filename, file_bytes, mime)
            })
            resp = self._request(
                "POST",
                VIDEOS_BASE_PATH,
                headers={"Content-Type": content_type},
                data=body,
            )
        else:
            payload = {
                "model": model,
                "prompt": prompt,
                "size": size,
                "seconds": str(seconds),
            }
            resp = self._request(
                "POST",
                VIDEOS_BASE_PATH,
                headers={"Content-Type": "application/json"},
                data=_json_dumps(payload),
            )
        return SoraVideo(
            id=resp.get("id", ""),
            status=resp.get("status", ""),
            progress=resp.get("progress"),
            model=resp.get("model"),
            prompt=resp.get("prompt"),
            size=resp.get("size"),
            seconds=resp.get("seconds"),
        )

    def retrieve_video(self, video_id: str) -> SoraVideo:
        resp = self._request("GET", f"{VIDEOS_BASE_PATH}/{video_id}")
        return SoraVideo(
            id=resp.get("id", video_id),
            status=resp.get("status", ""),
            progress=resp.get("progress"),
            model=resp.get("model"),
            prompt=resp.get("prompt"),
            size=resp.get("size"),
            seconds=resp.get("seconds"),
        )

    def list_videos(self, *, limit: Optional[int] = None, after: Optional[str] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        if limit is not None:
            params["limit"] = str(limit)
        if after:
            params["after"] = after
        path = VIDEOS_BASE_PATH
        if params:
            path = f"{path}?{urlencode(params)}"
        return self._request("GET", path)

    def delete_video(self, video_id: str) -> Dict[str, Any]:
        return self._request("DELETE", f"{VIDEOS_BASE_PATH}/{video_id}")

    def remix_video(self, video_id: str, *, prompt: str, size: Optional[str] = None, seconds: Optional[str] = None) -> SoraVideo:
        payload: Dict[str, Any] = {"prompt": prompt}
        if size:
            payload["size"] = size
        if seconds:
            payload["seconds"] = str(seconds)
        resp = self._request(
            "POST",
            f"{VIDEOS_BASE_PATH}/{video_id}/remix",
            headers={"Content-Type": "application/json"},
            data=_json_dumps(payload),
        )
        return SoraVideo(
            id=resp.get("id", ""),
            status=resp.get("status", ""),
            progress=resp.get("progress"),
            model=resp.get("model"),
            prompt=resp.get("prompt"),
            size=resp.get("size"),
            seconds=resp.get("seconds"),
        )

    def download_content(self, video_id: str) -> bytes:
        return self._request("GET", f"{VIDEOS_BASE_PATH}/{video_id}/content", expected_binary=True)


# ----------------------- CLI -----------------------

ALLOWED_SECONDS = {4, 8, 12}
ALLOWED_SIZES_SORA2 = {"1280x720", "720x1280"}
ALLOWED_SIZES_SORA2_PRO = {"1280x720", "720x1280", "1792x1024", "1024x1792"}


def _validate_model(model: str) -> str:
    if model not in {"sora-2", "sora-2-pro"}:
        raise ValueError("model must be 'sora-2' or 'sora-2-pro'")
    return model


def _validate_size(model: str, size: str) -> str:
    if model == "sora-2":
        allowed = ALLOWED_SIZES_SORA2
    else:
        allowed = ALLOWED_SIZES_SORA2_PRO
    if size not in allowed:
        raise ValueError(f"size must be one of {sorted(allowed)} for model {model}")
    return size


def _validate_seconds(seconds: int) -> str:
    if seconds not in ALLOWED_SECONDS:
        raise ValueError(f"seconds must be one of {sorted(ALLOWED_SECONDS)}")
    return str(seconds)


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def cmd_create(args: argparse.Namespace) -> None:
    client = SoraClient(api_key=args.api_key, base_url=args.base_url)
    model = _validate_model(args.model)
    size = _validate_size(model, args.size)
    seconds = _validate_seconds(args.seconds)

    video = client.create_video(
        model=model,
        prompt=args.prompt,
        size=size,
        seconds=seconds,
        input_reference_path=args.input_reference,
    )
    _print_json({
        "id": video.id,
        "status": video.status,
        "progress": video.progress,
        "model": video.model,
        "size": video.size,
        "seconds": video.seconds,
    })


def cmd_poll(args: argparse.Namespace) -> None:
    client = SoraClient(api_key=args.api_key, base_url=args.base_url)
    start = time.time()
    while True:
        video = client.retrieve_video(args.video_id)
        print(json.dumps({
            "id": video.id,
            "status": video.status,
            "progress": video.progress,
        }, ensure_ascii=False))
        if video.status in {"completed", "failed", "canceled"}:
            break
        if args.timeout and (time.time() - start) > args.timeout:
            print("Timed out waiting for completion", file=sys.stderr)
            sys.exit(124)
        time.sleep(args.interval)

    if args.download and video.status == "completed":
        content = client.download_content(args.video_id)
        output_path = args.output or f"{args.video_id}.mp4"
        with open(output_path, "wb") as f:
            f.write(content)
        print(json.dumps({"downloaded": output_path}, ensure_ascii=False))


def cmd_download(args: argparse.Namespace) -> None:
    client = SoraClient(api_key=args.api_key, base_url=args.base_url)
    content = client.download_content(args.video_id)
    output_path = args.output or f"{args.video_id}.mp4"
    with open(output_path, "wb") as f:
        f.write(content)
    print(json.dumps({"downloaded": output_path}, ensure_ascii=False))


def cmd_list(args: argparse.Namespace) -> None:
    client = SoraClient(api_key=args.api_key, base_url=args.base_url)
    resp = client.list_videos(limit=args.limit, after=args.after)
    _print_json(resp)


def cmd_retrieve(args: argparse.Namespace) -> None:
    client = SoraClient(api_key=args.api_key, base_url=args.base_url)
    video = client.retrieve_video(args.video_id)
    _print_json({
        "id": video.id,
        "status": video.status,
        "progress": video.progress,
        "model": video.model,
        "size": video.size,
        "seconds": video.seconds,
    })


def cmd_delete(args: argparse.Namespace) -> None:
    client = SoraClient(api_key=args.api_key, base_url=args.base_url)
    resp = client.delete_video(args.video_id)
    _print_json(resp)


def cmd_remix(args: argparse.Namespace) -> None:
    client = SoraClient(api_key=args.api_key, base_url=args.base_url)
    size = args.size
    seconds = None
    if args.seconds is not None:
        seconds = _validate_seconds(args.seconds)
    if size:
        model_for_validation = "sora-2-pro" if args.model == "sora-2-pro" else "sora-2"
        _validate_size(model_for_validation, size)

    video = client.remix_video(
        args.video_id,
        prompt=args.prompt,
        size=size,
        seconds=seconds,
    )
    _print_json({
        "id": video.id,
        "status": video.status,
        "progress": video.progress,
        "model": video.model,
        "size": video.size,
        "seconds": video.seconds,
    })


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sora 2 / Sora 2 Pro CLI (OpenAI /v1/videos)")
    parser.add_argument("--api-key", dest="api_key", default=None, help="OpenAI API key. Defaults to env OPENAI_API_KEY")
    parser.add_argument("--base-url", dest="base_url", default=DEFAULT_BASE_URL, help="API base URL. Default: https://api.openai.com")

    sub = parser.add_subparsers(dest="command", required=True)

    # create
    p_create = sub.add_parser("create", help="Create a video generation job")
    p_create.add_argument("--model", required=True, choices=["sora-2", "sora-2-pro"], help="Model to use")
    p_create.add_argument("--prompt", required=True, help="Text prompt")
    p_create.add_argument("--size", required=True, help="Resolution, e.g. 1280x720 or 1792x1024")
    p_create.add_argument("--seconds", type=int, required=True, help="Duration seconds: 4, 8, or 12")
    p_create.add_argument("--input-reference", dest="input_reference", default=None, help="Path to image for first frame")
    p_create.set_defaults(func=cmd_create)

    # poll
    p_poll = sub.add_parser("poll", help="Poll a video until completion")
    p_poll.add_argument("video_id", help="Video ID to poll")
    p_poll.add_argument("--interval", type=int, default=10, help="Polling interval seconds")
    p_poll.add_argument("--timeout", type=int, default=0, help="Timeout seconds (0 for no timeout)")
    p_poll.add_argument("--download", action="store_true", help="Download content when completed")
    p_poll.add_argument("-o", "--output", default=None, help="Output path when downloading")
    p_poll.set_defaults(func=cmd_poll)

    # download
    p_download = sub.add_parser("download", help="Download a completed video's content")
    p_download.add_argument("video_id", help="Video ID")
    p_download.add_argument("-o", "--output", default=None, help="Output file path (default: <id>.mp4)")
    p_download.set_defaults(func=cmd_download)

    # list
    p_list = sub.add_parser("list", help="List videos")
    p_list.add_argument("--limit", type=int, default=None, help="Max items to return")
    p_list.add_argument("--after", default=None, help="Cursor for pagination")
    p_list.set_defaults(func=cmd_list)

    # retrieve
    p_retrieve = sub.add_parser("retrieve", help="Retrieve a single video's status")
    p_retrieve.add_argument("video_id", help="Video ID")
    p_retrieve.set_defaults(func=cmd_retrieve)

    # delete
    p_delete = sub.add_parser("delete", help="Delete a video")
    p_delete.add_argument("video_id", help="Video ID")
    p_delete.set_defaults(func=cmd_delete)

    # remix
    p_remix = sub.add_parser("remix", help="Remix an existing video with a new prompt")
    p_remix.add_argument("video_id", help="Existing video ID to remix")
    p_remix.add_argument("--prompt", required=True, help="New prompt for remix")
    p_remix.add_argument("--size", default=None, help="Optional new size")
    p_remix.add_argument("--seconds", type=int, default=None, help="Optional new duration (4,8,12)")
    p_remix.add_argument("--model", choices=["sora-2", "sora-2-pro"], default="sora-2-pro", help="Model context for size validation")
    p_remix.set_defaults(func=cmd_remix)

    return parser


def main(argv: Optional[list[str]] = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except SoraApiError as e:
        payload = e.payload if isinstance(e.payload, dict) else {"payload": str(e.payload)}
        print(json.dumps({
            "error": {
                "status_code": e.status_code,
                "message": str(e),
                "payload": payload,
            }
        }, indent=2, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(json.dumps({
            "error": {
                "message": str(e),
            }
        }, indent=2, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
