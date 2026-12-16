import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from deflake.llm import (
    FIREWORKS_BASE_URL,
    LLMConfig,
    LLMError,
    generate_patch,
    load_llm_config,
    parse_patch_result,
)


def write_config(path: Path, model: str) -> None:
    path.write_text(f'[llm]\nmodel = "{model}"\n', encoding="utf-8")


def test_load_llm_config_reads_model_from_file_and_key_from_env(tmp_path, monkeypatch) -> None:
    config_file = tmp_path / "deflake.toml"
    write_config(config_file, "auto")
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_test_key")
    monkeypatch.delenv("DEFLAKE_LLM_BASE_URL", raising=False)

    config = load_llm_config(project_root=tmp_path)

    assert config.api_key == "fw_test_key"
    assert config.model == "auto"
    assert config.base_url == FIREWORKS_BASE_URL == "https://api.fireworks.ai/inference/v1"
    assert config.config_path == str(config_file.resolve())


def test_load_llm_config_model_override(tmp_path, monkeypatch) -> None:
    config_file = tmp_path / "deflake.toml"
    write_config(config_file, "auto")
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_test_key")
    monkeypatch.delenv("DEFLAKE_LLM_BASE_URL", raising=False)

    config = load_llm_config("auto", project_root=tmp_path)
    assert config.model == "auto"

    overridden = load_llm_config("glm-5p3", project_root=tmp_path)
    assert overridden.model == "glm-5p3"


def test_load_llm_config_requires_fireworks_api_key(tmp_path, monkeypatch) -> None:
    config_file = tmp_path / "deflake.toml"
    write_config(config_file, "auto")
    monkeypatch.delenv("FIREWORKS_API_KEY", raising=False)
    monkeypatch.delenv("DEFLAKE_LLM_BASE_URL", raising=False)

    with pytest.raises(LLMError):
        load_llm_config(project_root=tmp_path)


def test_generate_patch_calls_fireworks_chat_completions(tmp_path) -> None:
    seen: dict[str, object] = {}
    response_content = json.dumps(
        {
            "diagnosis": "root cause",
            "fix_type": "app fix",
            "confidence": "high",
            "patch": "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b",
        }
    )
    response_payload = json.dumps(
        {
            "model": "glm-5p3",
            "choices": [{"message": {"role": "assistant", "content": response_content}}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 20,
                "total_tokens": 30,
            },
        }
    ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            seen["path"] = self.path
            seen["authorization"] = self.headers.get("Authorization")
            seen["payload"] = json.loads(self.rfile.read(length).decode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_payload)))
            self.end_headers()
            self.wfile.write(response_payload)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        config = LLMConfig(
            api_key="fw_test_key",
            base_url=f"http://127.0.0.1:{port}/inference/v1",
            model="auto",
            timeout=5,
        )
        result = generate_patch("system prompt", "user prompt", config)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result == response_content
    assert result.model == "auto"
    assert result.served_model == "glm-5p3"
    assert result.prompt_tokens == 10
    assert result.completion_tokens == 20
    assert result.total_tokens == 30
    assert result.llm_latency_seconds >= 0
    assert seen["path"] == "/inference/v1/chat/completions"
    assert seen["authorization"] == "Bearer fw_test_key"
    payload = seen["payload"]
    assert payload["model"] == "auto"
    assert payload["messages"] == [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "user prompt"},
    ]


def test_parse_patch_result_reads_fix_type_and_confidence() -> None:
    parsed = parse_patch_result(
        json.dumps(
            {
                "diagnosis": "root cause",
                "fix_type": "test change",
                "confidence": "medium",
                "patch": "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b",
            }
        )
    )
    assert parsed.diagnosis == "root cause"
    assert parsed.fix_type == "test change"
    assert parsed.confidence == "medium"
    assert parsed.patch.startswith("--- a/x.py")


def test_parse_patch_result_extracts_diff_and_cleans_diagnosis() -> None:
    diagnosis_with_diff = (
        "The deadline includes a blocking cache miss.\n\n"
        "```diff\n"
        "--- a/demo/tests/test_flaky.py\n"
        "+++ b/demo/tests/test_flaky.py\n"
        "@@ -1 +1 @@\n"
        "-assert elapsed < 0.04\n"
        "+assert elapsed < 0.5\n"
        "```\n"
    )
    parsed = parse_patch_result(
        json.dumps(
            {
                "diagnosis": diagnosis_with_diff,
                "fix_type": "test change",
                "confidence": "medium",
                "patch": "",
            }
        )
    )
    assert parsed.patch.startswith("--- a/demo/tests/test_flaky.py")
    assert "@@" in parsed.patch
    assert "The deadline includes a blocking cache miss." in parsed.diagnosis
    assert "@@" not in parsed.diagnosis
    assert "--- a/" not in parsed.diagnosis


def test_parse_patch_result_removes_embedded_patch_from_diagnosis() -> None:
    parsed = parse_patch_result(
        json.dumps(
            {
                "diagnosis": (
                    "The lock is missing.\n"
                    "--- a/demo/app.py\n"
                    "+++ b/demo/app.py\n"
                    "@@ -1 +1 @@\n"
                    "-old\n"
                    "+new\n"
                ),
                "fix_type": "app fix",
                "patch": "--- a/demo/app.py\n+++ b/demo/app.py\n@@ -1 +1 @@\n-old\n+new",
            }
        )
    )
    assert parsed.diagnosis == "The lock is missing."
    assert "@@" not in parsed.diagnosis
