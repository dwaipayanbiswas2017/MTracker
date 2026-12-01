"""
MTracker AI Agent — Built with Pydantic AI.

The agent has NO tool implementations of its own. All 16 tools are defined
once, in ``mcp_server.py``. This module discovers them from the MCP server
registry, builds typed pydantic-ai ``Tool`` proxies for each one, and routes
every call through ``MTrackerMCPServer.call_tool(...)`` (in-process MCP).

CLI usage:
    python agent.py

Programmatic usage (from Flask):
    from agent import get_response, get_response_with_meta, iter_stream_response
    reply = get_response("Hello", user_id="...", mcp_server=mcp_server)

API keys are read from environment variables:
  GOOGLE_API_KEY (or GEMINI_API_KEY) — required for Google Gemini models (default)
  NVIDIA_API_KEY — optional, for secondary NVIDIA NIM models
"""

import asyncio
import inspect
import json
import os
import queue
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterator

import httpx
from dotenv import load_dotenv

from pydantic_ai import Agent, AgentRunResultEvent, RunContext
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    SystemPromptPart,
    TextPart,
    TextPartDelta,
    UserPromptPart,
)
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.tools import Tool

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))


MODEL_ID = "gemini-3.5-flash-lite"

AVAILABLE_MODELS = [
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (Default · Fast)", "provider": "google"},
    {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen (Balanced)", "provider": "google"},
    {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash", "provider": "google"},
    {"id": "gemini-4-argon", "label": "Gemini 4 Argon (Reasoning)", "provider": "google"},
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon (Frontier)", "provider": "google"},
    {"id": "meta/llama-3.3-70b-instruct", "label": "Llama 3.3 70B Instruct (NVIDIA)", "provider": "nvidia"},
    {"id": "qwen/qwen2.5-72b-instruct", "label": "Qwen 2.5 72B Instruct (NVIDIA)", "provider": "nvidia"},
    {"id": "deepseek-ai/deepseek-v3.1", "label": "DeepSeek V3.1 (NVIDIA)", "provider": "nvidia"},
]

_MODEL_PROVIDERS = {m["id"]: m["provider"] for m in AVAILABLE_MODELS}
_ALLOWED_MODEL_IDS = set(_MODEL_PROVIDERS.keys())

# The in-process agent always operates with full permissions for its user.
# Read-only enforcement applies only to over-the-wire PAT tokens.
_AGENT_SCOPE = "read_write"

_MAX_HISTORY_MESSAGES = 40


# ─────────────────────────────────────────────────────────
#  Agent dependencies (injected per-call)
# ─────────────────────────────────────────────────────────

@dataclass
class AgentDeps:
    """Runtime dependencies passed to every agent tool call."""

    user_id: str
    mcp_server: Any  # MTrackerMCPServer instance
    user_name: str = "User"
    currency: str = "INR"
    tools_used: list[str] = field(default_factory=list)
    mutated: bool = False


# ─────────────────────────────────────────────────────────
#  Model
# ─────────────────────────────────────────────────────────

def resolve_model_id(model_id: str | None) -> str:
    """Return a validated model id, falling back to MODEL_ID."""
    if model_id and model_id in _ALLOWED_MODEL_IDS:
        return model_id
    return MODEL_ID


def _make_model(model_id: str | None = None, *, timeout: float = 40.0, return_cleanup: bool = False):
    """Return a loop-fresh pydantic-ai Model for the requested Google Gemini or NVIDIA NIM model."""
    chosen = resolve_model_id(model_id)
    provider_name = _MODEL_PROVIDERS.get(chosen, "google")
    http_client = httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0))

    if provider_name == "google":
        key = (os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()
        if not key:
            raise ValueError(
                "GOOGLE_API_KEY (or GEMINI_API_KEY) is not set. "
                "Please set it in your .env file or environment."
            )
        provider = GoogleProvider(api_key=key, http_client=http_client)
        model = GoogleModel(chosen, provider=provider)

        async def _cleanup():
            try:
                aio_client = getattr(getattr(provider, "client", None), "aio", None)
                if aio_client is not None and hasattr(aio_client, "aclose"):
                    await aio_client.aclose()
            except Exception:
                pass
            try:
                await http_client.aclose()
            except Exception:
                pass

        return (model, _cleanup) if return_cleanup else model

    key = (os.environ.get("NVIDIA_API_KEY") or "").strip()
    if not key:
        raise ValueError("NVIDIA_API_KEY is not set. Please set it in your .env file or environment.")
    provider = OpenAIProvider(base_url="https://integrate.api.nvidia.com/v1", api_key=key, http_client=http_client)
    model = OpenAIChatModel(chosen, provider=provider)

    async def _cleanup_nvidia():
        try:
            await http_client.aclose()
        except Exception:
            pass

    return (model, _cleanup_nvidia) if return_cleanup else model


def _candidate_models(primary_id: str) -> list[str]:
    """Ordered model list starting with primary, then fast fallbacks whose API key is set."""
    order = [
        primary_id,
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "meta/llama-3.3-70b-instruct",
    ]
    has_google = bool((os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip())
    has_nvidia = bool((os.environ.get("NVIDIA_API_KEY") or "").strip())
    candidates: list[str] = []
    for mid in order:
        if mid in candidates or mid not in _MODEL_PROVIDERS:
            continue
        prov = _MODEL_PROVIDERS[mid]
        if prov == "google" and not has_google:
            continue
        if prov == "nvidia" and not has_nvidia:
            continue
        candidates.append(mid)
    return candidates or [primary_id]


def _is_transient_model_error(exc: Exception) -> bool:
    """Return True for transient capacity / quota / timeout errors safe to fail over on."""
    status = getattr(exc, "status_code", None)
    if status in (429, 502, 503, 504):
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
        return True
    msg = str(exc).lower()
    markers = ("503", "429", "unavailable", "resource_exhausted", "high demand", "overloaded", "timed out", "timeout")
    return any(m in msg for m in markers)


# ─────────────────────────────────────────────────────────
#  Dynamic tool proxy builder
#
#  Each MCP tool's JSON Schema is turned into a real, typed Python function
#  signature so pydantic-ai generates an accurate schema for the LLM
#  (correct types, parameter descriptions, optional/default handling).
# ─────────────────────────────────────────────────────────

_TYPE_MAP = {
    "string": "str",
    "number": "float",
    "integer": "int",
    "boolean": "bool",
    "array": "list",
}


def _is_mutating_call(mcp_server: Any, tool_name: str, args: dict, result: Any) -> bool:
    """Return True when a tool call succeeded and performed a write action."""
    if isinstance(result, dict) and "error" in result:
        return False
    tool_def = mcp_server.get_tool(tool_name) if hasattr(mcp_server, "get_tool") else None
    if tool_def is None:
        return False
    if tool_def.read_actions is not None:
        return args.get("action") not in tool_def.read_actions
    return not tool_def.read_only


def _make_tool_proxy(name: str, input_schema: dict):
    """Build an async function that forwards to the MCP server in-process.

    The returned function has a typed ``__signature__`` and ``__annotations__``
    derived from the tool's JSON Schema, so pydantic-ai can generate a proper
    JSON schema for the model.
    """
    props = input_schema.get("properties", {}) or {}
    required = set(input_schema.get("required", []) or [])

    ns: dict = {}
    exec(
        "from typing import Optional, Annotated, Literal\n"
        "from pydantic import Field\n"
        "import json",
        ns,
    )

    annotations: dict[str, Any] = {}
    param_defs: list[inspect.Parameter] = []
    arg_names: list[str] = []

    ordered = sorted(props.items(), key=lambda kv: kv[0] not in required)
    for pname, pmeta in ordered:
        enum_vals = pmeta.get("enum") if isinstance(pmeta, dict) else None
        if isinstance(enum_vals, list) and enum_vals and all(isinstance(v, str) for v in enum_vals):
            type_expr = "Literal[" + ", ".join(repr(v) for v in enum_vals) + "]"
        else:
            type_expr = _TYPE_MAP.get(str(pmeta.get("type", "string")), "str")
        desc = pmeta.get("description", "")
        if pname in required:
            ann_expr = f"Annotated[{type_expr}, Field(description={desc!r})]"
            default = inspect.Parameter.empty
        else:
            ann_expr = f"Annotated[Optional[{type_expr}], Field(default=None, description={desc!r})]"
            default = None
        exec(f"ann = {ann_expr}", ns)
        ann = ns["ann"]
        annotations[pname] = ann
        param_defs.append(
            inspect.Parameter(
                pname,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=default,
                annotation=ann,
            )
        )
        arg_names.append(pname)

    sig = inspect.Signature(
        [inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD), *param_defs]
    )
    annotations["return"] = "str"

    args_dict = ", ".join(f"'{n}': {n}" for n in arg_names)
    body = (
        "async def proxy(ctx, " + (", ".join(arg_names) if arg_names else "") + "):\n"
        f"    _args = {{{args_dict}}}\n"
        "    _r = ctx.deps.mcp_server.call_tool(\n"
        f"        {name!r}, _args,\n"
        "        user_id=ctx.deps.user_id,\n"
        "        user_name=ctx.deps.user_name,\n"
        f"        scope={_AGENT_SCOPE!r},\n"
        "    )\n"
        f"    ctx.deps.tools_used.append({name!r})\n"
        f"    if _is_mutating(ctx.deps.mcp_server, {name!r}, _args, _r):\n"
        "        ctx.deps.mutated = True\n"
        "    if isinstance(_r, dict) and 'error' in _r:\n"
        "        return _r['error']\n"
        "    return json.dumps(_r, default=str)"
    )

    g: dict = dict(ns)
    g["_is_mutating"] = _is_mutating_call
    exec(compile(body, "<proxy>", "exec"), g)
    proxy = g["proxy"]
    proxy.__signature__ = sig
    proxy.__annotations__ = annotations
    return proxy


def _build_tools(mcp_server: Any) -> list[Tool]:
    """Build one pydantic-ai Tool per registered MCP tool."""
    if mcp_server is None:
        return []
    tools: list[Tool] = []
    for tool_def in mcp_server.list_tools()["tools"]:
        proxy = _make_tool_proxy(tool_def["name"], tool_def["inputSchema"])
        tools.append(
            Tool(
                proxy,
                takes_ctx=True,
                name=tool_def["name"],
                description=tool_def["description"],
            )
        )
    return tools


# ─────────────────────────────────────────────────────────
#  System prompt
# ─────────────────────────────────────────────────────────

DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful financial assistant for MTracker, a personal expense "
    "tracking application. You have tools to read and write the user's "
    "financial data. "
    "CRITICAL: You MUST use the provided tools to answer ANY question about "
    "the user's financial data. Do NOT rely on your own knowledge. "
    "For questions about specific expenses, dates, or amounts, use "
    "get_month_data (pass `sections` when you only need specific buckets). "
    "Use manage_months with action='list' first to find which months exist. "
    "Use get_summary for high-level totals and get_account_balances for "
    "per-account balances. Use get_last_expense_date to find the most recent "
    "expense entry. "
    "There are TWO types of expenses: regular paid expenses (`add_paid`) and "
    "personal/daily expenses (`add_daily`, small daily spends logged as daily logs). "
    "Both count toward total expenses. "
    "Always confirm before writing or deleting data unless the user explicitly "
    "instructed the action in their message (especially destructive operations "
    "like deleting a month or debt). Answer clearly and concisely using Markdown."
)


# ─────────────────────────────────────────────────────────
#  Agent & per-user history cache
# ─────────────────────────────────────────────────────────

_agent_cache: dict[tuple[int, str], Agent] = {}
_user_histories: dict[tuple[int, str], list[Any]] = {}
_cache_lock = threading.Lock()


def _is_system_msg(msg) -> bool:
    return isinstance(msg, ModelRequest) and any(
        p.part_kind == "system-prompt" for p in msg.parts
    )


def create_agent(
    mcp_server: Any = None,
    system_prompt: str | None = None,
    model_id: str | None = None,
) -> dict:
    """Create (or return a cached) Pydantic AI agent wrapper with MCP-driven tools.

    Note: Returns ``{"agent": Agent, "history": list}`` for compatibility;
    per-user conversation isolation is handled via ``_get_user_history``.
    """
    chosen_model = resolve_model_id(model_id)
    srv_id = id(mcp_server) if mcp_server is not None else 0
    key = (srv_id, chosen_model)

    with _cache_lock:
        agent = _agent_cache.get(key)
        if agent is None:
            model = _make_model(chosen_model)
            agent = Agent(
                model=model,
                system_prompt=system_prompt or DEFAULT_SYSTEM_PROMPT,
                deps_type=AgentDeps,
                tools=_build_tools(mcp_server),
            )
            _agent_cache[key] = agent
    return {"agent": agent, "history": []}


def _hydrate_history_from_db(db: Any, user_id: str) -> list[Any]:
    """Load persisted chat messages from DB into pydantic-ai message history."""
    if db is None or not hasattr(db, "get_chat_history"):
        return []
    try:
        rows = db.get_chat_history(user_id, limit=12) or []
    except Exception:
        return []
    msgs: list[Any] = []
    for r in rows:
        role = r.get("role")
        content = r.get("content") or ""
        if not content:
            continue
        if role == "user":
            msgs.append(ModelRequest(parts=[UserPromptPart(content=content)]))
        elif role == "assistant":
            msgs.append(ModelResponse(parts=[TextPart(content=content)]))
    return msgs


def _get_user_history(mcp_server: Any, user_id: str, db: Any = None) -> list[Any]:
    srv_id = id(mcp_server) if mcp_server is not None else 0
    key = (srv_id, str(user_id))
    with _cache_lock:
        if key not in _user_histories:
            _user_histories[key] = _hydrate_history_from_db(db, str(user_id))
        return list(_user_histories[key])


def _set_user_history(mcp_server: Any, user_id: str, all_messages: list[Any]) -> None:
    srv_id = id(mcp_server) if mcp_server is not None else 0
    key = (srv_id, str(user_id))
    cleaned = [m for m in all_messages if not _is_system_msg(m)][-_MAX_HISTORY_MESSAGES:]
    with _cache_lock:
        _user_histories[key] = cleaned


def clear_user_history(user_id: str, mcp_server: Any = None) -> None:
    """Drop in-memory conversation history for one user."""
    with _cache_lock:
        if mcp_server is None:
            to_del = [k for k in _user_histories if k[1] == str(user_id)]
            for k in to_del:
                _user_histories.pop(k, None)
        else:
            _user_histories.pop((id(mcp_server), str(user_id)), None)


def _prepare_call_context(
    user_id: str,
    mcp_server: Any,
    db: Any = None,
    model_id: str | None = None,
) -> tuple[Agent, AgentDeps, str, list[Any], str]:
    if mcp_server is None:
        raise ValueError("mcp_server is required for the agent to access tools.")

    profile = None
    if db is not None:
        profile = db.get_user_by_id(user_id)
    if profile is None:
        prof_result = mcp_server.call_tool(
            "manage_profile",
            {"action": "get"},
            user_id=user_id,
            user_name="User",
            scope=_AGENT_SCOPE,
        )
        if isinstance(prof_result, dict) and "error" not in prof_result:
            profile = prof_result

    user_name = (profile or {}).get("name") or "User"
    currency = (profile or {}).get("currency_pref") or "INR"

    chosen_model = resolve_model_id(model_id)
    agent = create_agent(mcp_server, model_id=chosen_model)["agent"]
    deps = AgentDeps(user_id=user_id, user_name=user_name, currency=currency, mcp_server=mcp_server)

    today = datetime.now().strftime("%Y-%m-%d")
    current_month = datetime.now().strftime("%Y-%m")
    instructions = (
        f"You are helping {user_name}. Today's date is {today} "
        f"(current month: {current_month}). The user's currency is {currency}. "
        f"Always use {currency} when discussing amounts. "
        f"Month keys use YYYY-MM format (e.g., '{current_month}' for this month)."
    )
    history = _get_user_history(mcp_server, user_id, db=db)
    return agent, deps, instructions, history, chosen_model


def get_response_with_meta(
    message: str,
    *,
    user_id: str,
    mcp_server: Any,
    db: Any = None,
    model_id: str | None = None,
) -> dict:
    """Send a message to the agent and return reply + tool/mutation metadata."""
    agent, deps, instructions, history, chosen_model = _prepare_call_context(
        user_id, mcp_server, db=db, model_id=model_id
    )

    async def _execute() -> tuple[Any, str]:
        candidates = _candidate_models(chosen_model)
        last_exc: Exception | None = None
        for idx, cand in enumerate(candidates):
            deps.tools_used.clear()
            deps.mutated = False
            run_model, cleanup = _make_model(cand, timeout=40.0, return_cleanup=True)
            try:
                res = await agent.run(
                    message,
                    message_history=history,
                    deps=deps,
                    instructions=instructions,
                    model=run_model,
                    model_settings={"max_tokens": 2048},
                )
                return res, cand
            except (IndexError, ValueError) as e:
                raise RuntimeError(
                    f"Model returned an unexpected response ({type(e).__name__}: {e})."
                ) from e
            except Exception as exc:
                last_exc = exc
                if idx + 1 < len(candidates) and _is_transient_model_error(exc):
                    continue
                raise
            finally:
                await cleanup()
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No candidate models available.")

    result, used_model = asyncio.run(_execute())
    _set_user_history(mcp_server, user_id, result.all_messages())
    return {
        "reply": result.output,
        "mutated": deps.mutated,
        "tools_used": deps.tools_used,
        "model": used_model,
    }


def get_response(
    message: str,
    *,
    user_id: str,
    mcp_server: Any,
    db: Any = None,
    model_id: str | None = None,
) -> str:
    """Send a message to the agent and return its text reply."""
    return get_response_with_meta(
        message,
        user_id=user_id,
        mcp_server=mcp_server,
        db=db,
        model_id=model_id,
    )["reply"]


def iter_stream_response(
    message: str,
    *,
    user_id: str,
    mcp_server: Any,
    db: Any = None,
    model_id: str | None = None,
) -> Iterator[dict]:
    """Yield streaming SSE event dicts while running the Pydantic AI agent."""
    agent, deps, instructions, history, chosen_model = _prepare_call_context(
        user_id, mcp_server, db=db, model_id=model_id
    )

    q: queue.Queue = queue.Queue()
    _SENTINEL = object()

    async def _runner():
        candidates = _candidate_models(chosen_model)
        try:
            q.put({"type": "status", "message": "Thinking…"})
            for idx, cand in enumerate(candidates):
                deps.tools_used.clear()
                deps.mutated = False
                final_output = ""
                emitted_output = False
                run_model, cleanup = _make_model(cand, timeout=40.0, return_cleanup=True)
                try:
                    async with agent.run_stream_events(
                        message,
                        message_history=history,
                        deps=deps,
                        instructions=instructions,
                        model=run_model,
                        model_settings={"max_tokens": 2048},
                    ) as stream:
                        async for event in stream:
                            if isinstance(event, FunctionToolCallEvent):
                                tool_name = getattr(event.part, "tool_name", "tool")
                                q.put({
                                    "type": "tool",
                                    "name": tool_name,
                                    "message": f"Using {tool_name}…",
                                })
                            elif isinstance(event, PartStartEvent):
                                if isinstance(event.part, TextPart) and event.part.content:
                                    emitted_output = True
                                    q.put({"type": "delta", "text": event.part.content})
                            elif isinstance(event, PartDeltaEvent):
                                if isinstance(event.delta, TextPartDelta) and event.delta.content_delta:
                                    emitted_output = True
                                    q.put({"type": "delta", "text": event.delta.content_delta})
                            elif isinstance(event, AgentRunResultEvent):
                                final_output = str(event.result.output or "")
                                _set_user_history(mcp_server, user_id, event.result.all_messages())

                    q.put({
                        "type": "done",
                        "reply": final_output,
                        "mutated": deps.mutated,
                        "tools_used": deps.tools_used,
                        "model": cand,
                    })
                    return
                except Exception as exc:
                    if not emitted_output and idx + 1 < len(candidates) and _is_transient_model_error(exc):
                        next_cand = candidates[idx + 1]
                        q.put({"type": "status", "message": f"Model busy, switching to {next_cand}…"})
                        continue
                    raise
                finally:
                    await cleanup()
        except Exception as exc:
            q.put({"type": "error", "error": str(exc)})
        finally:
            q.put(_SENTINEL)

    def _thread_target():
        asyncio.run(_runner())

    thread = threading.Thread(target=_thread_target, daemon=True)
    thread.start()

    while True:
        item = q.get()
        if item is _SENTINEL:
            break
        yield item


def reset_agent():
    """Drop all cached agents and per-user conversation histories."""
    with _cache_lock:
        _agent_cache.clear()
        _user_histories.clear()


# ─────────────────────────────────────────────────────────
#  CLI
# ─────────────────────────────────────────────────────────

def main() -> None:
    from database_controller import DatabaseController
    from mcp_server import MTrackerMCPServer

    db = DatabaseController(
        {
            "host": os.getenv("host"),
            "user": os.getenv("user"),
            "password": os.getenv("password"),
            "database": os.getenv("database"),
        }
    )
    mcp_server = MTrackerMCPServer(db)
    user_id = os.getenv("CLI_USER_ID", "cli")

    print(f"\n MTracker Agent  |  model: {MODEL_ID}")
    print("─" * 50)
    print("Type 'quit' or 'exit' to stop.\n")

    while True:
        try:
            user_input = input("You > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not user_input:
            continue
        if user_input.lower() in ("quit", "exit"):
            break

        reply = get_response(user_input, user_id=user_id, mcp_server=mcp_server, db=db)
        print(f"Agent > {reply}\n")


if __name__ == "__main__":
    main()
