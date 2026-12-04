# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Offline unit tests of the parts that need neither KiCad nor the network. Any Python 3.9+:

    python tests/test_core.py
"""
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ["KIGAD_HOME"] = tempfile.mkdtemp(prefix="kigad_test_")
os.environ["KIGAD_NO_REGISTER"] = "1"
for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
    os.environ.pop(var, None)

from kigad import client, config, history, markdown, mcp, memory, metrics, project, sexpr   # noqa: E402

checks = []


def check(name, cond, detail=""):
    checks.append((name, bool(cond)))
    print(("ok   " if cond else "FAIL ") + name + ((" - " + str(detail)) if detail and not cond else ""))


# ---- sexpr
tree = sexpr.parse('(export (version "E") (nets (net (code "1") (name "GND (a \\"q\\")") (node (ref "R1") (pin "2")))))')
net = sexpr.child(sexpr.child(tree, "nets"), "net")
check("sexpr.parse nested", tree[0] == "export" and sexpr.value(net, "name") == 'GND (a "q")')
check("sexpr.children", len(sexpr.children(net, "node")) == 1 and sexpr.value(net, "missing", "x") == "x")
text = ('(kicad_pcb (general) (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035)) '
        '(layer "d(1" (type "core"))) (x 1)) (net 0 ""))')
st = sexpr.parse(sexpr.extract(text, "stackup"))
check("sexpr.extract balanced", st[0] == "stackup" and len(sexpr.children(st, "layer")) == 2)
src = '(sym "a b" (at 1.27 -2.54 90) yes (name "q\\"uote\\\\ back\\nline") "" (empty))'
tree = sexpr.parse(src, keep_quotes=True)
check("sexpr.dump round-trips quoting and escapes", sexpr.parse(sexpr.dump(tree), keep_quotes=True) == tree
      and isinstance(tree[1], sexpr.QStr) and not isinstance(tree[3], sexpr.QStr) and '"a b"' in sexpr.dump(tree)
      and tree[4][1] == 'q"uote\\ back\nline')

# ---- markdown
html = markdown.to_html("# Title\n\nSome **bold** and *it* and `co<de>` text.\n\n- a\n- b\n  - c\n\n1. one\n2. two\n\n"
                        "| A | B |\n|---|---|\n| 1 | 2 |\n\n```python\nprint('<x>')\n```\nhttps://kicad.org ok")
for frag in ("<b>Title</b>", "<b>bold</b>", "<i>it</i>", "co&lt;de&gt;", "<ul><li>a</li>", "<ol><li>one</li>",
             "<th>A</th>", "<td>2</td>", "print('&lt;x&gt;')", '<a href="https://kicad.org">'):
    check("markdown has " + frag, frag in html, html)
check("markdown open fence does not eat text", "<pre>half" in markdown.to_html("text\n```\nhalf"))
check("markdown snake_case untouched", "<i>" not in markdown.to_html("net_class_name and pad_to_pad"))
img_dir = os.path.join(os.environ["KIGAD_HOME"], "images")
os.makedirs(img_dir, exist_ok=True)
png = os.path.join(img_dir, "1.png")
with open(png, "wb") as f:      # a PNG header is all the renderer reads: 800 x 400
    f.write(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x03\x20\x00\x00\x01\x90\x08\x02\x00\x00\x00")
html = markdown.to_html("before\n\n![board](%s)\n\nafter" % png.replace("\\", "/"), img_dir, 400)
check("markdown shows a saved picture scaled to the panel", '<img src=' in html and 'width="400" height="200"' in html, html)
check("markdown refuses pictures outside its folder", "<img" not in markdown.to_html("![x](C:/Windows/win.png)", img_dir)
      and "[picture: x]" in markdown.to_html("![x](C:/Windows/win.png)", img_dir))

# ---- config (no key anywhere)
cfg = config.Config.load()
check("config defaults", cfg.model == config.DEFAULT_MODEL and not cfg.has_api_key and cfg.cache_ttl == "5m")
config.save_api_key("sk-ant-test-123", config.PROVIDER_ANTHROPIC)
config.save_settings(effort="low", cache_ttl="1h", provider="openai", openai_model="gpt-5-mini")
cfg = config.Config.load()
check("config key round-trip (encrypted)", cfg.key_for("anthropic") == ("sk-ant-test-123", "config"))
with open(config.file_path(), encoding="utf-8") as f:
    raw = f.read()
check("config key not stored in plain text", "sk-ant-test-123" not in raw)
check("config settings", cfg.is_openai and cfg.model == "gpt-5-mini" and cfg.effort == "low" and cfg.cache_ttl == "1h")
config.save_settings(provider="anthropic")
cfg = config.Config.load()
check("clean_key drops quotes, whitespace and invisible characters",
      config.clean_key(' "sk-ant-\x00ab​c\x1b d\te\xa0f\r\n" ') == "sk-ant-abcdef" and config.clean_key(None) == "")
ok, msg = client.verify_api_key("sk-ant-ключ")        # refused before any network call
check("verify_api_key explains a non-ASCII key", not ok and "U+043A" in msg, msg)
check("verify_api_key refuses an empty key", client.verify_api_key(" \x00 ")[0] is False)
check("no workspace header by default", client.WORKSPACE_HEADER not in client.ClaudeClient(cfg)._headers())
config.save_workspace_id(" wrkspc_01ABC\n")
cfg = config.Config.load()
check("workspace id stored clean and sent as a header",
      cfg.workspace_id == "wrkspc_01ABC" and client.ClaudeClient(cfg)._headers()[client.WORKSPACE_HEADER] == "wrkspc_01ABC")
config.save_workspace_id("")
cfg = config.Config.load()

# ---- client: request body
c = client.ClaudeClient(cfg)
system = [{"type": "text", "text": "persona"},
          {"type": "text", "text": "snapshot", "cache_control": {"type": "ephemeral"}}]
msgs = [{"role": "user", "content": "hi"}]
body = c._body(system, msgs, [{"name": "t", "description": "d", "input_schema": {"type": "object"}}])
check("body: stream + adaptive thinking + effort", body["stream"] and body["thinking"]["type"] == "adaptive"
      and body["output_config"] == {"effort": "low"})
check("body: cache breakpoints with 1h ttl", body["system"][1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
      and body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"})
check("body: stored history untouched", msgs == [{"role": "user", "content": "hi"}]
      and "ttl" not in system[1]["cache_control"])
check("body: fallbacks for opus 5.5", body.get("fallbacks") == "default" and "anthropic-beta" in c._headers())
cfg.anthropic_model = "claude-haiku-4-5"
b2 = client.ClaudeClient(cfg)._body(system, msgs, [])
check("body: haiku gets no thinking / effort / fallbacks",
      "thinking" not in b2 and "output_config" not in b2 and "fallbacks" not in b2)
check("adapt: drops a rejected parameter", c._adapt(Exception("API 400: fallbacks: Extra inputs are not permitted"))
      and "fallbacks" not in c._body(system, msgs, []))

# ---- client: SSE assembly
events = [
    {"type": "message_start", "message": {"id": "m1", "model": "claude-opus-5-5",
                                          "usage": {"input_tokens": 10, "cache_read_input_tokens": 5}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "SIG"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hel"}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "lo"}},
    {"type": "content_block_stop", "index": 1},
    {"type": "content_block_start", "index": 2,
     "content_block": {"type": "tool_use", "id": "tu1", "name": "get_net", "input": {}}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"na'}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": 'me": "GND"}'}},
    {"type": "content_block_stop", "index": 2},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 42}},
    {"type": "message_stop"},
]
stream = io.BytesIO(b"".join(b"event: x\ndata: " + json.dumps(e).encode() + b"\n\n" for e in events))
seen, thoughts = [], []
msg = client._read_sse(stream, seen.append, thoughts.append, None)
check("sse: text streamed", "".join(seen) == "Hello" and thoughts == ["plan"])
check("sse: blocks assembled", [b["type"] for b in msg["content"]] == ["thinking", "text", "tool_use"]
      and msg["content"][0]["signature"] == "SIG" and msg["content"][2]["input"] == {"name": "GND"})
check("sse: usage + stop reason", msg["stop_reason"] == "tool_use"
      and msg["usage"] == {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 42})
try:
    client._read_sse(io.BytesIO(b'data: {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}\n\n'),
                     None, None, None)
    check("sse: error event raises", False)
except client.ApiError as e:
    check("sse: error event raises", e.status == 529)

# ---- client: OpenAI translation
out = []
client._translate_message({"role": "assistant", "content": [
    {"type": "thinking", "thinking": ""}, {"type": "text", "text": "ok"},
    {"type": "tool_use", "id": "c1", "name": "t", "input": {"a": 1}}]}, out)
client._translate_message({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": [
    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
    {"type": "text", "text": "legend"}]}]}, out)
check("openai: assistant tool call", out[0]["tool_calls"][0]["function"] == {"name": "t", "arguments": '{"a": 1}'})
check("openai: tool result + image follow-up", out[1]["role"] == "tool" and "legend" in out[1]["content"]
      and out[2]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,AAA"))
resp = client._translate_response({"model": "gpt-5", "choices": [{"finish_reason": "tool_calls", "message": {
    "content": "hi", "tool_calls": [{"id": "x", "function": {"name": "t", "arguments": '{"b": 2}'}}]}}],
    "usage": {"prompt_tokens": 100, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 60}, "cost": 0.5}})
check("openai: response translated", resp["stop_reason"] == "tool_use" and resp["content"][1]["input"] == {"b": 2}
      and resp["usage"]["input_tokens"] == 40 and resp["usage"]["cache_read_input_tokens"] == 60
      and resp["usage"]["cost_usd"] == 0.5)

# ---- metrics
u = {"input_tokens": 1000, "output_tokens": 1000, "cache_read_input_tokens": 100000, "cache_creation_input_tokens": 10000}
check("price: opus 5.5", abs(metrics.estimate_cost("claude-opus-5-5", u) - (0.004 + 0.02 + 0.02 + 0.05)) < 1e-9)
check("price: fable 5.1 cache read", abs(metrics.estimate_cost("claude-fable-5-1", u) - (0.01 + 0.05 + 0.025 + 0.125)) < 1e-9)
check("price: 1h cache write",
      abs(metrics.estimate_cost("claude-opus-5-5", dict(u, cache_creation={"ephemeral_1h_input_tokens": 10000}))
          - (0.004 + 0.02 + 0.02 + 0.08)) < 1e-9)
check("price: openrouter id", metrics.estimate_cost("anthropic/claude-opus-5.5", u) is not None)
check("price: unknown model", metrics.estimate_cost("my-local-model", u) is None)
m = metrics.TurnMetrics("claude-opus-5-5")
m.api({"model": "claude-opus-5-5", "usage": u})
metrics.record(m.cost_usd, m)
check("usage totals", "in total" in (metrics.spend_summary() or ""))

# ---- memory + history
ref = project.BoardRef(os.path.join(os.environ["KIGAD_HOME"], "demo", "demo.kicad_pcb"))
mem = memory.Memory.load_board(ref)
e = mem.add("Board is a test.", "intent")
mem.add("board is a test.")
mem2 = memory.Memory.load_board(ref)
check("memory persists, dedups", len(mem2.entries) == 1 and mem2.entries[0].id == e.id)
check("memory block", "[%s]" % e.id in memory.build_memory_block(memory.Memory.load_user(), mem2))
check("memory forget", mem2.remove(e.id) == "Board is a test." and not memory.Memory.load_board(ref).entries)
h = history.History(ref)
h.append("user", "hello")
h.append("assistant", "hi there")
check("history persists", [x["role"] for x in history.History(ref).tail()] == ["user", "assistant"])
check("history prompt excerpt", "User: hello" in history.History(ref).to_prompt())

# ---- project identity
d = os.path.join(os.environ["KIGAD_HOME"], "proj")
os.makedirs(os.path.join(d, "moved"), exist_ok=True)
with open(os.path.join(d, "a.kicad_sch"), "w", encoding="utf-8") as f:
    f.write('(kicad_sch (version 20250114) (generator "eeschema") (uuid "11111111-2222-3333-4444-555555555555") (paper "A4"))')
k1 = project.BoardRef(os.path.join(d, "a.kicad_pcb")).key
os.replace(os.path.join(d, "a.kicad_sch"), os.path.join(d, "moved", "b.kicad_sch"))
k2 = project.BoardRef(os.path.join(d, "moved", "b.kicad_pcb")).key
check("board key follows the schematic UUID across rename/move", k1 == k2)
check("board key without schematic = path", project.BoardRef(os.path.join(d, "x.kicad_pcb")).key != k1)

# ---- config: prices, base URL, MCP settings
config.save_settings(openai_prices={"deepseek-chat": config.ModelPrice(0.27, 1.1, 0.07)}, mcp=True, mcp_port=17713,
                     openai_base_url="https://api.deepseek.com/v1/chat/completions/")
cfg = config.Config.load()
p = cfg.price_for("vendor/deepseek-chat")
check("user price round-trip + vendor prefix", p is not None and abs(p.cost(1000000, 0, 1000000, 0) - 0.34) < 1e-9)
check("base URL normalised", cfg.openai_base_url == "https://api.deepseek.com/v1"
      and config.normalize_base_url(" https://x.y/v1/ ") == "https://x.y/v1")
check("mcp settings + token", cfg.mcp and cfg.mcp_port == 17713 and len(cfg.mcp_token) == 32)
check("is_custom_base_url / looks_like_anthropic_key", config.is_custom_base_url("https://api.deepseek.com")
      and not config.is_custom_base_url(config.DEFAULT_OPENAI_BASE_URL) and config.looks_like_anthropic_key("sk-ant-x")
      and not config.looks_like_anthropic_key("sk-or-x"))
mt = metrics.TurnMetrics("deepseek-chat", p)
mt.api({"model": "deepseek-chat", "usage": {"input_tokens": 1000000, "output_tokens": 0, "cache_read_input_tokens": 1000000}})
check("metrics use the user price for an unknown model", mt.cost_known and abs(mt.cost_usd - 0.34) < 1e-9)
config.save_settings(mcp=False, provider="anthropic")

# ---- client: usage shapes, prompt_cache_key, OpenRouter marks
u = client._translate_usage({"prompt_tokens": 1200, "completion_tokens": 20, "prompt_cache_hit_tokens": 1000,
                             "prompt_cache_miss_tokens": 200})
check("usage: DeepSeek cache hits", u["cache_read_input_tokens"] == 1000 and u["input_tokens"] == 200 and u["output_tokens"] == 20)
u = client._translate_usage({"prompt_tokens": 500, "completion_tokens": 7, "cache_read_input_tokens": 400,
                             "cache_creation_input_tokens": 100})
check("usage: LiteLLM fields", u["input_tokens"] == 0 and u["cache_read_input_tokens"] == 400 and u["cache_creation_input_tokens"] == 100)
u = client._translate_usage({"prompt_tokens": 1300, "completion_tokens": 5,
                             "prompt_tokens_details": {"cached_tokens": 1200, "cache_write_tokens": 50}, "cost": 0.0012})
check("usage: OpenRouter writes + cost", u == {"input_tokens": 50, "output_tokens": 5, "cache_read_input_tokens": 1200,
                                                "cache_creation_input_tokens": 50, "cost_usd": 0.0012})
check("usage: garbage tolerated", client._translate_usage({"prompt_tokens": "x"})["input_tokens"] == 0)
cfg.provider = config.PROVIDER_OPENAI
cfg.openai_key = "sk-test"
cfg.openai_model = "gpt-5"
cfg.openai_base_url = config.DEFAULT_OPENAI_BASE_URL
oc = client.OpenAIClient(cfg)
b = oc._body(system, msgs, [], stream=True)
check("openai: prompt_cache_key + max_completion_tokens + stream", b["prompt_cache_key"] == client._cache_key(system)
      and "max_completion_tokens" in b and b["stream"] is True and b["stream_options"] == {"include_usage": True})
check("openai: memory block keeps the cache key", client._cache_key(system + [{"type": "text", "text": "# Memory"}]) == client._cache_key(system))
check("openai: prompt_cache_key dropped after 400", oc._adapt("unknown parameter: 'prompt_cache_key'", False) and not oc.prompt_cache_key)
cfg.openai_base_url = "https://openrouter.ai/api/v1"
cfg.openai_model = "anthropic/claude-sonnet-4.6"
b = client.OpenAIClient(cfg)._body(system, msgs, [])
check("openrouter: cost + cache_control marks", b["usage"] == {"include": True} and "prompt_cache_key" not in b
      and b["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
      and b["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"})

# ---- client: OpenAI-compatible against a mock server (stream, tool call, adaptation, errors)
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MockOpenAI(BaseHTTPRequestHandler):
    script, requests = [], []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        self.requests.append((self.path, dict(self.headers), body))
        kind, payload = self.script.pop(0)
        if kind == "sse":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in payload:
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            status, obj = payload
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


srv = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAI)
threading.Thread(target=srv.serve_forever, daemon=True).start()
cfg.openai_base_url = "http://127.0.0.1:%d/v1" % srv.server_address[1]
cfg.openai_model = "deepseek-chat"
oc = client.OpenAIClient(cfg)
MockOpenAI.script = [("sse", [
    {"model": "deepseek-chat", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Let me "}}]},
    {"choices": [{"index": 0, "delta": {"content": "look."}}]},
    {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                        "function": {"name": "get_net", "arguments": ""}}]}}]},
    {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\"name\": \"GND\"}"}}]}}]},
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    {"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 20, "prompt_cache_hit_tokens": 1000}},
])]
seen = []
resp = oc.create_message(system, msgs, [{"name": "get_net", "description": "d", "input_schema": {"type": "object"}}],
                         on_text=seen.append)
check("mock: streamed text reached on_text", "".join(seen) == "Let me look.")
check("mock: tool call assembled", resp["stop_reason"] == "tool_use" and resp["content"][1]["name"] == "get_net"
      and resp["content"][1]["input"] == {"name": "GND"} and resp["usage"]["cache_read_input_tokens"] == 1000)
req = MockOpenAI.requests[-1]
check("mock: request shape", req[0] == "/v1/chat/completions" and req[1]["Authorization"] == "Bearer sk-test"
      and req[2]["stream"] is True and req[2]["reasoning_effort"] == cfg.effort and "prompt_cache_key" not in req[2], req[2].get("reasoning_effort"))
MockOpenAI.script = [("json", (400, {"error": {"message": "Unrecognized request argument: reasoning_effort"}})),
                     ("json", (200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}))]
seen = []
resp = oc.create_message(system, msgs, [], on_text=seen.append)
check("mock: reasoning_effort dropped, one-piece text still delivered", resp["content"][0]["text"] == "ok"
      and seen == ["ok"] and oc.no_reasoning and "reasoning_effort" not in MockOpenAI.requests[-1][2])
MockOpenAI.script = [("json", (400, {"error": {"message": "stream is not supported"}})),
                     ("json", (200, {"choices": [{"message": {"content": "ok2"}, "finish_reason": "stop"}], "usage": {}}))]
resp = oc.create_message(system, msgs, [])
check("mock: stream dropped after 400", resp["content"][0]["text"] == "ok2" and not oc.stream and "stream" not in MockOpenAI.requests[-1][2])
MockOpenAI.script = [("json", (404, {"error": {"message": "model nope does not exist"}}))]
try:
    oc.create_message(system, msgs, [])
    check("mock: 404 raises", False)
except Exception as ex:
    check("mock: 404 raises with the server's words", str(ex).startswith("OpenAI-compatible API 404") and "nope" in str(ex), ex)
srv.shutdown()

# ---- MCP server (transport, auth, protocol) with a fake tool set - the real tools need KiCad (tests/smoke_mcp.py)
import urllib.error
import urllib.request


def mcp_post(url, token, data, headers=None, method="POST"):
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            txt = resp.read().decode()
            return resp.status, (json.loads(txt) if txt else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def rpc(url, token, method, params=None, id_=1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    return mcp_post(url, token, json.dumps(body).encode())


calls = []


def fake_exec(name, args):
    calls.append((name, args))
    if name == "boom":
        return [{"type": "text", "text": "Error: boom"}], True
    return [{"type": "text", "text": "ran %s %s" % (name, json.dumps(args))},
            {"type": "image", "data": "AAAA", "mimeType": "image/png"}], False


fake_tools = [mcp._to_mcp({"name": n, "description": "d", "input_schema": {"type": "object"}}) for n in ("get_net", "boom")]
tok = cfg.mcp_token
check("mcp starts", mcp.start(0, tok, tool_list=fake_tools, executor=fake_exec), mcp.last_error())
url = mcp.url()
check("mcp: no token -> 401", mcp_post(url, None, b"{}")[0] == 401)
check("mcp: wrong token -> 401", mcp_post(url, "x" * 32, b"{}")[0] == 401)
check("mcp: Origin -> 403", mcp_post(url, tok, b"{}", headers={"Origin": "http://evil"})[0] == 403)
check("mcp: other path -> 404", mcp_post(url.replace('/mcp', '/x'), tok, b"{}")[0] == 404)
check("mcp: GET -> 405", mcp_post(url, tok, None, method="GET")[0] == 405)
check("mcp: notification -> 202", mcp_post(url, tok, b'{"jsonrpc":"2.0","method":"notifications/initialized"}')[0] == 202)
check("mcp: batch refused", mcp_post(url, tok, b"[]")[1]["error"]["code"] == -32600)
check("mcp: parse error", mcp_post(url, tok, b"{nope")[1]["error"]["code"] == -32700)
_, r = rpc(url, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
check("mcp: initialize", r["result"]["protocolVersion"] == mcp.PROTOCOL_VERSION and r["result"]["serverInfo"]["name"] == "KiGAD")
_, r = rpc(url, tok, "tools/list")
check("mcp: tools/list with hints", [t["name"] for t in r["result"]["tools"]] == ["get_net", "boom"]
      and r["result"]["tools"][0]["annotations"]["readOnlyHint"] is True)
_, r = rpc(url, tok, "tools/call", {"name": "get_net", "arguments": {"name": "GND"}})
check("mcp: tools/call result + image", not r["result"].get("isError") and r["result"]["content"][0]["text"] == 'ran get_net {"name": "GND"}'
      and r["result"]["content"][1]["type"] == "image" and calls[-1] == ("get_net", {"name": "GND"}))
_, r = rpc(url, tok, "tools/call", {"name": "boom", "arguments": {}})
check("mcp: tool error flagged", r["result"].get("isError") and "boom" in r["result"]["content"][0]["text"])
check("mcp: unknown tool", rpc(url, tok, "tools/call", {"name": "nope"})[1]["error"]["code"] == -32602)
check("mcp: unknown method", rpc(url, tok, "nope")[1]["error"]["code"] == -32601)
mcp.chat_busy = True
_, r = rpc(url, tok, "tools/call", {"name": "get_net", "arguments": {}})
check("mcp: refused while the chat runs", r["result"].get("isError") and "chat" in r["result"]["content"][0]["text"])
mcp.chat_busy = False
previous_port = mcp.port()
cfg.mcp, cfg.mcp_port = True, 0
mcp.apply(cfg)
check("mcp: apply restarts on a new port", mcp.running() and mcp.port() > 0 and mcp.port() != previous_port)
cfg.mcp_port = mcp.port()
cfg.mcp = False
mcp.apply(cfg)
check("mcp: apply stops when disabled", not mcp.running() and not mcp.call_in_flight())
check("mcp: registration command", mcp.register_command(cfg).startswith("claude mcp add --transport http kigad " + mcp.url(cfg))
      and tok in mcp.register_command(cfg))

failed = [n for n, ok in checks if not ok]
print("\n%d checks, %d failed%s" % (len(checks), len(failed), (": " + ", ".join(failed)) if failed else ""))
sys.exit(1 if failed else 0)
