"""COD-067: small LLM helper for "improve this text" UI actions.

Stays intentionally minimal — one prompt, one return value. Larger AI flows
(task generation, story extraction) live in dedicated services.

Every call goes through ``llm_gateway`` (masks, timeout, errors): ``ask_model`` for a
system + user pair, ``call_lite`` for a single prompt to the lite model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cod_doc.services import llm_gateway, llm_privacy

if TYPE_CHECKING:
    from cod_doc.agent.adapters.base import Reasoning
    from cod_doc.config import Config
    from cod_doc.domain.json_types import JsonObject
    from cod_doc.services.llm_privacy import PrivacyPolicy


class AIBackendError(RuntimeError):
    """The LLM backend is unavailable or returned an error."""


@dataclass(frozen=True, slots=True)
class LiteReply:
    """Ответ лёгкой модели вместе с расходом токенов (RFC 28 §3.9, ACU-012).

    Куратор считает токены каждого прогона в ``agent_run``; голый текст
    ``_call_lite_raw`` этот счёт терял.
    """

    text: str
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class ImproveResult:
    """Improved text plus the metering info needed to record a trace row."""

    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0
    tool_calls: list[JsonObject] | None = field(default=None)


_SYSTEM_PROMPT = (
    "You are a senior technical-documentation editor. The user gives you a "
    "passage of project documentation and a short intent describing how it "
    "should be improved. Rewrite the passage according to that intent.\n\n"
    "Rules:\n"
    "- Preserve markdown formatting (lists, fences, headings, links).\n"
    "- Preserve the original language of the passage (do not translate).\n"
    "- Return ONLY the improved text — no explanation, no apology, no preface.\n"
    "- If the intent is empty, default to: tighten wording, fix grammar, "
    "keep the meaning."
)


#: Предел ожидания большой генерации: столько же ждал прямой клиент OpenAI до DEBT-100.
_GENERATION_TIMEOUT_S = 600.0


def node_policy(cfg: Config) -> PrivacyPolicy:
    """Встроенные и узловые маски; ``llm-ignore`` применяет тот, кто собирает промпт."""
    try:
        return llm_privacy.load_policy(None, extra_mask=cfg.privacy.mask)
    except llm_privacy.PrivacyConfigError as exc:
        raise AIBackendError(str(exc)) from exc


def mask_and_cut(cfg: Config, text: str, limit: int) -> str:
    """``llm_privacy.cut`` с масками узла: для вызова без политики проекта."""
    return llm_privacy.cut(node_policy(cfg), text, limit)


def ask_model(
    cfg: Config,
    system: str,
    user: str,
    *,
    model: str,
    max_tokens: int,
    temperature: float | None = None,
    reasoning: Reasoning | None = None,
    json: bool = False,
) -> llm_gateway.LLMReply:
    """Один вызов «система + пользователь» через ``llm_gateway``; сбой — ``AIBackendError``."""
    ctx = llm_gateway.GatewayContext(
        policy=node_policy(cfg), timeout_s=_GENERATION_TIMEOUT_S, retry_on_timeout=0
    )
    try:
        return llm_gateway.chat_sync(
            llm_gateway.adapter_from_config(cfg),
            ctx,
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning=reasoning,
            json=json,
        )
    except llm_gateway.LLMUnavailableError as exc:
        raise AIBackendError("LLM backend not configured: set the API key in /settings.") from exc
    except llm_gateway.LLMCallError as exc:
        raise AIBackendError(f"LLM call failed: {exc}") from exc


def improve_text(text: str, intent: str, *, cfg: Config) -> str:
    """Backwards-compatible wrapper — return only the improved text."""
    return improve_text_traced(text, intent, cfg=cfg).text


def improve_text_traced(text: str, intent: str, *, cfg: Config) -> ImproveResult:
    """Run the improve pass and return the suggestion together with usage stats.

    The route uses this when it wants to emit a trace row. The token counters
    fall back to 0 when the provider does not return usage data.

    Raises ``AIBackendError`` on any backend failure or when no API key is
    configured. The caller is expected to surface the message to the user.
    """
    import time

    if not text.strip():
        raise AIBackendError("Nothing to improve — text is empty.")

    user_msg = f"Intent: {intent.strip() or '(default)'}\n\nText:\n{text}"
    started = time.monotonic()
    reply = ask_model(cfg, _SYSTEM_PROMPT, user_msg, model=cfg.model, max_tokens=cfg.max_tokens)
    duration_ms = int((time.monotonic() - started) * 1000)
    return ImproveResult(
        text=(reply.message.content or "").strip(),
        model=cfg.model,
        input_tokens=reply.tokens_in,
        output_tokens=reply.tokens_out,
        duration_ms=duration_ms,
    )


# ── Doc meta suggestion ────────────────────────────────────────────────────


@dataclass
class DocMetaSuggestion:
    title: str
    doc_key: str
    type: str
    preamble: str


_DOC_SUGGEST_SYSTEM = """\
You are a documentation assistant. The user gives you a free-form description \
of a document they want to create (possibly in Russian or English). \
Infer the document metadata and return ONLY a JSON object — no other text.

JSON shape:
{
  "title": "<concise, professional document title>",
  "doc_key": "<kebab-slash path, e.g. guides/onboarding or api/auth-tokens>",
  "type": "<one of: module-spec|guide|architecture|vision|standard|execution-plan|decision|open-question>",
  "preamble": "<1-3 sentence summary of the document purpose, in the same language as the input>"
}

Rules:
- doc_key: lowercase, kebab, slashes allowed, no spaces, no file extension.
- type: pick the single best fit.
- title: in the same language as the user input.
- preamble: clean up and expand the user description into a proper one-paragraph summary.
- Respond ONLY with the JSON object, nothing else."""


def strip_fence(raw: str) -> str:
    """Ответ без markdown-ограждения: модель оборачивает JSON в ```` ```json ````."""
    text = raw.strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    return "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])


def suggest_doc_meta(description: str, *, cfg: Config) -> DocMetaSuggestion:
    """Call lite model to infer doc title, doc_key, type, and preamble from a free-form description.

    Uses ``cfg.lite_model`` when set, falls back to ``cfg.model``.
    Raises ``AIBackendError`` on failure.
    """
    import json as _json

    if not description.strip():
        raise AIBackendError("Description is empty.")

    reply = ask_model(
        cfg,
        _DOC_SUGGEST_SYSTEM,
        description.strip(),
        model=llm_gateway.lite_model(cfg),
        max_tokens=512,
        temperature=0.3,
        reasoning="off",
    )
    raw = strip_fence(reply.message.content or "")

    try:
        data = _json.loads(raw)
    except _json.JSONDecodeError as exc:
        raise AIBackendError(f"LLM returned invalid JSON: {exc}. Raw: {raw[:200]}") from exc

    return DocMetaSuggestion(
        title=str(data.get("title", "")).strip(),
        doc_key=str(data.get("doc_key", "")).strip().lower().replace(" ", "-"),
        type=str(data.get("type", "module-spec")).strip(),
        preamble=str(data.get("preamble", "")).strip(),
    )


# ── Low-level lite-model helper ────────────────────────────────────────────


def _call_lite_raw(prompt: str, cfg: Config, *, max_tokens: int = 1024) -> str:
    """Call the lite model with a single user message and return the raw string.

    Uses ``cfg.lite_model`` when set, falls back to ``cfg.model``.
    Raises ``AIBackendError`` on any failure.
    """
    return call_lite(prompt, cfg, max_tokens=max_tokens).text


def call_lite(
    prompt: str, cfg: Config, *, max_tokens: int = 1024, policy: PrivacyPolicy | None = None
) -> LiteReply:
    """То же, что ``_call_lite_raw``, плюс токены ответа — для учёта в прогоне.

    Идёт через ``llm_gateway`` (маска, таймаут, фолбэк рассуждений, ASI-008). Без
    ``policy`` действуют встроенные и узловые маски; ``llm-ignore`` применяет тот,
    кто собирает промпт. Расход не пишется: его считает вызывающий по ``LiteReply``.
    Рассуждения выключены намеренно: у reasoning-модели ``max_tokens`` — общий бюджет
    вывода, и они тратят его до первого токена ответа (``llm_gateway``).
    """
    try:
        adapter = llm_gateway.adapter_from_config(cfg)
        ctx = llm_gateway.GatewayContext(policy=policy or node_policy(cfg))
        reply = llm_gateway.chat_sync(
            adapter,
            ctx,
            [{"role": "user", "content": prompt}],
            model=llm_gateway.lite_model(cfg),
            max_tokens=max_tokens,
            temperature=0.3,
            reasoning="off",
        )
    except llm_gateway.LLMUnavailableError as exc:
        raise AIBackendError("LLM backend not configured: set the API key in /settings.") from exc
    except llm_gateway.LLMCallError as exc:
        raise AIBackendError(f"LLM call failed: {exc}") from exc
    return LiteReply(
        text=(reply.message.content or "").strip(),
        tokens_in=reply.tokens_in,
        tokens_out=reply.tokens_out,
    )
