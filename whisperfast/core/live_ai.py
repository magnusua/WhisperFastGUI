"""Send one live-transcript chunk to the AI provider already chosen in settings."""
from __future__ import annotations

from typing import Any, Dict

IMPROVE_INSTRUCTIONS = (
    "Clean this live speech transcript. Keep every speaker label and the same language. "
    "Fix punctuation, casing, and obvious recognition mistakes. "
    "Do not summarize, do not add facts, and do not drop lines. "
    "Reply with only the cleaned transcript."
)

_LIVE_CURSOR_TIMEOUT_S = 45.0


class LiveAiUnavailable(RuntimeError):
    """The selected provider has no key, so live cleanup cannot run."""


def improve_message(text: str) -> str:
    return IMPROVE_INSTRUCTIONS + "\n\n" + (text or "").strip()


def strip_model_fence(text: str) -> str:
    body = (text or "").strip()
    if not body.startswith("```"):
        return body
    lines = body.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def improve_transcript(provider_id: str, credentials: Dict[str, Any], text: str) -> str:
    from whisperfast.postprocess.providers import get_provider, normalize_provider_id

    pid = normalize_provider_id(provider_id)
    provider = get_provider(pid)
    creds = credentials or {}
    if not provider.has_api_credentials(creds):
        raise LiveAiUnavailable(pid)
    cleaned = strip_model_fence(_complete(pid, creds, improve_message(text)))
    if not reply_keeps_transcript(text, cleaned):
        raise RuntimeError("AI reply dropped most of the transcript")
    return cleaned


def reply_keeps_transcript(source: str, reply: str) -> bool:
    """A live cleanup may fix words, but it must not replace the chunk with a summary."""
    body = (reply or "").strip()
    if not body:
        return False
    source_words = len((source or "").split())
    reply_words = len(body.split())
    if source_words >= 8 and reply_words * 2 < source_words:
        return False
    return True


def _complete(provider_id: str, credentials: Dict[str, Any], message: str) -> str:
    if provider_id == "cursor":
        return _complete_cursor(credentials, message)
    if provider_id == "gemini":
        from whisperfast.postprocess.providers.gemini import generate_gemini, resolve_gemini_model

        model = resolve_gemini_model((credentials.get("gemini_model") or "").strip())
        return generate_gemini(credentials, model, message)
    if provider_id == "claude":
        from whisperfast.postprocess.providers.claude import (
            call_claude_messages,
            resolve_anthropic_api_key,
            resolve_claude_model,
        )

        key = resolve_anthropic_api_key((credentials.get("anthropic_api_key") or "").strip())
        model = resolve_claude_model((credentials.get("claude_model") or "").strip())
        return call_claude_messages(key, model, message)
    if provider_id == "copilot":
        from whisperfast.postprocess.providers.copilot import (
            call_azure_chat,
            resolve_azure_openai_api_key,
            resolve_azure_openai_api_version,
            resolve_azure_openai_deployment,
            resolve_azure_openai_endpoint,
        )

        return call_azure_chat(
            resolve_azure_openai_endpoint((credentials.get("azure_openai_endpoint") or "").strip()),
            resolve_azure_openai_api_key((credentials.get("azure_openai_api_key") or "").strip()),
            resolve_azure_openai_deployment((credentials.get("azure_openai_deployment") or "").strip()),
            resolve_azure_openai_api_version((credentials.get("azure_openai_api_version") or "").strip()),
            message,
        )
    if provider_id == "ollama":
        from whisperfast.postprocess.providers.ollama import (
            call_ollama_chat,
            resolve_ollama_base_url,
            resolve_ollama_model,
        )

        return call_ollama_chat(
            resolve_ollama_base_url((credentials.get("ollama_base_url") or "").strip()),
            resolve_ollama_model((credentials.get("ollama_model") or "").strip()),
            message,
        )
    if provider_id == "openai_compat":
        from whisperfast.postprocess.providers.openai_compat import (
            call_openai_chat,
            resolve_compat_api_key,
            resolve_compat_base_url,
            resolve_compat_model,
        )

        return call_openai_chat(
            resolve_compat_base_url((credentials.get("openai_compatible_base_url") or "").strip()),
            resolve_compat_api_key((credentials.get("openai_compatible_api_key") or "").strip()),
            resolve_compat_model((credentials.get("openai_compatible_model") or "").strip()),
            message,
        )
    raise LiveAiUnavailable(provider_id)


def _complete_cursor(credentials: Dict[str, Any], message: str) -> str:
    from whisperfast.config import BASE_DIR
    from whisperfast.postprocess.cursor_postprocess import (
        _call_with_timeout,
        _prepare_cursor_sdk,
        resolve_cursor_api_key,
    )

    api_key = resolve_cursor_api_key((credentials.get("cursor_api_key") or "").strip())
    if not api_key:
        raise LiveAiUnavailable("cursor")
    _prepare_cursor_sdk()
    from cursor_sdk import Agent, AgentOptions, LocalAgentOptions

    options = AgentOptions(
        api_key=api_key,
        model="composer-2.5",
        local=LocalAgentOptions(cwd=BASE_DIR),
    )
    result = _call_with_timeout(
        lambda: Agent.prompt(message, options),
        _LIVE_CURSOR_TIMEOUT_S,
    )
    if getattr(result, "status", None) == "error":
        detail = (
            getattr(result, "error_message", None)
            or getattr(result, "error_code", None)
            or "cursor agent failed"
        )
        raise RuntimeError(str(detail)[:300])
    return str(getattr(result, "result", "") or "")
