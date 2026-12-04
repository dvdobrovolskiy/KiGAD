# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Minimal raw-HTTP LLM clients (stdlib only).

KiCad ships its own embedded Python, where installing SDKs is unreliable, so - like FreeGAD and
AutoGAD - the plugin talks to the APIs directly with urllib.

The agent speaks the Anthropic Messages shape everywhere (system blocks, tool_use / tool_result
blocks, usage.input_tokens ...). ClaudeClient sends that as-is (streamed, so text shows up while it
is written and long turns never hit an HTTP timeout); OpenAIClient translates it to the OpenAI Chat
Completions shape (OpenAI, OpenRouter, any compatible server) and the response back, so the agent
loop is provider-agnostic. make_client(cfg) picks the one the config selects.
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .provider_messages import (_map_effort, _translate_message, _translate_response,
                                _translate_usage, anthropic_messages)
from . import transport
from . import config as config_mod

API_URL = "https://api.anthropic.com/v1/messages"
MODELS_URL = "https://api.anthropic.com/v1/models"
WORKSPACES_URL = "https://api.anthropic.com/v1/organizations/workspaces?include_default=true&limit=100"
WORKSPACE_HEADER = "anthropic-workspace-id"
WORKSPACE_HINT = ("This key is not tied to one workspace, so Anthropic needs to be told which workspace to use: enter "
                  "its ID (Claude Console > Settings > Workspaces, column ID, looks like wrkspc_...) in the Workspace ID "
                  "field of Settings - or create a key that is scoped to a single workspace.")
API_VERSION = "2023-06-01"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
TIMEOUT_S = 600
RETRY_STATUSES = (429, 500, 502, 503, 504, 529)
MAX_RETRIES = 2


class ApiError(Exception):
    def __init__(self, status, body, retry_after=None):
        self.status = status
        self.body = body
        self.retry_after = retry_after
        msg = body
        try:
            j = json.loads(body)
            err = j.get("error")
            msg = (err.get("message") if isinstance(err, dict) else err) or body
        except Exception:
            pass
        super().__init__(f"API {status}: {msg}")


class Cancelled(Exception):
    """The user pressed Stop while a request was in flight."""


def _request(url, headers, body):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    req.add_header("Content-Type", "application/json")
    return req


def _http_error(e):
    try:
        txt = e.read().decode("utf-8", "replace")
    except Exception:
        txt = str(e)
    retry_after = None
    try:
        retry_after = float(e.headers.get("retry-after"))
    except Exception:
        pass
    return ApiError(e.code, txt, retry_after)


def _post(url, headers, body, timeout=TIMEOUT_S):
    try:
        with transport.urlopen(_request(url, headers, body), timeout=timeout, header_timeout=None) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise _http_error(e)


def _sleep(seconds, cancel):
    end = time.time() + seconds
    while time.time() < end:
        transport.check_budget()
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        time.sleep(0.1)


def _cache_control(ttl):
    cc = {"type": "ephemeral"}
    if ttl == "1h":
        cc["ttl"] = "1h"
    return cc


def _with_cache_breakpoint(messages, ttl=None):
    """Copy of `messages` with cache_control on the last block of the last message.

    The system prompt carries one breakpoint (board snapshot); this adds a second on the
    conversation tail, so each tool-use iteration re-reads the growing history from cache
    (a fraction of the input price) instead of paying full price for it again. Only the copy
    that goes on the wire is marked - the stored history stays untouched (append-only), which
    is what keeps both the cache prefix and the model's thinking blocks valid."""
    if not messages:
        return messages
    out = list(messages)
    last = dict(out[-1])
    content = last.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    elif isinstance(content, list):
        content = [dict(b) for b in content]
    else:
        return messages
    if content:
        content[-1] = dict(content[-1])
        content[-1]["cache_control"] = _cache_control(ttl)
    last["content"] = content
    out[-1] = last
    return out


def _system_with_ttl(system, ttl):
    if ttl != "1h":
        return system
    out = []
    for b in system:
        if b.get("cache_control"):
            b = dict(b)
            b["cache_control"] = _cache_control(ttl)
        out.append(b)
    return out


# ------------------------------------------------------------------ Anthropic

_LEGACY = re.compile(r"^claude-(3|haiku-4|sonnet-4-[0-5]|opus-4-[0-5])")
_FALLBACK_MODELS = ("claude-fable-5", "claude-mythos-5", "claude-opus-5", "claude-sonnet-5-5")


def model_caps(model):
    """What the request may carry for this model: adaptive thinking + effort (everything from the
    4.6 family on; Haiku 4.5 and older take neither) and the server-side refusal fallback."""
    m = (model or "").strip().lower()
    adaptive = not _LEGACY.match(m)
    return {"adaptive": adaptive, "fallbacks": adaptive and m.startswith(_FALLBACK_MODELS)}


def _read_sse(resp, on_text, on_thinking, cancel):
    """Assemble the final message from a Messages API event stream."""
    msg = {"content": [], "usage": {}, "stop_reason": None}
    blocks = {}            # index -> block being built
    partial = {}           # index -> accumulated tool-input JSON text
    for raw in resp:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line.startswith("data:"):
            continue
        try:
            ev = json.loads(line[5:].strip())
        except Exception:
            continue
        t = ev.get("type")
        if t == "message_start":
            m = ev.get("message") or {}
            for k in ("id", "model", "role", "stop_reason", "stop_details"):
                if m.get(k) is not None:
                    msg[k] = m[k]
            msg["usage"].update(m.get("usage") or {})
        elif t == "content_block_start":
            i = ev.get("index")
            b = dict(ev.get("content_block") or {})
            blocks[i] = b
            if b.get("type") == "tool_use":
                partial[i] = ""
        elif t == "content_block_delta":
            i = ev.get("index")
            b = blocks.get(i)
            d = ev.get("delta") or {}
            dt = d.get("type")
            if b is None:
                continue
            if dt == "text_delta":
                b["text"] = (b.get("text") or "") + (d.get("text") or "")
                if on_text and d.get("text"):
                    on_text(d["text"])
            elif dt == "input_json_delta":
                partial[i] = partial.get(i, "") + (d.get("partial_json") or "")
            elif dt == "thinking_delta":
                b["thinking"] = (b.get("thinking") or "") + (d.get("thinking") or "")
                if on_thinking and d.get("thinking"):
                    on_thinking(d["thinking"])
            elif dt == "signature_delta":
                b["signature"] = (b.get("signature") or "") + (d.get("signature") or "")
            elif dt == "citations_delta":
                b.setdefault("citations", []).append(d.get("citation"))
        elif t == "content_block_stop":
            i = ev.get("index")
            b = blocks.get(i)
            if b is not None and b.get("type") == "tool_use":
                txt = partial.get(i, "")
                try:
                    inp = json.loads(txt) if txt.strip() else {}
                    b["input"] = inp if isinstance(inp, dict) else {}
                except Exception:
                    b["input"] = {"_unparsed_arguments": txt}
        elif t == "message_delta":
            d = ev.get("delta") or {}
            for k in ("stop_reason", "stop_details", "stop_sequence"):
                if d.get(k) is not None:
                    msg[k] = d[k]
            for k, v in (ev.get("usage") or {}).items():
                if v is not None:
                    msg["usage"][k] = v
        elif t == "error":
            err = ev.get("error") or {}
            status = 529 if err.get("type") == "overloaded_error" else 500
            raise ApiError(status, json.dumps({"error": err}))
    msg["content"] = [blocks[i] for i in sorted(blocks)]
    return msg


class ClaudeClient:
    streams = True          # text reaches on_text while it is generated

    def __init__(self, cfg):
        self.cfg = cfg
        caps = model_caps(cfg.model)
        self.adaptive = caps["adaptive"]
        self.use_fallbacks = caps["fallbacks"] and cfg.fallbacks
        self.send_effort = self.adaptive
        self.send_display = self.adaptive and cfg.show_thinking

    def _headers(self):
        h = {"x-api-key": self.cfg.api_key, "anthropic-version": API_VERSION}
        if self.cfg.workspace_id:           # keys that work in several workspaces must name one per request
            h[WORKSPACE_HEADER] = self.cfg.workspace_id
        if self.use_fallbacks:
            h["anthropic-beta"] = FALLBACK_BETA
        return h

    def _body(self, system, messages, tools):
        ttl = self.cfg.cache_ttl
        body = {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens,
            "system": _system_with_ttl(system, ttl),
            "messages": _with_cache_breakpoint(anthropic_messages(messages), ttl),
            "stream": True,
        }
        if tools:
            body["tools"] = tools
        if self.adaptive:
            body["thinking"] = {"type": "adaptive"}
            if self.send_display:
                body["thinking"]["display"] = "summarized"
        if self.send_effort:
            body["output_config"] = {"effort": self.cfg.effort}
        if self.use_fallbacks:
            # Server-side refusal fallback: if a safety classifier declines the request,
            # Anthropic re-runs it on the recommended substitute model instead of refusing.
            body["fallbacks"] = "default"
        return body

    def _adapt(self, err):
        """A 400 that names an optional parameter: drop that parameter and say 'retry'."""
        low = str(err).lower()
        if self.use_fallbacks and "fallback" in low:
            self.use_fallbacks = False
            return True
        if self.send_display and "display" in low:
            self.send_display = False
            return True
        if self.send_effort and ("effort" in low or "output_config" in low):
            self.send_effort = False
            return True
        if self.adaptive and "thinking" in low and "signature" not in low:
            self.adaptive = self.send_display = self.send_effort = False
            return True
        return False

    def create_message(self, system, messages, tools, on_text=None, on_thinking=None, cancel=None):
        attempt = 0
        adapted = 0
        while True:
            started = [False]

            def text_cb(t):
                started[0] = True
                if on_text:
                    on_text(t)

            try:
                req = _request(API_URL, self._headers(), self._body(system, messages, tools))
                try:
                    with transport.urlopen(req, timeout=TIMEOUT_S, header_timeout=None) as resp:
                        return _read_sse(resp, text_cb, on_thinking, cancel)
                except urllib.error.HTTPError as e:
                    raise _http_error(e)
            except ApiError as e:
                if e.status == 400 and adapted < 4 and self._adapt(e):
                    adapted += 1
                    continue
                if e.status in RETRY_STATUSES and attempt < MAX_RETRIES and not started[0]:
                    attempt += 1
                    _sleep(min(e.retry_after or (2 ** attempt), 30), cancel)
                    continue
                if e.status in (400, 404) and "workspace" in str(e).lower():
                    raise Exception("Claude %s\n\n%s (Settings.)" % (e, WORKSPACE_HINT)) from None
                raise Exception("Claude " + str(e)) from None


# ------------------------------------------------------------------ OpenAI-compatible

def _error_status(error, fallback):
    """HTTP-like code inside an error object ({"error": {"code": 429, ..}}), else `fallback`."""
    try:
        code = int(error.get("code"))
        if 400 <= code <= 599:
            return code
    except Exception:
        pass
    return fallback


def _synthetic_error(status, detail):
    return ApiError(status, json.dumps({"error": {"message": detail}}))


class _StreamReply:
    """Folds Chat Completions stream chunks back into the shape of a reply that came in one piece, handing
    text to on_text as it arrives."""

    def __init__(self, on_text=None):
        self.on_text = on_text
        self.text, self.refusal = [], []
        self.calls = []            # {"id", "name", "args": [pieces]}
        self.by_index = {}
        self.model = self.finish = self.usage = None
        self.any = False

    def feed(self, line):
        """One line of the stream. False once the server said it is done."""
        # blank separators, ": keep-alive" comments and "event:" lines carry nothing
        if not line.startswith("data:"):
            return True
        data = line[5:].strip()
        if not data:
            return True
        if data == "[DONE]":
            return False
        try:
            chunk = json.loads(data)
        except Exception:
            return True
        if not isinstance(chunk, dict):
            return True
        if chunk.get("error"):
            raise ApiError(_error_status(chunk["error"], 500), data)

        self.model = self.model or chunk.get("model")
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        elif self.usage is None and isinstance((chunk.get("x_groq") or {}).get("usage"), dict):
            self.usage = chunk["x_groq"]["usage"]

        choice = (chunk.get("choices") or [None])[0]
        if not isinstance(choice, dict):
            return True
        if choice.get("finish_reason"):
            self.finish = choice["finish_reason"]
            self.any = True
        delta = choice.get("delta") or choice.get("message")
        if not isinstance(delta, dict):
            return True

        content = delta.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text") or "" for p in content if isinstance(p, dict) and p.get("type") == "text")
        if content and isinstance(content, str):
            self.text.append(content)
            self.any = True
            if self.on_text:
                self.on_text(content)
        if delta.get("refusal"):
            piece = str(delta["refusal"])
            self.refusal.append(piece)
            self.any = True
            if self.on_text:
                self.on_text(piece)

        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            tid, index = tc.get("id"), tc.get("index")
            # Pieces of one call share an index and only the first carries the id. Servers that send whole
            # calls may omit the index or repeat it, so a different id always starts a new call.
            if isinstance(index, int):
                call = self.by_index.get(index)
            else:
                call = self.calls[-1] if self.calls else None
            if call is None or (tid and call["id"] and call["id"] != tid):
                call = {"id": None, "name": None, "args": []}
                self.calls.append(call)
                if isinstance(index, int):
                    self.by_index[index] = call
            if tc.get("extra_content") is not None:
                call["extra_content"] = tc["extra_content"]
            if tid:
                call["id"] = tid
            if fn.get("name"):
                call["name"] = fn["name"]
            args = fn.get("arguments")
            if isinstance(args, str):
                call["args"].append(args)
            elif args is not None:
                call["args"].append(json.dumps(args))
            self.any = True
        return True

    def to_reply(self):
        if not self.any:
            raise _synthetic_error(200, "the server closed the stream without an answer")
        msg = {"content": "".join(self.text)}
        if self.refusal:
            msg["refusal"] = "".join(self.refusal)
        if self.calls:
            msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": "".join(c["args"])}}
                                 for c in self.calls]
            for call, source in zip(msg["tool_calls"], self.calls):
                if "extra_content" in source:
                    call["extra_content"] = source["extra_content"]
        reply = {"model": self.model,
                 "choices": [{"message": msg,
                              "finish_reason": self.finish or ("tool_calls" if self.calls else "stop")}]}
        if self.usage is not None:
            reply["usage"] = self.usage
        return reply


def _parse_chat_reply(text, status, on_text=None):
    """A 2xx body that is one JSON reply - or is not: a web page behind a wrong base URL, an error
    wrapped in 200, an event stream sent under another content type."""
    text = text or ""
    if text.lstrip().startswith("data:"):
        reply = _StreamReply(on_text)
        for line in text.splitlines():
            if not reply.feed(line):
                break
        return reply.to_reply()
    try:
        o = json.loads(text)
    except Exception:
        o = None
    if not isinstance(o, dict):
        head = re.sub(r"\s+", " ", text).strip()
        raise _synthetic_error(status, "the reply is not JSON: " + (head[:120] + "…" if len(head) > 120 else head))
    if o.get("error") and not o.get("choices") and "content" not in o:
        raise ApiError(_error_status(o["error"], status), text)
    return o


# Anthropic models cache nothing unless told where the reusable prefix ends, and through OpenRouter that
# takes a cache_control mark on a text part. Two marks: the system prompt (instructions + board snapshot)
# and the latest user message, so every tool iteration of a turn re-reads the earlier conversation at the
# cached price instead of paying for it in full each time.
def _cached_text(text):
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


def _cache_key(system):
    """Stable id of a conversation's reusable prefix: the first two system blocks (persona + board
    snapshot). The later blocks (memory notes, history excerpt) change between turns and are left out."""
    import hashlib
    head = "\n".join((b.get("text") or "") for b in system[:2])
    return "kigad-" + hashlib.sha1(head.encode("utf-8")).hexdigest()[:16]


def _mark_last_user_message(msgs):
    for m in reversed(msgs):
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            m["content"] = _cached_text(content)
        elif isinstance(content, list):
            for i in range(len(content) - 1, -1, -1):
                if content[i].get("type") == "text":
                    content[i] = dict(content[i], cache_control={"type": "ephemeral"})
                    break
        return


class OpenAIClient:
    streams = True          # text reaches on_text while it is generated (all at once if the server does not stream)

    def __init__(self, cfg):
        self.cfg = cfg
        base = config_mod.normalize_base_url(cfg.openai_base_url or config_mod.DEFAULT_OPENAI_BASE_URL)
        self.url = base + "/chat/completions"
        self.openrouter = "openrouter.ai" in base.lower()
        self.api = "OpenRouter" if self.openrouter else "OpenAI-compatible"      # name used in error messages
        self.no_reasoning = False                          # server rejected reasoning_effort
        self.use_max_tokens = "api.openai.com" not in base.lower()   # vs max_completion_tokens
        self.stream = bool(getattr(cfg, "stream", True))   # read the reply as server-sent events; off once a server refused that
        # Anthropic models behind OpenRouter cache only what is marked for it
        self.cache_control = self.openrouter and str(cfg.model or "").lower().startswith("anthropic/")
        # OpenAI routes requests with the same prompt_cache_key to the same cache; one key per conversation
        # (persona + board snapshot) keeps the tool iterations of a turn hitting it. Other servers get none.
        self.prompt_cache_key = "api.openai.com" in base.lower()

    def _body(self, system, messages, tools, stream=False):
        msgs = []
        sys_text = "\n\n".join(b.get("text") for b in system if b.get("text"))
        if sys_text:
            msgs.append({"role": "system", "content": _cached_text(sys_text) if self.cache_control else sys_text})
        for m in messages:
            _translate_message(m, msgs)
        if self.cache_control:
            _mark_last_user_message(msgs)
        body = {"model": self.cfg.model, "messages": msgs,
                ("max_tokens" if self.use_max_tokens else "max_completion_tokens"): self.cfg.max_tokens}
        if tools:
            body["tools"] = [{"type": "function",
                              "function": {"name": t.get("name"), "description": t.get("description") or "",
                                           "parameters": t.get("input_schema") or {"type": "object"}}}
                             for t in tools]
        if not self.no_reasoning:
            body["reasoning_effort"] = _map_effort(self.cfg.effort)
        if self.prompt_cache_key and sys_text:
            body["prompt_cache_key"] = _cache_key(system)
        if self.openrouter:
            body["usage"] = {"include": True}        # returns usage.cost in USD
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}     # token counts in the last chunk
        return body

    def _adapt(self, low, streamed):
        """A 400 that names a parameter this server does not take: stop sending it. True = worth another try."""
        if streamed and re.search(r"\bstream", low):
            self.stream = False
            return True
        if self.prompt_cache_key and "prompt_cache_key" in low:
            self.prompt_cache_key = False
            return True
        if self.cache_control and "cache_control" in low:
            self.cache_control = False
            return True
        # "reasoning_effort is not supported" (OpenAI style), "does not support thinking" (Ollama)
        if not self.no_reasoning and ("reasoning" in low or "thinking" in low):
            self.no_reasoning = True
            return True
        if "max_tokens" in low or "max_completion_tokens" in low:
            self.use_max_tokens = not self.use_max_tokens
            return True
        return False

    def create_message(self, system, messages, tools, on_text=None, on_thinking=None, cancel=None):
        headers = {"Authorization": "Bearer " + (self.cfg.api_key or "")}
        if self.openrouter:
            headers["X-Title"] = "KiGAD"
            # OpenRouter app attribution: lists KiGAD on openrouter.ai rankings / model "Apps" tabs
            headers["HTTP-Referer"] = "https://dobrovolskiy.com/work/kigad"
        adapted, attempt = 0, 0
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            stream = self.stream
            started = [False]

            def text_cb(t):
                started[0] = True
                if on_text:
                    on_text(t)

            try:
                req = _request(self.url, headers, self._body(system, messages, tools, stream))
                try:
                    with transport.urlopen(req, timeout=TIMEOUT_S, header_timeout=None) as resp:
                        ctype = (resp.headers.get("Content-Type") or "").lower()
                        if stream and "event-stream" in ctype:
                            # Every line read, keep-alive comments included, restarts the socket timeout, so a
                            # slow model is fine and only a silent connection is dropped.
                            reply = _StreamReply(text_cb)
                            for raw in resp:
                                if cancel is not None and cancel.is_set():
                                    raise Cancelled()
                                if not reply.feed(raw.decode("utf-8", "replace").rstrip("\r\n")):
                                    break
                            return _translate_response(reply.to_reply())
                        # not streaming, or a server that ignores "stream" and answers in one piece
                        body_text = resp.read().decode("utf-8", "replace")
                        streamed_body = body_text.lstrip().startswith("data:")
                        out = _translate_response(_parse_chat_reply(body_text, resp.status, text_cb if streamed_body else None))
                        if not streamed_body:       # the agent prints nothing itself: hand the text over now
                            for b in out.get("content") or []:
                                if b.get("type") == "text" and b.get("text"):
                                    text_cb(b["text"])
                        return out
                except urllib.error.HTTPError as e:
                    raise _http_error(e)
            except ApiError as e:
                low = str(e).lower()
                # Compatible servers differ in which parameters they accept; adapt and retry once each.
                if e.status == 400 and adapted < 4 and self._adapt(low, stream):
                    adapted += 1
                    continue
                if e.status in RETRY_STATUSES and attempt < MAX_RETRIES and not started[0]:
                    attempt += 1
                    _sleep(min(e.retry_after or (2 ** attempt), 30), cancel)
                    continue
                raise Exception(self.api + " " + str(e)) from None


def make_client(cfg):
    return OpenAIClient(cfg) if cfg.is_openai else ClaudeClient(cfg)


def list_workspaces(api_key, timeout=20):
    """[(id, name)] of the workspaces this key may list, or [] - most keys are not allowed to."""
    req = urllib.request.Request(WORKSPACES_URL, method="GET")
    req.add_header("x-api-key", config_mod.clean_key(api_key))
    req.add_header("anthropic-version", API_VERSION)
    try:
        with transport.urlopen(req, timeout=timeout, header_timeout=None) as resp:
            data = json.loads(resp.read().decode("utf-8")).get("data") or []
        return [(str(w.get("id")), str(w.get("name") or "")) for w in data if w.get("id") and not w.get("archived_at")]
    except Exception:
        return []


def verify_api_key(api_key, provider=config_mod.PROVIDER_ANTHROPIC, base_url=None, timeout=20, workspace_id=None):
    """Cheap key check: GET /models. Returns (ok, message) - the message says what the server said."""
    api_key = config_mod.clean_key(api_key)
    if not api_key:
        return False, "The key is empty."
    if not api_key.isascii():
        odd = sorted({c for c in api_key if not c.isascii()})[:5]
        return False, ("The key contains characters that cannot be part of an API key (%s) - "
                       "copy it again from the provider's page." % " ".join("U+%04X" % ord(c) for c in odd))
    if config_mod.normalize_provider(provider) == config_mod.PROVIDER_OPENAI:
        url = config_mod.normalize_base_url(base_url or config_mod.DEFAULT_OPENAI_BASE_URL) + "/models"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", "Bearer " + api_key)
    else:
        req = urllib.request.Request(MODELS_URL + "?limit=1", method="GET")
        req.add_header("x-api-key", api_key)
        req.add_header("anthropic-version", API_VERSION)
        if config_mod.clean_key(workspace_id):
            req.add_header(WORKSPACE_HEADER, config_mod.clean_key(workspace_id))
    try:
        with transport.urlopen(req, timeout=timeout, header_timeout=None) as resp:
            resp.read()
        return True, "API key accepted."
    except urllib.error.HTTPError as e:
        said = ""
        try:
            body = e.read().decode("utf-8", "replace")
            err = json.loads(body).get("error")
            said = (err.get("message") if isinstance(err, dict) else err) or ""
        except Exception:
            pass
        host = urllib.parse.urlsplit(req.full_url).netloc
        if e.code in (400, 404) and "workspace" in str(said).lower():
            if config_mod.clean_key(workspace_id):
                return False, "Anthropic does not accept this workspace ID for this key: %s" % str(said)[:200]
            return False, WORKSPACE_HINT
        said = (" The server said: %s" % str(said)[:200]) if said else ""
        if e.code in (401, 403):
            return False, "API key rejected by %s (HTTP %d).%s" % (host, e.code, said)
        if e.code in (404, 405) and config_mod.normalize_provider(provider) == config_mod.PROVIDER_OPENAI:
            return False, ("Could not verify the key - %s does not exist. The base URL is probably not the API "
                           "address (it usually ends with /v1)." % req.full_url)
        if e.code == 400 and not said:
            return False, ("%s rejected the request as malformed (HTTP 400). The key probably picked up an "
                           "invisible character - copy it again from the provider's page." % host)
        return False, "Unexpected HTTP %d from %s while verifying the key.%s" % (e.code, host, said)
    except Exception as ex:
        return False, "Could not reach the API: %s" % ex
