"""Provider selection and text/vision request helpers for AI services."""

import base64
from dataclasses import dataclass
import re
import time

from django.conf import settings


PROVIDER_ALIASES = {
    "gemini": "gemini",
    "claude": "claude",
    "anthropic": "claude",
    "openai": "openai",
    "codex": "openai",
}

_CLIENT_CACHE = {}


@dataclass
class AIResponse:
    text: str
    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int | None = None


class AIProviderConfigurationError(RuntimeError):
    pass


def get_provider_config(purpose=None):
    configured_name = getattr(settings, "AI_PROVIDER", "gemini").strip().lower()
    provider = PROVIDER_ALIASES.get(configured_name)
    if not provider:
        supported = ", ".join(PROVIDER_ALIASES)
        raise AIProviderConfigurationError(
            f"Unknown AI_PROVIDER '{configured_name}'. Choose one of: {supported}."
        )

    config = {
        "gemini": (
            getattr(settings, "GEMINI_API_KEY", ""),
            getattr(settings, "GEMINI_MODEL", "gemini-3.6-flash"),
        ),
        "claude": (
            getattr(settings, "ANTHROPIC_API_KEY", ""),
            getattr(settings, "ANTHROPIC_MODEL", "claude-sonnet-5"),
        ),
        "openai": (
            getattr(settings, "OPENAI_API_KEY", ""),
            getattr(
                settings,
                "CODEX_MODEL" if configured_name == "codex" else "OPENAI_MODEL",
                "gpt-5.1-codex" if configured_name == "codex" else "gpt-5.1",
            ),
        ),
    }
    api_key, model = config[provider]
    if purpose == "card_edit":
        override_model = getattr(settings, "AI_CARD_EDIT_MODEL", "").strip()
        if override_model:
            model = override_model
    return configured_name, provider, api_key.strip(), model.strip()


def provider_has_api_key():
    return bool(get_provider_config()[2])


def _get_openai_client(provider, api_key):
    base_url = (
        "https://generativelanguage.googleapis.com/v1beta/openai/"
        if provider == "gemini"
        else None
    )
    cache_key = (provider, api_key, base_url)
    client = _CLIENT_CACHE.get(cache_key)
    if client is None:
        from openai import OpenAI

        client_options = {"api_key": api_key}
        if base_url:
            client_options["base_url"] = base_url
        client = OpenAI(**client_options)
        _CLIENT_CACHE[cache_key] = client
    return client


def _get_anthropic_client(api_key):
    cache_key = ("claude", api_key, None)
    client = _CLIENT_CACHE.get(cache_key)
    if client is None:
        from anthropic import Anthropic

        client = Anthropic(api_key=api_key)
        _CLIENT_CACHE[cache_key] = client
    return client


def generate_text_with_usage(
    prompt,
    image_data_uri=None,
    max_tokens=None,
    purpose=None,
    system_prompt=None,
    json_mode=False,
) -> AIResponse:
    """Generate text and return text plus provider/model/token/latency metadata."""
    configured_name, provider, api_key, model = get_provider_config(purpose=purpose)
    if not api_key:
        key_names = {
            "gemini": "GEMINI_API_KEY",
            "claude": "ANTHROPIC_API_KEY (or CLAUDE_API_KEY)",
            "openai": "OPENAI_API_KEY (or CODEX_API_KEY)",
        }
        raise AIProviderConfigurationError(
            f"AI_PROVIDER is '{configured_name}', but {key_names[provider]} is not set."
        )

    started = time.perf_counter()
    if provider == "claude":
        text, input_tokens, output_tokens = _generate_with_claude(
            api_key, model, prompt, image_data_uri, max_tokens, system_prompt
        )
    else:
        text, input_tokens, output_tokens = _generate_with_openai_compatible(
            provider,
            api_key,
            model,
            prompt,
            image_data_uri,
            max_tokens=max_tokens,
            purpose=purpose,
            system_prompt=system_prompt,
            json_mode=json_mode,
        )
    latency_ms = max(0, round((time.perf_counter() - started) * 1000))
    return AIResponse(
        text=text,
        provider=provider,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=latency_ms,
    )


def generate_text(
    prompt,
    image_data_uri=None,
    max_tokens=None,
    purpose=None,
    system_prompt=None,
    json_mode=False,
):
    """Generate text. `max_tokens` caps output. `purpose` ("extraction", "card",
    or "card_edit") applies that task's reasoning-effort and model settings."""
    return generate_text_with_usage(
        prompt,
        image_data_uri=image_data_uri,
        max_tokens=max_tokens,
        purpose=purpose,
        system_prompt=system_prompt,
        json_mode=json_mode,
    ).text


def _generate_with_openai_compatible(
    provider,
    api_key,
    model,
    prompt,
    image_data_uri,
    max_tokens=None,
    purpose=None,
    system_prompt=None,
    json_mode=False,
):
    from openai import BadRequestError

    client = _get_openai_client(provider, api_key)

    content = prompt
    if image_data_uri:
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_data_uri}},
        ]

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": content})

    request = {"model": model, "messages": messages}
    effort_setting = {
        "extraction": "AI_EXTRACTION_REASONING_EFFORT",
        "card": "AI_CARD_REASONING_EFFORT",
        "card_edit": "AI_CARD_EDIT_REASONING_EFFORT",
    }.get(purpose)
    effort = getattr(settings, effort_setting, "").strip() if effort_setting else ""

    optional = {}
    if effort:
        optional["reasoning_effort"] = effort
    if json_mode:
        optional["response_format"] = {"type": "json_object"}
    if max_tokens:
        optional["max_tokens"] = max_tokens

    # Try full optional kwargs first; on BadRequestError drop unsupported ones cleanly.
    attempts = [optional]
    if "reasoning_effort" in optional:
        without_effort = {k: v for k, v in optional.items() if k != "reasoning_effort"}
        attempts.append(without_effort)
    if "max_tokens" in optional and provider == "openai":
        swapped = {
            ("max_completion_tokens" if k == "max_tokens" else k): v
            for k, v in optional.items()
        }
        attempts.append(swapped)
        if "reasoning_effort" in swapped:
            attempts.append({k: v for k, v in swapped.items() if k != "reasoning_effort"})
    if "response_format" in optional:
        attempts.append({k: v for k, v in optional.items() if k != "response_format"})
    if max_tokens:
        attempts.append({"max_tokens": max_tokens})
    attempts.append({})

    seen = set()
    response = None
    last_error = None
    for kwargs in attempts:
        sig = tuple(sorted((k, str(v)) for k, v in kwargs.items()))
        if sig in seen:
            continue
        seen.add(sig)
        try:
            response = client.chat.completions.create(**request, **kwargs)
            break
        except BadRequestError as exc:
            last_error = exc
            continue
    if response is None:
        raise last_error

    usage = getattr(response, "usage", None)
    input_tokens = getattr(usage, "prompt_tokens", None) if usage else None
    output_tokens = getattr(usage, "completion_tokens", None) if usage else None
    text = response.choices[0].message.content or ""
    return text, input_tokens, output_tokens


def _generate_with_claude(
    api_key, model, prompt, image_data_uri, max_tokens=None, system_prompt=None
):
    content = [{"type": "text", "text": prompt}]
    if image_data_uri:
        match = re.fullmatch(
            r"data:(image/[a-zA-Z0-9.+-]+);base64,(.+)",
            image_data_uri,
            flags=re.DOTALL,
        )
        if not match:
            raise ValueError("Claude reference images must be base64 image data.")
        media_type, encoded_image = match.groups()
        try:
            base64.b64decode(encoded_image, validate=True)
        except ValueError as exc:
            raise ValueError("The reference image is not valid base64 data.") from exc
        content.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": encoded_image,
            },
        })

    client = _get_anthropic_client(api_key)
    kwargs = {
        "model": model,
        "max_tokens": max_tokens or getattr(settings, "AI_MAX_TOKENS", 8192),
        "messages": [{"role": "user", "content": content}],
    }
    if system_prompt:
        kwargs["system"] = system_prompt
    response = client.messages.create(**kwargs)
    usage = getattr(response, "usage", None)
    input_tokens = getattr(usage, "input_tokens", None) if usage else None
    output_tokens = getattr(usage, "output_tokens", None) if usage else None
    text = "\n".join(
        block.text for block in response.content if getattr(block, "type", None) == "text"
    )
    return text, input_tokens, output_tokens
