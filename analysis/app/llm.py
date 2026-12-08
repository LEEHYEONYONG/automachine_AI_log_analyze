"""LLM과 임베딩을 부르는 곳. LLM_PROVIDER로 고른다.

    ollama  (기본) PC 개발: OLLAMA_URL의 /api/chat, /api/embed — 예전과 같다
    bedrock        서버 배포: Amazon Bedrock Converse(BEDROCK_MODEL)와 Titan 임베딩(BEDROCK_EMBED_MODEL)

부르는 쪽(foreman, handover, manual)은 Ollama 모양 그대로 쓴다:
    chat(messages, tools=..., format=schema) → {"role": "assistant", "content": "...", "tool_calls": [...]}
Bedrock 쪽은 여기서 Ollama 모양과 Converse 모양을 서로 바꾼다.

오류는 httpx.HTTPError의 하위 클래스(LLMError)로 올린다 → 부르는 쪽의 except httpx.HTTPError가 그대로 잡는다.
"""
import json
import os
import re
import time
import uuid

import httpx

PROVIDER = os.getenv("LLM_PROVIDER", "ollama")
OLLAMA_URL = os.getenv("OLLAMA_URL")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:7b-instruct-q4_K_M")
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")
BEDROCK_MODEL = os.getenv("BEDROCK_MODEL", "qwen.qwen3-vl-235b-a22b")
BEDROCK_EMBED_MODEL = os.getenv("BEDROCK_EMBED_MODEL", "amazon.titan-embed-text-v2:0")
EMBED_DIMS = 1024                   # db/init/01_schema.sql 의 vector(1024) 와 같아야 한다
AWS_REGION = os.getenv("AWS_REGION", "ap-southeast-2")
MAX_TOKENS = 2048

JSON_RULE = "\n\n아래 JSON 스키마에 맞는 JSON 객체 하나만 답한다. 앞뒤에 다른 글이나 ``` 를 붙이지 않는다.\n"


class LLMError(httpx.HTTPError):
    """Bedrock 호출 실패. httpx.HTTPError로 잡히게 해서 기존 오류 처리(503 등)를 그대로 쓴다."""


def model_name():
    return BEDROCK_MODEL if PROVIDER == "bedrock" else LLM_MODEL


# ---------------- 대화 ----------------

def chat(messages, tools=None, format=None, timeout=180, num_ctx=8192, model=None):
    model = model or model_name()
    if PROVIDER != "bedrock":
        extra = {k: v for k, v in (("tools", tools), ("format", format)) if v is not None}
        res = httpx.post(f"{OLLAMA_URL}/api/chat", timeout=timeout, json={
            "model": model, "messages": messages, "stream": False,
            "options": {"temperature": 0, "num_ctx": num_ctx}, **extra})
        res.raise_for_status()
        return res.json()["message"]

    system, converse = _to_converse(messages, keep_tools=bool(tools))
    if format is not None:
        rule = JSON_RULE + json.dumps(format, ensure_ascii=False)
        _append_text(converse, "user", rule)
    params = {"modelId": model, "messages": converse,
              "inferenceConfig": {"maxTokens": MAX_TOKENS, "temperature": 0}}
    if system:
        params["system"] = [{"text": system}]
    if tools:
        params["toolConfig"] = {"tools": [_tool_spec(t) for t in tools]}
    out = _call(lambda: _client().converse(**params))["output"]["message"]["content"]
    content = "".join(b.get("text", "") for b in out).strip()
    calls = [{"function": {"name": b["toolUse"]["name"], "arguments": b["toolUse"].get("input") or {}},
              "id": b["toolUse"]["toolUseId"]} for b in out if "toolUse" in b]
    if format is not None:
        content = _json_object(content)
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return message


def _tool_spec(tool):
    f = tool["function"]
    return {"toolSpec": {"name": f["name"], "description": f.get("description", f["name"]),
                         "inputSchema": {"json": f.get("parameters") or {"type": "object", "properties": {}}}}}


def _append_text(converse, role, text):
    """Converse는 user/assistant가 번갈아 와야 한다. 같은 역할이 이어지면 한 메시지로 합친다."""
    if converse and converse[-1]["role"] == role:
        converse[-1]["content"].append({"text": text})
    else:
        converse.append({"role": role, "content": [{"text": text}]})


def _to_converse(messages, keep_tools):
    """Ollama 메시지 목록 → (system 글, Converse 메시지 목록).

    keep_tools: 이번 호출에 도구를 넘기면 함수 호출·결과를 toolUse/toolResult 블록으로 둔다.
    도구 없이 부르는 호출(마지막 JSON 답)이나, 모델이 부르지 않았는데 코드가 채운 함수 결과는
    Converse가 짝 없는 toolResult를 받지 않으므로 글로 바꿔 넣는다.
    """
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    converse, pending = [], []          # pending: 아직 결과가 오지 않은 toolUseId (순서대로)
    for m in messages:
        role = m["role"]
        if role == "system":
            continue
        if role == "assistant":
            calls = m.get("tool_calls") or []
            if keep_tools and calls:
                blocks = [{"text": m["content"]}] if m.get("content") else []
                pending = []
                for c in calls:
                    cid = c.get("id") or f"t{uuid.uuid4().hex[:12]}"
                    pending.append(cid)
                    blocks.append({"toolUse": {"toolUseId": cid, "name": c["function"]["name"],
                                               "input": c["function"].get("arguments") or {}}})
                converse.append({"role": "assistant", "content": blocks})
            else:
                said = m.get("content") or ""
                said += "".join(f"\n[함수 호출] {c['function']['name']}"
                                f"({json.dumps(c['function'].get('arguments') or {}, ensure_ascii=False)})" for c in calls)
                _append_text(converse, "assistant", said.strip() or "(함수 호출)")
        elif role == "tool":
            if keep_tools and pending:
                block = {"toolResult": {"toolUseId": pending.pop(0), "content": [{"text": str(m["content"]) or "(빈 결과)"}]}}
                if converse and converse[-1]["role"] == "user" and any("toolResult" in b for b in converse[-1]["content"]):
                    converse[-1]["content"].append(block)
                else:
                    converse.append({"role": "user", "content": [block]})
            else:
                _append_text(converse, "user", f"[함수 결과: {m.get('name', '')}]\n{m['content']}")
        else:
            _append_text(converse, "user", m["content"])
    if converse and converse[0]["role"] != "user":
        converse.insert(0, {"role": "user", "content": [{"text": "(대화 시작)"}]})
    return system, converse


def _json_object(text):
    """모델이 JSON 앞뒤에 글이나 ```를 붙여도 첫 { 부터 마지막 } 까지를 꺼낸다. 없으면 ValueError."""
    found = re.search(r"\{.*\}", text, re.S)
    if not found:
        raise ValueError(f"JSON 답이 아님: {text[:200]}")
    json.loads(found.group(0))          # 깨진 JSON이면 여기서 ValueError
    return found.group(0)


# ---------------- 임베딩 ----------------

def embed(texts):
    if PROVIDER != "bedrock":
        res = httpx.post(f"{OLLAMA_URL}/api/embed", json={"model": EMBED_MODEL, "input": texts}, timeout=120)
        res.raise_for_status()
        return res.json()["embeddings"]
    vectors = []
    for t in texts:                     # Titan v2는 한 번에 글 하나
        body = json.dumps({"inputText": t[:30000], "dimensions": EMBED_DIMS, "normalize": True})
        res = _call(lambda: _client().invoke_model(modelId=BEDROCK_EMBED_MODEL, body=body,
                                                   contentType="application/json", accept="application/json"))
        vectors.append(json.loads(res["body"].read())["embedding"])
    return vectors


# ---------------- 상태 ----------------

_health = (0.0, None)


def health():
    """bedrock이면 키가 있는지와 짧은 호출 결과, ollama면 None (기존 검사를 쓴다).
    공개 주소의 GET이라 누가 계속 열어도 Bedrock을 계속 부르지 않게 결과를 60초 기억한다."""
    global _health
    if PROVIDER != "bedrock":
        return None
    if not os.getenv("AWS_ACCESS_KEY_ID"):
        return f"실패: Bedrock 키 없음 (Secret bedrock) — {BEDROCK_MODEL}"
    if time.monotonic() - _health[0] < 60:
        return _health[1]
    try:
        embed(["ok"])
        result = f"ok (bedrock {AWS_REGION}: {BEDROCK_MODEL}, {BEDROCK_EMBED_MODEL})"
    except httpx.HTTPError as e:
        result = f"실패: {e}"
    _health = (time.monotonic(), result)
    return result


# ---------------- boto3 ----------------

_bedrock = None


def _client():
    global _bedrock
    if _bedrock is None:
        import boto3
        from botocore.config import Config
        _bedrock = boto3.client("bedrock-runtime", region_name=AWS_REGION,
                                config=Config(read_timeout=180, retries={"max_attempts": 3, "mode": "standard"}))
    return _bedrock


def _call(fn):
    try:
        return fn()
    except Exception as e:              # botocore 오류(키 없음·권한·한도·시간 초과)를 한 종류로
        raise LLMError(f"Bedrock 호출 실패: {type(e).__name__}: {e}") from e

