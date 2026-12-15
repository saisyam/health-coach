"""Ask a local model a question with the health tools attached, from the terminal.

    python -m health_mcp.ask "How was my oxygen last night?"
    python -m health_mcp.ask --model qwen3-8b "..."

Talks to LM Studio's OpenAI-compatible server (start it with ``lms server
start``) and runs the health MCP server as a subprocess, so the question, the
tool results and the answer all stay on this computer. Prints every tool call,
which makes it handy for checking whether a model reads the tools faithfully.

    --api URL   default http://localhost:1234/v1 (or $HEALTH_MCP_LLM_API)
    --model ID  default: the first chat model the server has loaded
    --config    MCP config whose "health" server settings to use (default
                ~/.lmstudio/mcp.json), so answers match the chat app
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.request
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SYSTEM = ("You help the user understand and track their own health data using the tools. Call a tool before "
          "answering, quote only numbers the tools return, and never diagnose. "
          "Lead with the one or two things that stand out, compared with the person's usual where the tools give "
          "it (for example 'lowest of your last 10 nights'), then give the few numbers that support them. Don't "
          "list every field unless asked; offer more detail instead. Never invent a comparison the tools don't give. "
          "When a number comes with a note, caveat or 'what this device cannot tell' in the tool result, carry "
          "that caveat with the number (for example that a 3-point drop rate is not a sleep-study AHI, or that "
          "readings covered only part of the night). "
          "When the user gives readings (CPAP results, weight, blood pressure, waist), save them with the logging "
          "tools and read back what was saved. Use the today tool to resolve 'last night' or 'yesterday'.")


NUM_CTX = int(os.environ.get("HEALTH_MCP_NUM_CTX", "16384"))


def is_ollama(api: str) -> bool:
    return ":11434" in api or os.environ.get("HEALTH_MCP_OLLAMA") == "1"


def complete(api: str, body: dict) -> dict:
    """One chat completion in OpenAI shape. For Ollama, use its native /api/chat so the
    context window can be set: its OpenAI-compatible endpoint ignores it and a fresh
    load gets 4096 tokens, too small for tool results."""
    if not is_ollama(api):
        return _post(api, body)
    root = api.split("/v1")[0]
    msgs = []
    for m in body["messages"]:
        m = dict(m)
        if m.get("tool_calls"):
            m["tool_calls"] = [{"function": {"name": c["function"]["name"],
                                             "arguments": json.loads(c["function"].get("arguments") or "{}")}}
                               for c in m["tool_calls"]]
        if m.get("role") == "tool":
            m = {"role": "tool", "content": m["content"], "tool_name": m.get("name", "")}
        msgs.append(m)
    native = {"model": body["model"], "messages": msgs, "tools": body.get("tools"), "stream": False,
              "options": {"num_ctx": NUM_CTX, "temperature": body.get("temperature", 0.2)}}
    req = urllib.request.Request(f"{root}/api/chat", json.dumps(native).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        out = json.load(r)["message"]
    calls = [{"id": f"call_{i}", "type": "function",
              "function": {"name": c["function"]["name"], "arguments": json.dumps(c["function"].get("arguments") or {})}}
             for i, c in enumerate(out.get("tool_calls") or [])]
    msg = {"role": "assistant", "content": out.get("content") or ""}
    if calls:
        msg["tool_calls"] = calls
    return {"choices": [{"message": msg}]}


def _post(api: str, body: dict) -> dict:
    req = urllib.request.Request(f"{api}/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        return json.load(r)


def _default_model(api: str) -> str:
    with urllib.request.urlopen(f"{api}/models", timeout=30) as r:
        ids = [m["id"] for m in json.load(r)["data"]]
    chat = [i for i in ids if "embed" not in i]
    if not chat:
        sys.exit("No chat model loaded in LM Studio.")
    return chat[0]


LMSTUDIO_MCP = Path.home() / ".lmstudio" / "mcp.json"


def server_env(config: Path | None) -> dict:
    """The health server's settings from an MCP config (LM Studio's by default),
    so the terminal sees the same database and folders as the chat app.
    Variables already set in the shell win."""
    env: dict = {}
    if config and config.exists():
        servers = json.loads(config.read_text()).get("mcpServers", {})
        entry = servers.get("health") or next(
            (s for s in servers.values() if "health-mcp" in str(s.get("command", ""))), {})
        env = dict(entry.get("env") or {})
    return {**env, **{k: v for k, v in os.environ.items() if k.startswith("HEALTH_MCP_")}}


async def ask(question: str, api: str, model: str, people: str, max_turns: int = 6,
              config: Path | None = LMSTUDIO_MCP) -> str:
    server = Path(sys.executable).with_name("health-mcp")
    extra = server_env(config)
    people = people or extra.get("HEALTH_MCP_PEOPLE", "me")
    print(f"  (database: {extra.get('HEALTH_MCP_DB', '~/.health-mcp/health.duckdb (default)')})", file=sys.stderr)
    params = StdioServerParameters(command=str(server),
                                   env={**os.environ, **extra, "HEALTH_MCP_PEOPLE": people})
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = [{"type": "function", "function": {
                "name": t.name, "description": t.description or "",
                "parameters": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)}}
                for t in (await s.list_tools()).tools]
            msgs = [{"role": "system", "content": f"{SYSTEM} People: {people}."},
                    {"role": "user", "content": question}]
            for _ in range(max_turns):
                m = complete(api, {"model": model, "messages": msgs, "tools": tools,
                                   "temperature": 0.2})["choices"][0]["message"]
                msgs.append(m)
                calls = m.get("tool_calls") or []
                if not calls:
                    return m.get("content") or ""
                for c in calls:
                    args = json.loads(c["function"].get("arguments") or "{}")
                    print(f"  -> {c['function']['name']}({json.dumps(args)})", file=sys.stderr)
                    res = await s.call_tool(c["function"]["name"], args)
                    text = res.content[0].text if res.content else ""
                    print(f"  <- {text[:300]}", file=sys.stderr)
                    msgs.append({"role": "tool", "tool_call_id": c["id"], "content": text})
            return "(stopped after too many tool calls)"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("question")
    ap.add_argument("--api", default=os.environ.get("HEALTH_MCP_LLM_API", "http://localhost:1234/v1"))
    ap.add_argument("--model")
    ap.add_argument("--people", default=os.environ.get("HEALTH_MCP_PEOPLE", ""))
    ap.add_argument("--config", type=Path, default=LMSTUDIO_MCP,
                    help="MCP config to take the server's settings from (default: LM Studio's)")
    a = ap.parse_args()
    print(asyncio.run(ask(a.question, a.api, a.model or _default_model(a.api), a.people, config=a.config)))


if __name__ == "__main__":
    main()
