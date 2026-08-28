"""把一个 full review JSON 目录作为本机只读评审页面提供。"""

from __future__ import annotations

import argparse
import json
import mimetypes
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Never, TypeAlias, cast
from urllib.parse import unquote, urlsplit

from mdpolish.review import ReviewParseError, parse_json_report

JsonValue: TypeAlias = bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"] | None
JsonObject: TypeAlias = dict[str, JsonValue]

_REVIEW_SUFFIX = ".review.json"
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'none'; font-src 'self'; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


class ReviewDataError(ValueError):
    """评审文件、路径或请求不满足本地 viewer 契约。"""

    def __init__(self, code: str, message: str, http_status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def _fail(code: str, message: str, http_status: int = 422) -> Never:
    raise ReviewDataError(code, message, http_status)


def _object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        _fail("invalid_review", f"{label} 必须是 JSON 对象。")
    return cast(dict[str, object], value)


def _array(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        _fail("invalid_review", f"{label} 必须是数组。")
    return cast(list[object], value)


def _string(value: object, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        _fail("invalid_review", f"{label} 必须是字符串。")
    return value


def _integer(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        _fail("invalid_review", f"{label} 必须是非负整数。")
    return value


def _boolean(value: object, label: str) -> bool:
    if type(value) is not bool:
        _fail("invalid_review", f"{label} 必须是布尔值。")
    return value


def _json_value(value: object, label: str) -> JsonValue:
    if value is None or isinstance(value, str | bool):
        return value
    if isinstance(value, int | float) and not isinstance(value, bool):
        return value
    if isinstance(value, list):
        return [_json_value(item, label) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {cast(str, key): _json_value(item, label) for key, item in value.items()}
    _fail("invalid_review", f"{label} 包含不支持的 JSON 值。")


def _utf16_offset(markdown: str, code_point_offset: int) -> int:
    """把 Python 码点下标转换为 CodeMirror 使用的 UTF-16 code unit。"""
    if code_point_offset < 0 or code_point_offset > len(markdown):
        _fail("invalid_review", "Change span 超出阶段文本。")
    return len(markdown[:code_point_offset].encode("utf-16-le")) // 2


def _read_report(path: Path) -> JsonObject:
    try:
        content = path.read_bytes()
    except OSError:
        _fail("missing_review", "无法读取评审 JSON。")
    if content.startswith(b"\xef\xbb\xbf"):
        _fail("invalid_review", "评审 JSON 不能包含 UTF-8 BOM。")
    try:
        report = content.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        _fail("invalid_review", "评审 JSON 不是严格 UTF-8。")
    try:
        return parse_json_report(report, expected_detail="full")
    except ReviewParseError as error:
        raise ReviewDataError("invalid_review", str(error)) from error


def _modifier_view(value: object, expected_position: int) -> JsonObject:
    item = _object(value, f"modifiers[{expected_position}]")
    position = _integer(item.get("position"), "modifier.position")
    if position != expected_position:
        _fail("invalid_review", "Modifier 位置不连续。")
    return {
        "modifier_position": position,
        "modifier_id": _string(item.get("modifier_id"), "modifier.modifier_id"),
        "modifier_version": _string(item.get("version"), "modifier.version"),
        "parameters": _json_value(item.get("parameters"), "modifier.parameters"),
        "applicability": _string(item.get("applicability"), "modifier.applicability"),
    }


def _change_view(
    value: object,
    *,
    modifier: JsonObject,
    before_markdown: str,
) -> JsonObject:
    item = _object(value, "change")
    span = _object(item.get("span"), "change.span")
    start = _integer(span.get("start"), "change.span.start")
    end = _integer(span.get("end"), "change.span.end")
    location = _object(item.get("location"), "change.location")
    return {
        "modifier_position": modifier["modifier_position"],
        "modifier_id": modifier["modifier_id"],
        "modifier_version": modifier["modifier_version"],
        "proposal_index": _integer(item.get("proposal_index"), "change.proposal_index"),
        "edit_index": _integer(item.get("edit_index"), "change.edit_index"),
        "reason": _string(item.get("reason"), "change.reason"),
        "location": {
            "line": _integer(location.get("line"), "change.location.line"),
            "column": _integer(location.get("column"), "change.location.column"),
        },
        "span": {"start": start, "end": end},
        "editor_range": {
            "start": _utf16_offset(before_markdown, start),
            "end": _utf16_offset(before_markdown, end),
        },
        "before": _string(item.get("before"), "change.before", allow_empty=True),
        "after": _string(item.get("after"), "change.after", allow_empty=True),
        "before_sha256": _string(item.get("before_sha256"), "change.before_sha256"),
        "after_sha256": _string(item.get("after_sha256"), "change.after_sha256"),
    }


def _residual_view(value: object, modifiers: tuple[JsonObject, ...]) -> JsonObject:
    item = _object(value, "residual proposal")
    position = _integer(item.get("modifier_position"), "residual.modifier_position")
    if position >= len(modifiers):
        _fail("invalid_review", "残留候选没有对应的 Modifier。")
    modifier = modifiers[position]
    return {
        "modifier_position": position,
        "modifier_id": modifier["modifier_id"],
        "modifier_version": modifier["modifier_version"],
        "proposal_index": _integer(item.get("proposal_index"), "residual.proposal_index"),
        "snapshot_sha256": _string(item.get("snapshot_sha256"), "residual.snapshot_sha256"),
        "reason": _string(item.get("reason"), "residual.reason"),
        "edits": _json_value(item.get("edits"), "residual.edits"),
    }


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    """一篇已经验证且适合提供给页面的评审文档。"""

    document_id: str
    source_label: str
    status: str
    current_kind: str
    input_sha256: str
    current_sha256: str
    input_markdown: str
    current_markdown: str
    modifiers: tuple[JsonObject, ...]
    stages: tuple[JsonObject, ...]
    stages_complete: bool
    changes: tuple[JsonObject, ...]
    errors: tuple[JsonObject, ...]
    residual_proposals: tuple[JsonObject, ...]

    @property
    def summary(self) -> JsonObject:
        return {
            "document_id": self.document_id,
            "source_label": self.source_label,
            "status": self.status,
            "current_kind": self.current_kind,
            "input_sha256": self.input_sha256,
            "current_sha256": self.current_sha256,
            "modifier_count": len(self.modifiers),
            "completed_stage_count": len(self.stages),
            "change_count": len(self.changes),
            "error_count": len(self.errors),
            "residual_proposal_count": len(self.residual_proposals),
        }

    def modifier_summaries(self) -> list[JsonValue]:
        stage_counts = {
            cast(int, stage["modifier_position"]): cast(int, stage["change_count"])
            for stage in self.stages
        }
        return [
            {
                **modifier,
                "change_count": stage_counts.get(cast(int, modifier["modifier_position"]), 0),
                "stage_available": cast(int, modifier["modifier_position"]) < len(self.stages),
            }
            for modifier in self.modifiers
        ]

    def document_response(self) -> JsonObject:
        return {
            "schema_version": 1,
            "document": self.summary,
            "modifiers": self.modifier_summaries(),
            "input_markdown": self.input_markdown,
            # 非成功文档只有 partial output, 不能在页面上命名为清洗结果。
            "current_markdown": self.current_markdown if self.status == "success" else None,
            "changes": list(self.changes),
            "errors": list(self.errors),
            "residual_proposals": list(self.residual_proposals),
        }

    def stage_response(self, modifier_position: int) -> JsonObject:
        if self.status != "success":
            _fail("stage_unavailable", "只有 success 文档可以查看完整 Modifier 阶段。", 409)
        if modifier_position < 0 or modifier_position >= len(self.stages):
            _fail("unknown_modifier", "Modifier 位置不存在。", 404)
        stage = self.stages[modifier_position]
        return {
            "schema_version": 1,
            "document_id": self.document_id,
            "modifier": self.modifier_summaries()[modifier_position],
            "before_sha256": stage["before_sha256"],
            "after_sha256": stage["after_sha256"],
            "before_markdown": stage["before_markdown"],
            "after_markdown": stage["after_markdown"],
            "changes": stage["changes"],
        }


def _review_record(path: Path) -> ReviewRecord:
    payload = _read_report(path)
    status = _string(payload.get("status"), "status")
    current_kind = _string(payload.get("current_kind"), "current_kind")
    stages_complete = _boolean(payload.get("stages_complete"), "stages_complete")
    input_item = _object(payload.get("input"), "input")
    current_item = _object(payload.get("current"), "current")
    input_sha256 = _string(input_item.get("sha256"), "input.sha256")
    current_sha256 = _string(current_item.get("sha256"), "current.sha256")
    input_markdown = _string(input_item.get("markdown"), "input.markdown", allow_empty=True)
    current_markdown = _string(current_item.get("markdown"), "current.markdown", allow_empty=True)

    modifier_values = _array(payload.get("modifiers"), "modifiers")
    modifiers = tuple(_modifier_view(value, position) for position, value in enumerate(modifier_values))
    stages: list[JsonObject] = []
    changes: list[JsonObject] = []
    for position, value in enumerate(_array(payload.get("stages"), "stages")):
        item = _object(value, f"stages[{position}]")
        before = _object(item.get("before"), f"stages[{position}].before")
        after = _object(item.get("after"), f"stages[{position}].after")
        before_markdown = _string(
            before.get("markdown"),
            f"stages[{position}].before.markdown",
            allow_empty=True,
        )
        after_markdown = _string(
            after.get("markdown"),
            f"stages[{position}].after.markdown",
            allow_empty=True,
        )
        stage_changes = tuple(
            _change_view(
                change,
                modifier=modifiers[position],
                before_markdown=before_markdown,
            )
            for change in _array(item.get("changes"), f"stages[{position}].changes")
        )
        stage: JsonObject = {
            "modifier_position": position,
            "before_sha256": _string(before.get("sha256"), "stage.before.sha256"),
            "after_sha256": _string(after.get("sha256"), "stage.after.sha256"),
            "before_markdown": before_markdown,
            "after_markdown": after_markdown,
            "change_count": len(stage_changes),
            "changes": list(stage_changes),
        }
        stages.append(stage)
        changes.extend(stage_changes)

    errors = tuple(
        cast(JsonObject, _json_value(value, "error"))
        for value in _array(payload.get("errors"), "errors")
    )
    residuals = tuple(
        _residual_view(value, modifiers)
        for value in _array(payload.get("residual_proposals"), "residual_proposals")
    )
    document_id = path.name[: -len(_REVIEW_SUFFIX)]
    if not document_id:
        _fail("invalid_review", "评审 JSON 文件名缺少文档标签。")
    return ReviewRecord(
        document_id=document_id,
        source_label=document_id,
        status=status,
        current_kind=current_kind,
        input_sha256=input_sha256,
        current_sha256=current_sha256,
        input_markdown=input_markdown,
        current_markdown=current_markdown,
        modifiers=modifiers,
        stages=tuple(stages),
        stages_complete=stages_complete,
        changes=tuple(changes),
        errors=errors,
        residual_proposals=residuals,
    )


class ReviewRepository:
    """只读取一个明确目录直属 full JSON 的内存索引。"""

    def __init__(self, review_directory: str | Path) -> None:
        supplied = Path(review_directory)
        if supplied.is_symlink():
            _fail("unsafe_path", "评审目录不能是符号链接。", 400)
        try:
            resolved = supplied.resolve(strict=True)
        except OSError:
            _fail("missing_review_directory", "评审目录不存在。", 400)
        if not resolved.is_dir():
            _fail("invalid_review_directory", "评审路径必须是目录。", 400)

        paths = sorted(resolved.glob(f"*{_REVIEW_SUFFIX}"))
        if not paths:
            _fail("empty_review_directory", "评审目录没有直属 full review JSON。", 400)
        for path in paths:
            if path.is_symlink() or not path.is_file() or path.parent != resolved:
                _fail("unsafe_path", "评审 JSON 必须是目录直属普通文件。", 400)

        self.review_directory = resolved
        self.collection_label = resolved.name
        documents: list[ReviewRecord] = []
        for path in paths:
            try:
                documents.append(_review_record(path))
            except ReviewDataError as error:
                raise ReviewDataError(
                    error.code,
                    f"{path.name}：{error}",
                    error.http_status,
                ) from error
        self.documents = tuple(documents)
        self.documents_by_id = {item.document_id: item for item in self.documents}
        if len(self.documents_by_id) != len(self.documents):
            _fail("invalid_review", "评审目录包含重复文档标签。")

    def collection_response(self) -> JsonObject:
        statuses = [item.status for item in self.documents]
        status = "failed" if "failed" in statuses else "unstable" if "unstable" in statuses else "success"
        return {
            "schema_version": 1,
            "collection": {"label": self.collection_label, "status": status},
            "documents": [item.summary for item in self.documents],
            "summary": {
                "document_count": len(self.documents),
                "success_count": statuses.count("success"),
                "failed_count": statuses.count("failed"),
                "unstable_count": statuses.count("unstable"),
                "change_count": sum(len(item.changes) for item in self.documents),
            },
        }

    def document(self, document_id: str) -> ReviewRecord:
        record = self.documents_by_id.get(document_id)
        if record is None:
            _fail("unknown_document", "文档不存在。", 404)
        return record


class ReviewerHttpServer(ThreadingHTTPServer):
    """工作线程不会阻止本地服务退出。"""

    daemon_threads = True


def _valid_local_request(handler: BaseHTTPRequestHandler) -> bool:
    host = handler.headers.get("Host")
    if host is None:
        return False
    try:
        parsed_host = urlsplit(f"//{host}")
        if parsed_host.username is not None or parsed_host.password is not None:
            return False
        if parsed_host.hostname not in {"127.0.0.1", "localhost"}:
            return False
        if parsed_host.port is not None and not 0 < parsed_host.port < 65536:
            return False
    except ValueError:
        return False

    origin = handler.headers.get("Origin")
    if origin is None:
        return True
    try:
        parsed_origin = urlsplit(origin)
        return parsed_origin.scheme == "http" and parsed_origin.netloc == host
    except ValueError:
        return False


def _api_response(repository: ReviewRepository, path: str) -> JsonObject:
    if path == "/api/v1/collection":
        return repository.collection_response()
    parts = [part for part in path.split("/") if part]
    try:
        if len(parts) == 4 and parts[:3] == ["api", "v1", "documents"]:
            document_id = unquote(parts[3], encoding="utf-8", errors="strict")
            return repository.document(document_id).document_response()
        if len(parts) == 6 and parts[:3] == ["api", "v1", "documents"] and parts[4] == "modifiers":
            document_id = unquote(parts[3], encoding="utf-8", errors="strict")
            try:
                position = int(parts[5])
            except ValueError:
                _fail("unknown_modifier", "Modifier 位置不存在。", 404)
            return repository.document(document_id).stage_response(position)
    except UnicodeDecodeError:
        _fail("not_found", "请求的资源不存在。", 404)
    _fail("not_found", "请求的资源不存在。", 404)


def _handler_factory(
    repository: ReviewRepository,
    static_root: Path,
) -> type[BaseHTTPRequestHandler]:
    class ReviewRequestHandler(BaseHTTPRequestHandler):
        server_version = "mdpolish-reviewer"
        sys_version = ""

        def log_message(self, format_: str, *args: Any) -> None:
            del format_, args

        def _headers(self, status: int, content_type: str, content_length: int) -> None:
            self.send_response(status)
            for name, value in _SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(content_length))
            self.end_headers()

        def _json(self, status: int, payload: JsonObject, *, head_only: bool) -> None:
            content = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
            self._headers(status, "application/json; charset=utf-8", len(content))
            if not head_only:
                self.wfile.write(content)

        def _error(self, error: Exception, *, head_only: bool) -> None:
            if isinstance(error, ReviewDataError):
                status = error.http_status
                code = error.code
                message = str(error)
            else:
                status = 500
                code = "internal_error"
                message = "评审器无法完成该请求。"
            self._json(status, {"error": {"code": code, "message": message}}, head_only=head_only)

        def _static(self, path: str, *, head_only: bool) -> None:
            try:
                requested = "index.html" if path == "/" else unquote(path[1:], encoding="utf-8", errors="strict")
            except UnicodeDecodeError:
                _fail("not_found", "请求的资源不存在。", 404)
            if "\0" in requested:
                _fail("not_found", "请求的资源不存在。", 404)
            candidate = static_root / requested
            try:
                if candidate.is_symlink():
                    _fail("not_found", "请求的资源不存在。", 404)
                resolved = candidate.resolve(strict=True)
                if not resolved.is_relative_to(static_root) or not resolved.is_file():
                    raise FileNotFoundError
            except (FileNotFoundError, OSError):
                if Path(requested).suffix:
                    _fail("not_found", "请求的资源不存在。", 404)
                resolved = (static_root / "index.html").resolve(strict=True)
            content = resolved.read_bytes()
            content_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
            if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
                content_type += "; charset=utf-8"
            self._headers(200, content_type, len(content))
            if not head_only:
                self.wfile.write(content)

        def _handle(self, method: str) -> None:
            head_only = method == "HEAD"
            if method not in {"GET", "HEAD"}:
                self._json(
                    405,
                    {"error": {"code": "method_not_allowed", "message": "只允许 GET 和 HEAD。"}},
                    head_only=head_only,
                )
                return
            try:
                if not _valid_local_request(self):
                    _fail("invalid_origin", "只接受本机同源请求。", 403)
                request_path = urlsplit(self.path).path
                if request_path.startswith("/api/"):
                    self._json(200, _api_response(repository, request_path), head_only=head_only)
                else:
                    self._static(request_path, head_only=head_only)
            except Exception as error:  # 不向浏览器泄露意外实现细节。
                self._error(error, head_only=head_only)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_HEAD(self) -> None:
            self._handle("HEAD")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_PATCH(self) -> None:
            self._handle("PATCH")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

        def do_OPTIONS(self) -> None:
            self._handle("OPTIONS")

    return ReviewRequestHandler


def create_server(
    repository: ReviewRepository,
    static_root: Path | None = None,
    *,
    port: int = 0,
) -> ReviewerHttpServer:
    """创建但不启动只绑定回环地址的评审服务。"""
    supplied_static = Path(__file__).with_name("_reviewer_static") if static_root is None else static_root
    if supplied_static.is_symlink():
        _fail("missing_build", "前端资源目录不能是符号链接。", 400)
    try:
        resolved_static = supplied_static.resolve(strict=True)
    except OSError:
        _fail("missing_build", "未找到 wheel 内的前端资源。", 400)
    if not resolved_static.is_dir() or not (resolved_static / "index.html").is_file():
        _fail("missing_build", "未找到 wheel 内的前端资源。", 400)
    return ReviewerHttpServer(
        ("127.0.0.1", port),
        _handler_factory(repository, resolved_static),
    )


def _arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="只读查看一个目录中的 mdpolish full review JSON。")
    parser.add_argument("--review-dir", required=True, help="只包含直属 *.review.json 的明确目录")
    parser.add_argument("--port", type=int, default=0, help="本机端口；默认 0 表示自动选择")
    arguments = parser.parse_args(argv)
    if arguments.port < 0 or arguments.port > 65535:
        parser.error("--port 必须在 0 到 65535 之间")
    return arguments


def _serve(argv: list[str] | None = None) -> None:
    arguments = _arguments(argv)
    repository = ReviewRepository(arguments.review_dir)
    try:
        server = create_server(repository, port=arguments.port)
    except OSError as error:
        raise ReviewDataError("server_error", "无法启动本地评审服务。", 500) from error
    port = server.server_address[1]
    print(
        f"mdpolish 评审器已启动：http://127.0.0.1:{port}（{len(repository.documents)} 份文档）",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> None:
    """运行命令行入口。预期启动失败转换成不带 traceback 的消息。"""
    try:
        _serve(argv)
    except ReviewDataError as error:
        raise SystemExit(f"评审器启动失败：{error}") from None


if __name__ == "__main__":
    main()
