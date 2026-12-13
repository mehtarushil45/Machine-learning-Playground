"""Enterprise AI Copilot Service.

Provides real-time, context-aware LLM assistance for the ML Playground.
Supports Google Gemini, Groq, OpenAI, and Local Ollama via asynchronous HTTP.
Dynamically injects active Python code, dataset schema, and terminal error tracebacks.
Zero-dependency fallback ensures resilient operation without crashing on missing packages.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from app.config import settings
from app.core.security import validate_outbound_url

logger = logging.getLogger(__name__)

# Ensure workspace root .env is loaded on module import
try:
    from pathlib import Path
    from dotenv import load_dotenv
    for _env_path in (
        Path.cwd() / ".env",
        Path(__file__).resolve().parents[4] / ".env",
        Path(__file__).resolve().parents[3] / ".env",
        Path(__file__).resolve().parents[2] / ".env",
    ):
        if _env_path.exists():
            load_dotenv(_env_path)
            break
except Exception:
    pass


def _sync_http_post(
    url: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15.0,
) -> tuple[int, Dict[str, Any], str]:
    """Execute synchronous JSON HTTP POST using Python's standard library.
    
    Returns (status_code, json_dict, error_string).
    """
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)

    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            content = resp.read().decode("utf-8")
            try:
                data = json.loads(content)
            except Exception:
                data = {}
            return status, data, ""
    except urllib.error.HTTPError as exc:
        raw_body = exc.read().decode("utf-8") if exc.fp else str(exc)
        try:
            err_json = json.loads(raw_body)
            err_msg = err_json.get("error", {}).get("message", raw_body)
        except Exception:
            err_msg = raw_body
        return exc.code, {}, err_msg
    except Exception as exc:
        return 500, {}, str(exc)


class CopilotService:
    @classmethod
    def get_provider_and_key(cls) -> tuple[str, str, str, str]:
        """Resolve AI provider, API key, model, and base URL from environment/settings."""
        provider = (
            getattr(settings, "ai_copilot_provider", "")
            or os.environ.get("AI_COPILOT_PROVIDER", "")
            or ""
        ).strip().lower()

        gemini_key = os.environ.get("GEMINI_API_KEY") or getattr(settings, "gemini_api_key", "")
        groq_key = os.environ.get("GROQ_API_KEY") or getattr(settings, "groq_api_key", "")
        openai_key = os.environ.get("OPENAI_API_KEY") or getattr(settings, "openai_api_key", "")
        custom_key = os.environ.get("AI_COPILOT_API_KEY") or getattr(settings, "ai_copilot_api_key", "")
        model = os.environ.get("AI_COPILOT_MODEL") or getattr(settings, "ai_copilot_model", "")
        base_url = os.environ.get("AI_COPILOT_BASE_URL") or getattr(settings, "ai_copilot_base_url", "")


        # Auto-detect if provider not explicitly set
        if not provider:
            if gemini_key:
                provider = "gemini"
            elif groq_key:
                provider = "groq"
            elif openai_key:
                provider = "openai"
            elif custom_key:
                provider = "custom"
            else:
                provider = "gemini"  # Default target

        # Resolve key and default model based on provider
        api_key = custom_key
        if provider == "gemini":
            api_key = api_key or gemini_key
            model = model or "gemini-flash-lite-latest"
        elif provider == "groq":
            api_key = api_key or groq_key
            model = model or "llama-3.3-70b-versatile"
            base_url = base_url or "https://api.groq.com/openai/v1"
        elif provider == "openai":
            api_key = api_key or openai_key
            model = model or "gpt-4o-mini"
            base_url = base_url or "https://api.openai.com/v1"
        elif provider == "ollama":
            model = model or "qwen2.5-coder:7b"
            base_url = base_url or "http://localhost:11434/v1"

        return provider, api_key, model, base_url

    @classmethod
    def get_status(cls) -> Dict[str, Any]:
        """Return readiness status of the AI Copilot."""
        provider, api_key, model, base_url = cls.get_provider_and_key()
        is_configured = bool(api_key or provider == "ollama")
        return {
            "configured": is_configured,
            "provider": provider,
            "model": model,
            "requires_key": provider != "ollama",
        }

    @classmethod
    async def generate_response(
        cls,
        prompt: str,
        code_context: Optional[str] = None,
        dataset_name: Optional[str] = None,
        dataset_schema: Optional[Dict[str, Any]] = None,
        error_traceback: Optional[str] = None,
        chat_history: Optional[List[Dict[str, str]]] = None,
        policy: str = "full",
    ) -> Dict[str, Any]:
        """Generate real-time AI response using configured LLM provider."""
        provider, api_key, model, base_url = cls.get_provider_and_key()

        if policy == "off":
            return {
                "reply": (
                    "⚠️ **[Copilot Policy Restricted]**\n\n"
                    "AI Copilot is disabled by the instructor classroom policy for this session."
                ),
                "provider": provider,
                "model": model,
                "allowed": False,
                "configured": True,
            }

        if not api_key and provider != "ollama":
            return {
                "reply": (
                    "⚠️ **[AI Copilot Not Configured]**\n\n"
                    "To enable real-time AI responses, please configure an API key in your environment:\n\n"
                    "• **Google Gemini:** Set `GEMINI_API_KEY` in `.env` (Recommended, free tier available)\n"
                    "• **Groq:** Set `GROQ_API_KEY` in `.env` (Fast Llama-3.3 inference)\n"
                    "• **OpenAI:** Set `OPENAI_API_KEY` in `.env` (`gpt-4o-mini`)\n"
                    "• **Local Ollama:** Set `AI_COPILOT_PROVIDER=ollama` and run Ollama locally.\n\n"
                    "No hardcoded questions or static templates are stored on this platform."
                ),
                "provider": provider,
                "model": model,
                "allowed": True,
                "configured": False,
            }

        # Build context-rich system prompt
        system_instructions = (
            "You are Antigravity ML Copilot, an enterprise-grade AI data science & MLOps pair-programmer "
            "embedded in the ML Playground workbench. You assist with scikit-learn pipelines, model training, "
            "feature engineering, metrics interpretation, hyperparameter tuning, and error resolution.\n\n"
            "Guidelines:\n"
            "1. Answer concisely, technically, and accurately.\n"
            "2. When writing Python code, use idiomatic scikit-learn, pandas, and numpy.\n"
            "3. Refer directly to the user's active code, dataset columns, and errors if provided.\n"
        )

        if policy == "explain-only":
            system_instructions += (
                "\n[Policy Restriction: Explain-Only Mode]\n"
                "The instructor has set Explain-Only mode. Explain ML concepts, math, logic, and debugging hints, "
                "but DO NOT provide full copy-paste solutions or write complete pipelines for the student."
            )

        context_blocks: List[str] = []
        if dataset_name:
            context_blocks.append(f"Active Dataset: {dataset_name}")
        if dataset_schema:
            context_blocks.append(f"Dataset Schema / Features: {dataset_schema}")
        if code_context and code_context.strip():
            snippet = code_context.strip()
            if len(snippet) > 4000:
                snippet = snippet[:4000] + "\n# ... [truncated]"
            context_blocks.append(f"Current Code in Studio:\n```python\n{snippet}\n```")
        if error_traceback and error_traceback.strip():
            context_blocks.append(f"Recent Execution Error Traceback:\n```\n{error_traceback.strip()}\n```")

        context_text = "\n\n".join(context_blocks)
        if context_text:
            system_instructions += f"\n\n--- Active Studio Context ---\n{context_text}"

        try:
            if provider == "gemini":
                return await cls._call_gemini(api_key, model, system_instructions, prompt, chat_history)
            elif provider in ("openai", "groq", "ollama", "custom"):
                return await cls._call_openai_compatible(
                    api_key, model, base_url, system_instructions, prompt, chat_history, provider
                )
            else:
                return await cls._call_gemini(api_key, model, system_instructions, prompt, chat_history)
        except Exception as exc:
            logger.exception("AI Copilot request failed: %s", exc)
            safe_err = re.sub(r"([?&]key=)[^&\s]+", r"\1***", str(exc))
            return {
                "reply": f"❌ **[Copilot Connection Error]**\n\nFailed to reach AI provider `{provider}`: {safe_err}",
                "provider": provider,
                "model": model,
                "allowed": True,
                "configured": True,
                "error": safe_err,
            }

    _GEMINI_FALLBACK_MODELS = (
        "gemini-flash-lite-latest",
        "gemini-3.5-flash-lite",
        "gemini-flash-latest",
        "gemini-3.8-flash",
        "gemini-pro-latest",
    )

    @classmethod
    async def _call_gemini(
        cls,
        api_key: str,
        model: str,
        system_instruction: str,
        prompt: str,
        chat_history: Optional[List[Dict[str, str]]],
    ) -> Dict[str, Any]:
        """Invoke Google Gemini REST API with automated fallback across stable models."""
        contents: List[Dict[str, Any]] = []

        # Add past turns if available
        if chat_history:
            for msg in chat_history[-6:]:
                role = "user" if msg.get("role") == "user" else "model"
                text = msg.get("text", "") or msg.get("content", "")
                if text:
                    contents.append({"role": role, "parts": [{"text": text}]})

        # Add current user prompt
        contents.append({"role": "user", "parts": [{"text": prompt}]})

        payload = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": contents,
            "generationConfig": {
                "temperature": 0.4,
                "maxOutputTokens": 2048,
            },
        }

        # Candidate models to try in sequence
        models_to_try = [model]
        for fb in cls._GEMINI_FALLBACK_MODELS:
            if fb not in models_to_try:
                models_to_try.append(fb)

        last_err = ""
        for m in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
            headers = {"x-goog-api-key": api_key} if api_key else {}
            status, data, err_msg = await asyncio.to_thread(_sync_http_post, url, payload, headers)
            if status == 200:
                candidates = data.get("candidates", [])
                if not candidates:
                    return {
                        "reply": "No response returned from Gemini.",
                        "provider": "gemini",
                        "model": m,
                        "allowed": True,
                        "configured": True,
                    }

                text_parts = candidates[0].get("content", {}).get("parts", [])
                reply = "".join(p.get("text", "") for p in text_parts)
                return {
                    "reply": reply or "Received empty response from Gemini.",
                    "provider": "gemini",
                    "model": m,
                    "allowed": True,
                    "configured": True,
                }

            last_err = f"HTTP {status}: {err_msg}"
            # Immediate fail if API key itself is invalid
            if status == 400 and ("API_KEY_INVALID" in err_msg.upper() or ("INVALID_ARGUMENT" in err_msg.upper() and "KEY" in err_msg.upper())):
                raise RuntimeError(f"Invalid Gemini API key configured: {err_msg}")

            # For 503 (demand spike), 404 (model deprecated), or 429, try next model in fallback list
            logger.warning("Gemini model '%s' failed (%s). Retrying with next available model...", m, last_err)

        if "429" in last_err or "QUOTA" in last_err.upper():
            raise RuntimeError(f"Gemini Free Tier Rate Limit reached. Please wait a minute before retrying, or configure an alternative key (Groq / OpenAI) in .env.")
        if "503" in last_err or "DEMAND" in last_err.upper():
            raise RuntimeError(f"Google Gemini is temporarily experiencing high server demand. Please try sending your query again in a few moments.")
        raise RuntimeError(f"Gemini API returned {last_err}")

    @classmethod
    async def _call_openai_compatible(
        cls,
        api_key: str,
        model: str,
        base_url: str,
        system_instruction: str,
        prompt: str,
        chat_history: Optional[List[Dict[str, str]]],
        provider: str,
    ) -> Dict[str, Any]:
        """Invoke OpenAI / Groq / Ollama / Custom compatible endpoint."""
        safe_base_url = validate_outbound_url(
            base_url,
            allow_private=(provider == "ollama"),
            raise_http=False,
        )
        endpoint = f"{safe_base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        messages = [{"role": "system", "content": system_instruction}]

        if chat_history:
            for msg in chat_history[-6:]:
                role = "user" if msg.get("role") == "user" else "assistant"
                text = msg.get("text", "") or msg.get("content", "")
                if text:
                    messages.append({"role": role, "content": text})

        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.4,
            "max_tokens": 2048,
        }

        status, data, err_msg = await asyncio.to_thread(_sync_http_post, endpoint, payload, headers)
        if status != 200:
            raise RuntimeError(f"{provider.capitalize()} API returned HTTP {status}: {err_msg}")

        choices = data.get("choices", [])
        if not choices:
            return {
                "reply": f"No response choices returned from {provider}.",
                "provider": provider,
                "model": model,
                "allowed": True,
                "configured": True,
            }

        reply = choices[0].get("message", {}).get("content", "")
        return {
            "reply": reply or f"Received empty response from {provider}.",
            "provider": provider,
            "model": model,
            "allowed": True,
            "configured": True,
        }
