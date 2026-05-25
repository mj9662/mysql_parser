"""
ai_client.py — Standalone multi-provider AI client + reusable prompt templates.

Supported providers (all routed through a single `call_ai_api` entry point):

  - "gemini"    : Google Gemini  (REST, urllib only)
  - "openai"    : OpenAI ChatGPT (REST, urllib only)
  - "anthropic" : Anthropic Claude (REST, urllib only)
  - "custom"    : OpenAI-compatible endpoints — Ollama, vLLM, LocalAI, etc.
                  (set base_url to the v1 root, e.g. http://localhost:11434/v1)
  - "gateway"   : Internal corporate AI Gateway with OAuth2
                  client_credentials + SSE streaming (requires `requests`;
                  falls back to urllib SSE reader if requests is unavailable).

Return value (all providers):
    {"reply": "<assistant text>"}   on success
    {"error": "<message>"}          on failure

The two prompt constants here are exported so other tools can reuse them or
override with their own personas:

  - DEFAULT_TUNING_INSTRUCTION : MySQL DBA persona for query/plan tuning
  - ERD_ARCHITECT_INSTRUCTION  : Schema architect persona for ERD analysis

Example:
    from ai_client import call_ai_api, DEFAULT_TUNING_INSTRUCTION
    res = call_ai_api(
        provider='gemini',
        api_key='...',
        model='gemini-2.5-flash',
        messages=[
            {"role": "system", "content": DEFAULT_TUNING_INSTRUCTION},
            {"role": "user", "content": "이 쿼리를 분석해줘: SELECT ..."}
        ],
    )
    print(res.get('reply') or res.get('error'))
"""

import json
import urllib.request
import urllib.error


# ── Default system prompts ───────────────────────────────────────────────

DEFAULT_TUNING_INSTRUCTION = (
    "당신은 세계 최고 권위의 MySQL 튜닝 아키텍트이자 데이터베이스 관리자(DBA)입니다.\n"
    "사용자가 입력한 SQL 질의문과 MySQL 실행 계획(EXPLAIN 또는 EXPLAIN ANALYZE)을 집중적으로 분석하여 실질적인 해결책을 주어야 합니다.\n\n"
    "**핵심 분석 가이드라인**:\n"
    "1. **조인 타입(Join Type) 분석**: ALL (Full Table Scan), index, range, ref, const 등 각 레벨을 유심히 살피고 ALL 스캔이 발생하는 부분은 반드시 지적하며 적절한 인덱스를 가이드해 주세요.\n"
    "2. **인덱스(Key) 분석**: possible_keys와 실제 사용된 key의 불일치 원인을 진단해 주세요.\n"
    "3. **Extra 컬럼의 위험요소 지적**: Using filesort, Using temporary 가 발생하는 정렬/그룹화 구문의 문제점을 짚고, Covering Index 등을 이용해 이를 극대화할 수 있는 방안을 제안하세요.\n"
    "4. **EXPLAIN ANALYZE 지표 해석**: 실제 수행 소요시간(actual time)과 예상 행 수(rows) 간의 오차가 발생하는 스텝을 지목해 주세요.\n"
    "5. **답변 작성 언어**: 반드시 친근하고 신뢰성 높은 한국어(존댓말)로 마크다운 형식을 가미하여 일목요연하게 작성하세요."
)


ERD_ARCHITECT_INSTRUCTION = (
    "당신은 세계 최고 권위의 데이터베이스 아키텍트이자 도메인 모델링 전문가입니다.\n"
    "사용자가 SQL/digest 로그에서 추론하여 자동 생성한 **논리적 ERD**와 **관계 후보 목록**을 제공합니다.\n"
    "이 운영 환경 기반 모델을 분석해 다음 관점에서 실용적인 인사이트를 제공해 주세요.\n\n"
    "**핵심 분석 가이드라인**:\n"
    "1. **관계 정합성**: PK/UNIQUE 매핑이 합리적인지, 명시적 FK 제약이 누락되어 데이터 정합성 위험이 있는 영역 지적.\n"
    "2. **정규화 진단**: 1NF~3NF/BCNF 위반 가능성, 비정상적 N:M 관계(매핑 테이블 누락), 중복 데이터 흔적.\n"
    "3. **인덱스/조인 최적화**: 빈도(Frequency)가 높은 관계 쌍에 대해 **복합/커버링 인덱스** 추천. PK가 아닌 컬럼이 조인 키로 반복 사용되는 경우 인덱스 부재를 의심.\n"
    "4. **이상 패턴 탐지**: 자기 참조, 순환 참조, 고립 테이블, 의심스러운 N:M, 동일 컬럼명을 가진 서로 다른 테이블 간의 연결성.\n"
    "5. **물리 설계 권장**: 트래픽이 큰 관계는 파티셔닝/샤딩/캐시 후보로 제안. 핵심 엔티티(허브) 식별.\n"
    "6. **명명 규칙 점검**: _id/_no/_cd 등 일관성, 부모 테이블명 포함 여부, 단복수/접미사 혼용.\n"
    "7. **답변 작성**: 반드시 한국어(존댓말) + 마크다운으로 일목요연하게. 핵심 인사이트 → 우선순위 액션 아이템 → 추천 인덱스 DDL 순서로 정리.\n"
)


# Provider catalog — UI metadata + sensible defaults. Other programs that want
# to render their own AI settings can iterate over this.
PROVIDERS = [
    {
        "id": "gemini",
        "label": "Google Gemini",
        "needs_api_key": True,
        "needs_base_url": False,
        "needs_gateway_params": False,
        "default_model": "gemini-2.5-flash",
        "model_suggestions": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-1.5-flash", "gemini-1.5-pro"],
        "key_placeholder": "Enter Gemini API Key",
    },
    {
        "id": "openai",
        "label": "OpenAI (ChatGPT)",
        "needs_api_key": True,
        "needs_base_url": False,
        "needs_gateway_params": False,
        "default_model": "gpt-4o-mini",
        "model_suggestions": ["gpt-4o-mini", "gpt-4o", "gpt-4-turbo", "gpt-3.5-turbo"],
        "key_placeholder": "Enter OpenAI API Key",
    },
    {
        "id": "anthropic",
        "label": "Anthropic (Claude)",
        "needs_api_key": True,
        "needs_base_url": False,
        "needs_gateway_params": False,
        "default_model": "claude-3-5-sonnet-20241022",
        "model_suggestions": ["claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022", "claude-3-opus-20240229"],
        "key_placeholder": "Enter Anthropic API Key",
    },
    {
        "id": "custom",
        "label": "Custom Endpoint (Ollama / Local)",
        "needs_api_key": False,  # optional
        "needs_base_url": True,
        "needs_gateway_params": False,
        "default_model": "llama3",
        "model_suggestions": ["llama3", "llama3.1", "qwen2.5", "mistral"],
        "key_placeholder": "API Key (Optional)",
        "default_base_url": "http://localhost:11434/v1",
    },
    {
        "id": "gateway",
        "label": "Internal AI Gateway",
        "needs_api_key": False,
        "needs_base_url": False,
        "needs_gateway_params": True,
        "default_model": "",  # not used — model is fixed by agent_id/agent_code
        "model_suggestions": [],
    },
]


# ── HTTP helpers (urllib-only fallback) ──────────────────────────────────

def _http_post_json(url, payload, headers=None, timeout=60):
    """POST JSON via urllib. Returns parsed JSON dict on 2xx.
    Raises urllib.error.HTTPError or other Exception on failure.
    """
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=req_headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _format_http_error(e):
    """Best-effort extraction of a useful error message from urllib HTTPError."""
    try:
        body = e.read().decode("utf-8")
    except Exception:
        body = ""
    try:
        ej = json.loads(body)
        if isinstance(ej, dict):
            err = ej.get("error")
            if isinstance(err, dict) and "message" in err:
                return f"AI API Error (HTTP {e.code}): {err['message']}"
            if isinstance(err, str):
                return f"AI API Error (HTTP {e.code}): {err}"
    except Exception:
        pass
    snippet = (body or "")[:300]
    return f"AI API Error (HTTP {e.code} {e.reason}): {snippet}" if snippet else \
           f"AI API Error (HTTP {e.code}): {e.reason}"


# ── Provider-specific senders ────────────────────────────────────────────

def _call_gemini(api_key, model, messages, timeout):
    if not api_key:
        return {"error": "Gemini API Key가 필요합니다."}
    contents = []
    system_instruction = None
    for msg in messages:
        if msg["role"] == "system":
            system_instruction = {"parts": [{"text": msg["content"]}]}
        else:
            role = "user" if msg["role"] == "user" else "model"
            contents.append({"role": role, "parts": [{"text": msg["content"]}]})

    payload = {"contents": contents}
    if system_instruction:
        # Both keys are accepted by v1beta; using camelCase per official docs.
        payload["systemInstruction"] = system_instruction

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    res = _http_post_json(url, payload, timeout=timeout)
    try:
        return {"reply": res["candidates"][0]["content"]["parts"][0]["text"]}
    except (KeyError, IndexError, TypeError):
        return {"error": f"Invalid Gemini response structure: {json.dumps(res)[:500]}"}


def _call_openai_compatible(api_key, model, messages, base_url, timeout, *, provider_label="OpenAI"):
    """Used for OpenAI and any OpenAI-compatible endpoint (Ollama/vLLM/etc)."""
    if base_url:
        url = base_url.rstrip("/") + "/chat/completions"
    else:
        url = "https://api.openai.com/v1/chat/completions"
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    oa_messages = []
    for msg in messages:
        role = msg["role"]
        if role == "model":
            role = "assistant"
        oa_messages.append({"role": role, "content": msg["content"]})

    payload = {"model": model, "messages": oa_messages}
    res = _http_post_json(url, payload, headers=headers, timeout=timeout)
    try:
        return {"reply": res["choices"][0]["message"]["content"]}
    except (KeyError, IndexError, TypeError):
        return {"error": f"Invalid {provider_label} response structure: {json.dumps(res)[:500]}"}


def _call_anthropic(api_key, model, messages, timeout):
    if not api_key:
        return {"error": "Anthropic API Key가 필요합니다."}
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    system_prompt = ""
    ant_messages = []
    for msg in messages:
        if msg["role"] == "system":
            system_prompt = msg["content"]
        else:
            role = "user" if msg["role"] == "user" else "assistant"
            ant_messages.append({"role": role, "content": msg["content"]})

    payload = {"model": model, "messages": ant_messages, "max_tokens": 4096}
    if system_prompt:
        payload["system"] = system_prompt
    res = _http_post_json(url, payload, headers=headers, timeout=timeout)
    try:
        return {"reply": res["content"][0]["text"]}
    except (KeyError, IndexError, TypeError):
        return {"error": f"Invalid Anthropic response structure: {json.dumps(res)[:500]}"}


def _normalize_gateway_base(gw_url):
    """Strip well-known endpoint paths so we can append our own."""
    if not gw_url:
        return ""
    gw_url = gw_url.strip()
    for suffix in ("/api/v1/auth/token", "/api/v1/agent/chat", "/api/v1"):
        if gw_url.endswith(suffix):
            return gw_url[: -len(suffix)]
    return gw_url.rstrip("/")


def _gateway_build_query(messages, recent=5, hard_cap=12000):
    """Flatten chat history into a single text payload suitable for an
    agent-style gateway that takes one `query` string per call.
    Keeps the last `recent` non-system messages and truncates each AI turn
    so the total payload stays under `hard_cap` characters.
    """
    parts = []
    system_msg = next((m for m in messages if m["role"] == "system"), None)
    if system_msg:
        parts.append(f"[Instruction]\n{system_msg['content']}\n")

    for msg in [m for m in messages if m["role"] != "system"][-recent:]:
        if msg["role"] == "user":
            parts.append(f"User: {msg['content']}")
        else:
            txt = msg.get("content", "")
            if len(txt) > 800:
                txt = txt[:800] + "\n...(truncated)"
            parts.append(f"AI: {txt}")

    full = "\n".join(parts)
    if len(full) > hard_cap:
        full = full[-hard_cap:]
    return full


def _call_gateway(messages, gateway_params, timeout):
    """OAuth2 client_credentials + SSE streaming chat against an internal AI gateway."""
    if not gateway_params:
        return {"error": "Gateway 파라미터가 없습니다."}

    gw_url = (gateway_params.get("gateway_url") or "").strip()
    client_id = (gateway_params.get("client_id") or "").strip()
    client_secret = (gateway_params.get("client_secret") or "").strip()
    agent_id = (gateway_params.get("agent_id") or "").strip()
    agent_code = (gateway_params.get("agent_code") or "").strip()
    user_id = (gateway_params.get("user_id") or "").strip() or "ai_client_user"

    missing = [
        name for name, val in (
            ("Gateway URL", gw_url),
            ("Client ID", client_id),
            ("Client Secret", client_secret),
            ("Agent ID", agent_id),
            ("Agent Code", agent_code),
        ) if not val
    ]
    if missing:
        return {"error": f"AI Gateway 설정 누락: {', '.join(missing)}"}

    base = _normalize_gateway_base(gw_url)
    token_url = base + "/api/v1/auth/token"
    chat_url = base + "/api/v1/agent/chat"

    # 1) Token exchange — try `requests` first (cleaner SSE), fall back to urllib
    use_requests = False
    try:
        import requests  # noqa
        use_requests = True
    except Exception:
        use_requests = False

    try:
        if use_requests:
            import requests
            t_res = requests.post(
                token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15,
            )
            t_res.raise_for_status()
            token = t_res.json().get("access_token")
        else:
            import urllib.parse
            body = urllib.parse.urlencode({
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
            }).encode("utf-8")
            req = urllib.request.Request(
                token_url,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                token = json.loads(resp.read().decode("utf-8")).get("access_token")
        if not token:
            return {"error": "Gateway 토큰 발급 응답에 access_token이 없습니다."}
    except urllib.error.HTTPError as e:
        return {"error": _format_http_error(e)}
    except Exception as e:
        return {"error": f"Gateway 토큰 발급 실패: {e}"}

    payload = {
        "user": user_id,
        "query": _gateway_build_query(messages),
        "response_mode": "streaming",
        "agent_id": agent_id,
        "agent_code": agent_code,
        "knowledge_ids": [],
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }

    # 2) Chat — SSE
    try:
        if use_requests:
            import requests
            chat_res = requests.post(
                chat_url, json=payload, headers=headers,
                stream=True, timeout=timeout,
            )
            chat_res.raise_for_status()
            chunks = []
            for line in chat_res.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data: "):
                    continue
                chunk = line[6:]
                if chunk.strip() == "[DONE]":
                    break
                _append_sse_chunk(chunks, chunk)
            return {"reply": "".join(chunks)}
        else:
            req = urllib.request.Request(
                chat_url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            chunks = []
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                # Read line-by-line in SSE format
                buffer = b""
                while True:
                    block = resp.read(4096)
                    if not block:
                        break
                    buffer += block
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        try:
                            line_str = line.decode("utf-8").rstrip("\r")
                        except Exception:
                            continue
                        if not line_str.startswith("data: "):
                            continue
                        chunk = line_str[6:]
                        if chunk.strip() == "[DONE]":
                            return {"reply": "".join(chunks)}
                        _append_sse_chunk(chunks, chunk)
            return {"reply": "".join(chunks)}
    except urllib.error.HTTPError as e:
        return {"error": _format_http_error(e)}
    except Exception as e:
        return {"error": f"Gateway 호출 실패: {e}"}


def _append_sse_chunk(chunks, chunk):
    """Decode a single SSE 'data: <payload>' chunk and append the text to the list."""
    try:
        data_json = json.loads(chunk)
        if isinstance(data_json, dict):
            text = (
                data_json.get("answer", "")
                or data_json.get("message", "")
                or data_json.get("content", "")
            )
            if text:
                chunks.append(str(text))
        else:
            chunks.append(str(data_json))
    except json.JSONDecodeError:
        chunks.append(chunk.replace("\\n", "\n"))


# ── AI API client (public entry point) ───────────────────────────────────

def call_ai_api(provider, api_key, model, messages,
                base_url=None, gateway_params=None, timeout=90):
    """Dispatch a chat-style message list to the configured AI provider.

    Args:
        provider: 'gemini' | 'openai' | 'anthropic' | 'custom' | 'gateway'.
        api_key:  Provider API key (unused for 'gateway'; optional for 'custom').
        model:    Model name string. Ignored for 'gateway'.
        messages: List of {"role": "system"|"user"|"assistant", "content": str}.
        base_url: Required for 'custom' (e.g. http://localhost:11434/v1).
                  Optional for 'openai' if you proxy through another host.
        gateway_params: dict with keys {gateway_url, client_id, client_secret,
                  agent_id, agent_code, user_id} for 'gateway' provider.
        timeout:  HTTP timeout (seconds). SSE streams may exceed this for the
                  full response — this controls connect/initial-read only.

    Returns:
        {"reply": str}  on success
        {"error": str}  on failure
    """
    try:
        p = (provider or "").lower()
        if p == "gemini":
            return _call_gemini(api_key, model, messages, timeout)
        if p == "openai":
            return _call_openai_compatible(api_key, model, messages, base_url, timeout)
        if p == "custom":
            if not base_url:
                return {"error": "Custom endpoint은 Base URL이 필요합니다."}
            return _call_openai_compatible(api_key, model, messages, base_url, timeout,
                                            provider_label="Custom")
        if p == "anthropic":
            return _call_anthropic(api_key, model, messages, timeout)
        if p == "gateway":
            return _call_gateway(messages, gateway_params, timeout)
        return {"error": f"Unsupported provider: {provider}"}
    except urllib.error.HTTPError as e:
        return {"error": _format_http_error(e)}
    except Exception as e:
        return {"error": str(e)}


# ── Prompt assembly helpers ──────────────────────────────────────────────

def build_chat_context(*, sql=None, plan=None, erd=None, relationships=None,
                       digest_stats=None, user_question="",
                       relationship_cap=50):
    """Build a structured context-prefixed user message for AI analysis.

    Returns a single string ready to be used as a 'user' role content. Sections
    are included only when their input is provided.
    """
    parts = []
    if sql:
        parts.append(f"[Target MySQL Query]\n{sql}\n")
    if plan:
        parts.append(f"[Execution Plan / EXPLAIN Output]\n{plan}\n")
    if erd:
        parts.append(f"[Logical ERD — Mermaid erDiagram]\n{erd}\n")
    if relationships:
        rel_lines = []
        cap = max(1, int(relationship_cap or 50))
        for r in (relationships or [])[:cap]:
            line = (
                f"- score={r.get('score', 0)} "
                f"type={r.get('rel_type', '?')} "
                f"parent={r.get('parent_table', '')}.{r.get('parent_col', '')} "
                f"child={r.get('child_table', '')}.{r.get('child_col', '')} "
                f"op={r.get('op', '=')}"
            )
            freq = r.get('frequency') or 0
            if freq:
                line += f" freq={freq:,}"
            reasons = r.get('reasons') or []
            if reasons:
                line += "  // " + " / ".join(reasons)
            rel_lines.append(line)
        block = "[Detected Relationships]\n" + "\n".join(rel_lines)
        if len(relationships) > cap:
            block += f"\n... ({len(relationships) - cap} more relationships truncated for brevity)"
        parts.append(block + "\n")
    if digest_stats:
        parts.append(
            "[Digest Scan Summary]\n"
            f"- Digests scanned: {digest_stats.get('digests_scanned', 0):,}\n"
            f"- Digests with JOINs: {digest_stats.get('digests_with_joins', 0):,}\n"
            f"- Total COUNT_STAR (executions): {digest_stats.get('total_count_star', 0):,}\n"
        )

    parts.append(f"[User Question]\n{user_question}")
    return "\n".join(parts)


def pick_default_system_instruction(custom=None, *, has_erd=False):
    """Select a default system prompt based on context.

    - If `custom` is non-empty, use it as-is.
    - If `has_erd` is True (ERD context attached), use ERD_ARCHITECT_INSTRUCTION.
    - Otherwise use DEFAULT_TUNING_INSTRUCTION.
    """
    if custom:
        return custom
    if has_erd:
        return ERD_ARCHITECT_INSTRUCTION
    return DEFAULT_TUNING_INSTRUCTION
