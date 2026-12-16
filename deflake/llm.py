from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from deflake.config import load_config
from deflake.runner import DeflakeError

FIREWORKS_BASE_URL = "https://api.fireworks.ai/inference/v1"
FIREWORKS_API_KEY_ENV = "FIREWORKS_API_KEY"


class LLMError(DeflakeError):
    """Raised when the configured LLM cannot produce a usable response."""


@dataclass(frozen=True)
class LLMConfig:
    api_key: str
    base_url: str
    model: str
    timeout: float
    config_path: str | None = None


class LLMResponse(str):
    """LLM response text with metadata captured from the API call."""

    model: str
    served_model: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    llm_latency_seconds: float

    def __new__(
        cls,
        content: str,
        *,
        model: str,
        served_model: str | None,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        total_tokens: int | None,
        llm_latency_seconds: float,
    ) -> "LLMResponse":
        instance = super().__new__(cls, content)
        instance.model = model
        instance.served_model = served_model
        instance.prompt_tokens = prompt_tokens
        instance.completion_tokens = completion_tokens
        instance.total_tokens = total_tokens
        instance.llm_latency_seconds = llm_latency_seconds
        return instance


@dataclass(frozen=True)
class ParsedPatch:
    diagnosis: str
    patch: str
    fix_type: str | None = None
    confidence: str | None = None


def load_llm_config(
    model_override: str | None = None,
    *,
    project_root: Path | None = None,
    config_path: Path | None = None,
) -> LLMConfig:
    """Load the Fireworks API key from the environment and model ID from config."""
    resolved_config_path, data = load_config(
        project_root=project_root,
        config_path=config_path,
    )
    configured_model = data["llm"]["model"]
    model = (model_override or configured_model).strip()
    if not model:
        raise LLMError("LLM model ID must not be empty")

    api_key = os.getenv(FIREWORKS_API_KEY_ENV, "").strip()
    if not api_key:
        raise LLMError(
            f"{FIREWORKS_API_KEY_ENV} is not set; export your Fireworks API key"
        )

    try:
        timeout = float(os.getenv("DEFLAKE_LLM_TIMEOUT", "120"))
    except ValueError as exc:
        raise LLMError("DEFLAKE_LLM_TIMEOUT must be a number") from exc
    if timeout <= 0:
        raise LLMError("DEFLAKE_LLM_TIMEOUT must be positive")

    base_url = os.getenv("DEFLAKE_LLM_BASE_URL", "").strip() or FIREWORKS_BASE_URL
    return LLMConfig(
        api_key=api_key,
        base_url=base_url.rstrip("/"),
        model=model,
        timeout=timeout,
        config_path=str(resolved_config_path),
    )


def _http_post_json(url: str, headers: dict[str, str], payload: dict[str, object], timeout: float) -> dict[str, object]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        body = body[:2000]
        raise LLMError(f"LLM request failed with HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"LLM request failed: {exc.reason}") from exc
    except TimeoutError as exc:
        raise LLMError("LLM request timed out") from exc

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM returned invalid JSON: {raw[:1000]}") from exc
    if not isinstance(parsed, dict):
        raise LLMError("LLM returned a non-object JSON response")
    return parsed


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _call_fireworks(
    config: LLMConfig,
    system_prompt: str,
    user_prompt: str,
) -> LLMResponse:
    """Call Fireworks' OpenAI-compatible chat completions API (Nexus Auto)."""
    headers = {"Authorization": f"Bearer {config.api_key}"}
    payload = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
    }
    started = time.monotonic()
    response = _http_post_json(
        f"{config.base_url}/chat/completions",
        headers,
        payload,
        config.timeout,
    )
    latency_seconds = round(time.monotonic() - started, 4)
    try:
        choices = response["choices"]
        if not isinstance(choices, list) or not choices:
            raise KeyError("choices")
        message = choices[0]["message"]  # type: ignore[index]
        content = message["content"]  # type: ignore[index]
    except (KeyError, TypeError, IndexError) as exc:
        raise LLMError(f"unexpected Fireworks response: {response}") from exc

    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        content = "".join(parts)
    if not isinstance(content, str):
        raise LLMError("Fireworks response did not contain text content")

    usage = response.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    prompt_tokens = _int_or_none(usage.get("prompt_tokens"))
    completion_tokens = _int_or_none(usage.get("completion_tokens"))
    total_tokens = _int_or_none(usage.get("total_tokens"))
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        total_tokens = prompt_tokens + completion_tokens
    served_model = response.get("model") if isinstance(response.get("model"), str) else None

    return LLMResponse(
        content,
        model=config.model,
        served_model=served_model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        llm_latency_seconds=latency_seconds,
    )


def generate_patch(
    system_prompt: str,
    user_prompt: str,
    config: LLMConfig,
) -> LLMResponse:
    return _call_fireworks(config, system_prompt, user_prompt)


def parse_patch_result(text: str) -> ParsedPatch:
    """Extract diagnosis, patch, fix type, and confidence from the LLM JSON."""
    cleaned = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()

    data: object
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            raise LLMError(
                f"LLM response did not contain a JSON object: {text[:1000]}"
            )
        try:
            data = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(
                f"LLM response did not contain valid JSON: {text[:1000]}"
            ) from exc

    if not isinstance(data, dict):
        raise LLMError("LLM response must be a JSON object")

    diagnosis = (
        data.get("diagnosis")
        or data.get("root_cause")
        or data.get("explanation")
        or ""
    )
    patch = data.get("patch") or data.get("diff") or ""
    if not isinstance(diagnosis, str) or not isinstance(patch, str):
        raise LLMError("LLM response 'diagnosis' and 'patch' must be strings")

    raw_fix_type = data.get("fix_type", data.get("fixType"))
    if raw_fix_type is not None and not isinstance(raw_fix_type, str):
        raise LLMError("LLM response 'fix_type' must be a string")
    raw_confidence = data.get("confidence", data.get("confidence_note"))
    if raw_confidence is not None and not isinstance(raw_confidence, str):
        raise LLMError("LLM response 'confidence' must be a string")

    patch_lines = patch.strip().splitlines()
    if patch_lines and patch_lines[0].strip().startswith("```"):
        patch_lines = patch_lines[1:]
    if patch_lines and patch_lines[-1].strip() == "```":
        patch_lines = patch_lines[:-1]
    patch = "\n".join(patch_lines).strip()
    return ParsedPatch(
        diagnosis=diagnosis.strip(),
        patch=patch,
        fix_type=raw_fix_type.strip() if isinstance(raw_fix_type, str) and raw_fix_type.strip() else None,
        confidence=raw_confidence.strip() if isinstance(raw_confidence, str) and raw_confidence.strip() else None,
    )


def parse_patch_response(text: str) -> tuple[str, str]:
    """Backward-compatible helper returning (diagnosis, patch)."""
    result = parse_patch_result(text)
    return result.diagnosis, result.patch
