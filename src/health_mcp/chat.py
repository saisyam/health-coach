"""Chat with a local model about your health data, in the terminal.

    python -m health_mcp.chat                      # Ollama + granite4.2:8b by default
    python -m health_mcp.chat --api http://localhost:1234/v1 --model granite-4.2-8b-mlx   # LM Studio

A multi-turn conversation with the health tools attached. The model, the tools
and your data all stay on this computer. Every tool call is shown; any call that
writes data (logging CPAP or vitals, saving a lab import) waits for you to
approve it first.

Commands:  /help  /reset (start over)  /verbose (show tool results)  /quit

The health server's settings (database, people, CSV folder) come from the
HEALTH_MCP_* environment variables, else from an MCP config file (--config,
default LM Studio's ~/.lmstudio/mcp.json).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.error
from datetime import date
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .ask import LMSTUDIO_MCP, SYSTEM, complete, server_env

OLLAMA = "http://localhost:11434/v1"
PREFERRED_MODELS = ("granite4.2:8b", "granite-4.2-8b-mlx")
MAX_TURNS_PER_QUESTION = 8
MAX_TOOL_CHARS = 8000        # a tool result longer than this is cut, so history stays inside the model's context
MAX_HISTORY_MESSAGES = 40    # older turns are dropped (the system prompt is always kept)


def writes_data(name: str, args: dict) -> bool:
    """Tool calls that change stored data and need the person's approval."""
    return name in ("log_cpap", "log_vitals") or (name == "import_lab_report" and bool(args.get("confirm")))


def pick_model(api: str, wanted: str | None) -> str:
    import urllib.request
    try:
        with urllib.request.urlopen(f"{api}/models", timeout=10) as r:
            ids = [m["id"] for m in json.load(r)["data"]]
    except (urllib.error.URLError, OSError):
        sys.exit(f"Can't reach a model server at {api}. Is Ollama (or LM Studio's server) running?")
    if wanted:
        if wanted not in ids:
            sys.exit(f"Model {wanted!r} isn't available at {api}. Available: {', '.join(ids)}")
        return wanted
    for m in PREFERRED_MODELS:
        if m in ids:
            return m
    chat = [i for i in ids if "embed" not in i]
    if not chat:
        sys.exit(f"No chat model available at {api}.")
    return chat[0]


def trim(history: list[dict]) -> list[dict]:
    """Keep the system prompt and the most recent messages, never starting on a tool result."""
    if len(history) <= MAX_HISTORY_MESSAGES:
        return history
    rest = history[-(MAX_HISTORY_MESSAGES - 1):]
    while rest and rest[0]["role"] != "user":
        rest = rest[1:]
    return [history[0], *rest]


def show_call(name: str, args: dict) -> None:
    shown = ", ".join(f"{k}={v!r}" for k, v in args.items() if k != "person")
    print(f"  [tool] {name}({shown})", flush=True)


async def ask_yes(prompt: str) -> bool:
    answer = await asyncio.to_thread(input, prompt)
    return answer.strip().lower() in ("y", "yes")


async def turn(session, api: str, model: str, history: list[dict], tools: list[dict], verbose: bool,
               approve=None, on_call=None, declined_note: str | None = None) -> str:
    """Run one user question to an answer, executing tool calls on the way.
    ``approve(name, args)`` decides write calls (default: ask in the terminal);
    ``on_call(name, args)`` is told about every call (default: print it)."""
    approve = approve or (lambda name, args: ask_yes("  Save this? [y/N] "))
    on_call = on_call or show_call
    for _ in range(MAX_TURNS_PER_QUESTION):
        body = {"model": model, "messages": trim(history), "tools": tools, "temperature": 0.2}
        try:
            msg = (await asyncio.to_thread(complete, api, body))["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            return f"(model server error {e.code}: {e.read()[:200].decode(errors='replace')})"
        except (urllib.error.URLError, OSError) as e:
            return f"(can't reach the model server: {e})"
        history.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
        calls = msg.get("tool_calls") or []
        if not calls:
            return msg.get("content") or ""
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            on_call(name, args)
            if writes_data(name, args) and not await approve(name, args):
                text = json.dumps({"written": False, "note": declined_note or
                                   "The person declined; nothing was saved. Ask what to change."})
            else:
                res = await session.call_tool(name, args)
                text = res.content[0].text if res.content else ""
                if len(text) > MAX_TOOL_CHARS:
                    text = text[:MAX_TOOL_CHARS] + "\n...(cut to fit the model's context)"
                if verbose:
                    print("  " + text[:1500].replace("\n", "\n  "))
            history.append({"role": "tool", "tool_call_id": c.get("id") or name, "name": name, "content": text})
    return "(stopped: too many tool calls for one question)"


async def run(api: str, model: str, people: str, config: Path | None) -> None:
    extra = server_env(config)
    people = people or extra.get("HEALTH_MCP_PEOPLE", "me")
    db = extra.get("HEALTH_MCP_DB", "~/.health-mcp/health.duckdb (default)")
    server = Path(sys.executable).with_name("health-mcp")
    params = StdioServerParameters(command=str(server), env={**os.environ, **extra, "HEALTH_MCP_PEOPLE": people})
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            tools = [{"type": "function", "function": {
                "name": t.name, "description": t.description or "",
                "parameters": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)}}
                for t in (await session.list_tools()).tools]
            system = {"role": "system", "content": f"{SYSTEM} People: {people}. Today is {date.today():%A %Y-%m-%d}."}
            history = [system]
            verbose = False
            print(f"health chat · {model} at {api} · {len(tools)} tools · data: {db}")
            print("Ask about your sleep, oxygen, CPAP, vitals or labs. /help for commands, /quit to leave.\n")
            while True:
                try:
                    q = (await asyncio.to_thread(input, "you> ")).strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return
                if not q:
                    continue
                if q in ("/quit", "/exit", "/q"):
                    return
                if q == "/help":
                    print(__doc__.split("Commands:")[1].split("\n\n")[0].strip())
                    continue
                if q == "/reset":
                    history = [system]
                    print("(conversation cleared)")
                    continue
                if q == "/verbose":
                    verbose = not verbose
                    print(f"(tool results {'shown' if verbose else 'hidden'})")
                    continue
                history.append({"role": "user", "content": q})
                answer = await turn(session, api, model, history, tools, verbose)
                print(f"\n{answer.strip()}\n", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Chat with a local model about your health data.")
    ap.add_argument("--api", default=os.environ.get("HEALTH_MCP_LLM_API", OLLAMA),
                    help=f"OpenAI-compatible model server (default {OLLAMA}, Ollama)")
    ap.add_argument("--model", help="default: granite4.2:8b / granite-4.2-8b-mlx if available")
    ap.add_argument("--people", default=os.environ.get("HEALTH_MCP_PEOPLE", ""))
    ap.add_argument("--config", type=Path, default=LMSTUDIO_MCP,
                    help="MCP config whose 'health' server settings to use")
    a = ap.parse_args()
    try:
        import readline  # noqa: F401  (arrow keys and history in input())
    except ImportError:
        pass
    asyncio.run(run(a.api, pick_model(a.api, a.model), a.people, a.config))


if __name__ == "__main__":
    main()
