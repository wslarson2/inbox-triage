"""Talks to the local llama.cpp server (OpenAI-compatible) on the host.

Messages never leave the server: the model runs on ala-wai-server-farm itself.
"""
import json
import os
import re

import httpx

LLM_URL = os.environ.get("LLM_URL", "http://host.docker.internal:8080/v1").rstrip("/")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen3")
TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "180"))


class LLMError(RuntimeError):
    pass


def _extract_json(text: str):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group())
        raise LLMError(f"model did not return JSON: {text[:200]!r}")


def chat(system: str, user: str, schema: dict | None = None, max_tokens: int = 600,
         temperature: float = 0.1, url: str | None = None):
    body = {
        "model": LLM_MODEL,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user + "\n/no_think"}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if schema:
        body["response_format"] = {"type": "json_object", "schema": schema}
    try:
        r = httpx.post(f"{(url or LLM_URL).rstrip('/')}/chat/completions", json=body, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        raise LLMError(f"cannot reach {url or LLM_URL}: {type(e).__name__}: {e}") from e
    if r.status_code >= 400:
        raise LLMError(f"LLM HTTP {r.status_code}: {r.text[:300]}")
    content = r.json()["choices"][0]["message"].get("content") or ""
    return _extract_json(content) if schema else re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()


def ping(url: str | None = None) -> dict:
    base = (url or LLM_URL).rstrip("/")
    try:
        r = httpx.get(f"{base}/models", timeout=5)
        r.raise_for_status()
        return {"ok": True, "url": base, "models": [m.get("id") for m in r.json().get("data", [])]}
    except Exception as e:
        return {"ok": False, "url": base, "error": f"{type(e).__name__}: {e}"}
