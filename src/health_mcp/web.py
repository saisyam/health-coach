"""A simple chat page for your health data, served on this computer only.

    pip install -e ".[ui]"
    python -m health_mcp.web                 # opens http://127.0.0.1:7860
    python -m health_mcp.web --model qwen3.5:4b --port 7861

Same engine as the terminal chat (health_mcp.chat): our system prompt, the
health tools, a local model through Ollama (or LM Studio with --api). Nothing
leaves the computer: the page binds to 127.0.0.1, Gradio's usage analytics and
share links are off, and the page uses system fonts rather than web fonts.

Saving data is never automatic. When the model wants to log CPAP numbers or
vitals, or confirm a lab import, the page shows exactly what would be saved and
waits for the Save button. Only then is the tool called, with those arguments.
"""

from __future__ import annotations

import os

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")  # before gradio is imported

import argparse
import json
import sys
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .ask import LMSTUDIO_MCP, SYSTEM, server_env
from .chat import OLLAMA, pick_model, trim, turn

PENDING_NOTE = ("Not saved yet: the page is showing the person these values with a Save button. "
                "Tell them what you prepared to save and that it is waiting for them to press Save. "
                "Do not call the tool again.")


class Health:
    """Settings for reaching the health MCP server; one short session per request."""

    def __init__(self, people: str, config: Path | None):
        self.extra = server_env(config)
        self.people = people or self.extra.get("HEALTH_MCP_PEOPLE", "me")
        self.db = self.extra.get("HEALTH_MCP_DB", "~/.health-mcp/health.duckdb (default)")
        self.params = StdioServerParameters(
            command=str(Path(sys.executable).with_name("health-mcp")),
            env={**os.environ, **self.extra, "HEALTH_MCP_PEOPLE": self.people})

    @asynccontextmanager
    async def session(self):
        async with stdio_client(self.params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                yield s

    @staticmethod
    async def tools(s) -> list[dict]:
        return [{"type": "function", "function": {
            "name": t.name, "description": t.description or "",
            "parameters": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)}}
            for t in (await s.list_tools()).tools]

    def system(self) -> dict:
        return {"role": "system",
                "content": f"{SYSTEM} People: {self.people}. Today is {date.today():%A %Y-%m-%d}."}


def describe(name: str, args: dict) -> str:
    shown = ", ".join(f"{k}={v}" for k, v in args.items() if k != "person" and v not in (None, ""))
    return f"{name}({shown})"


def tool_bubble(name: str, args: dict, status: str = "done") -> dict:
    return {"role": "assistant", "content": f"```json\n{json.dumps(args, indent=1)}\n```",
            "metadata": {"title": f"Tool: {describe(name, args)}", "status": status}}


def build(health: Health, api: str, models: list[str], model: str):
    import gradio as gr

    async def send(text, shown, history, pending, model_name):
        text = (text or "").strip()
        if not text:
            yield gr.skip(), shown, history, pending, gr.skip()
            return
        history = [health.system(), *history[1:]] if history else [health.system()]
        history.append({"role": "user", "content": text})
        shown = [*shown, {"role": "user", "content": text},
                 {"role": "assistant", "content": f"Thinking ({model_name})...",
                  "metadata": {"title": "Working", "status": "pending"}}]
        yield gr.update(value="", interactive=False), shown, history, pending, gr.update(value="")
        calls: list[tuple[str, dict]] = []
        wanted: list[tuple[str, dict]] = []

        async def hold(name, args):  # write calls wait for the Save button
            wanted.append((name, args))
            return False

        try:
            async with health.session() as s:
                answer = await turn(s, api, model_name, history, await Health.tools(s), False,
                                    approve=hold, on_call=lambda n, a: calls.append((n, a)),
                                    declined_note=PENDING_NOTE)
        except Exception as e:  # server start-up or tool failure: show it rather than hang
            answer = f"(something went wrong: {e})"
        shown = shown[:-1] + [tool_bubble(n, a) for n, a in calls] + [{"role": "assistant", "content": answer}]
        pending = wanted
        yield gr.update(value="", interactive=True), shown, trim(history), pending, save_panel(pending)

    def save_panel(pending):
        if not pending:
            return gr.update(value="")
        lines = "\n".join(f"- `{describe(n, a)}`" for n, a in pending)
        return gr.update(value=f"**Waiting for you to save:**\n\n{lines}")

    async def save(shown, history, pending):
        results = []
        try:
            async with health.session() as s:
                for name, args in pending:
                    res = await s.call_tool(name, args)
                    results.append((name, args, res.content[0].text if res.content else ""))
        except Exception as e:
            results.append(("error", {}, str(e)))
        note = "\n\n".join(f"Saved `{describe(n, a)}`:\n```json\n{t[:3000]}\n```" for n, a, t in results)
        shown = [*shown, {"role": "assistant", "content": note}]
        history = [*history, {"role": "user", "content": "(I pressed Save.)"},
                   {"role": "assistant", "content": "Saved. Tool results:\n" + "\n".join(t[:2000] for *_, t in results)}]
        return shown, trim(history), [], gr.update(value=""), gr.update(visible=False)

    def discard(shown, pending):
        shown = [*shown, {"role": "assistant", "content": "Not saved. Tell me what to change."}]
        return shown, [], gr.update(value=""), gr.update(visible=False)

    def clear():
        return [], [], [], gr.update(value=""), gr.update(visible=False)

    with gr.Blocks(title="Health chat") as page:
        gr.Markdown(f"### Health chat\nLocal model, local data · {health.people} · `{health.db}`")
        with gr.Row():
            pick = gr.Dropdown(models, value=model, label="Model", scale=3)
            new = gr.Button("New conversation", scale=1)
        chat = gr.Chatbot(height=560, label="Conversation", feedback_options=None, buttons=["copy"],
                          placeholder="Ask about your sleep, oxygen, CPAP, vitals or labs. "
                                      "Paste your myAir numbers to log them.")
        with gr.Group(visible=False) as panel:
            waiting = gr.Markdown()
            with gr.Row():
                ok = gr.Button("Save", variant="primary")
                no = gr.Button("Don't save")
        box = gr.Textbox(placeholder="How did I sleep last night?", show_label=False, submit_btn=True,
                         autofocus=True)
        history = gr.State([])
        pending = gr.State([])

        box.submit(send, [box, chat, history, pending, pick], [box, chat, history, pending, waiting]) \
            .then(lambda p: gr.update(visible=bool(p)), pending, panel)
        ok.click(save, [chat, history, pending], [chat, history, pending, waiting, panel])
        no.click(discard, [chat, pending], [chat, pending, waiting, panel])
        new.click(clear, None, [chat, history, pending, waiting, panel])
    return page


def main() -> None:
    ap = argparse.ArgumentParser(description="Chat page for your health data (local only).")
    ap.add_argument("--api", default=os.environ.get("HEALTH_MCP_LLM_API", OLLAMA))
    ap.add_argument("--model", help="default: granite4.2:8b if available")
    ap.add_argument("--people", default=os.environ.get("HEALTH_MCP_PEOPLE", ""))
    ap.add_argument("--config", type=Path, default=LMSTUDIO_MCP)
    ap.add_argument("--port", type=int, default=7860)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    try:
        import gradio as gr
    except ImportError:
        sys.exit('The chat page needs Gradio: pip install -e ".[ui]"')
    import urllib.request
    model = pick_model(a.api, a.model)
    with urllib.request.urlopen(f"{a.api}/models", timeout=10) as r:
        models = [m["id"] for m in json.load(r)["data"] if "embed" not in m["id"]]
    theme = gr.themes.Soft(font=["system-ui", "sans-serif"], font_mono=["ui-monospace", "monospace"])
    build(Health(a.people, a.config), a.api, models, model).launch(
        server_name="127.0.0.1", server_port=a.port, share=False, inbrowser=not a.no_browser,
        theme=theme, footer_links=[], mcp_server=False, ssr_mode=False)


if __name__ == "__main__":
    main()
