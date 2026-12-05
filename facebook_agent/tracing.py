"""Optional tracing of the agent runs with Langfuse (https://langfuse.com).

Without LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY, nothing changes: the decorated functions are called
directly, the langfuse package is not even imported and nothing is sent. With both keys, each request of
the agent becomes one trace:

    agent_run (agent)        Agent.handle: the request and the final answer
    ├── llm (generation)     LLMClient.chat: messages, text or tool calls, model, tokens
    ├── list_posts (tool)    Agent._run_tool: arguments and the result sent to the LLM
    └── llm (generation)     ... until the final answer

A tool runs after the generation that asked for it has ended, so both are children of agent_run, in order.

LANGFUSE_MASK_CONTENT (default 1) keeps the texts out of Langfuse: the request, the messages, the answers,
the arguments and the results are replaced by their size; the model, the tokens, the tool names, the
statuses and the durations are still sent. With 0 the texts are sent (token-like strings masked anyway).
The tokens of the session never reach a trace: the executor injects them, they are never in the messages,
the arguments or the results sent to the LLM. The full results of the tools (leads in clear) are never
sent either: only the content the LLM receives, where the leads are already masked.

A tracing failure never stops the agent: the function is then run without tracing.
"""
import functools
import json
import os
import sys
from typing import Any, Callable

from facebook_agent import config  # noqa: F401  (charge le .env dans l'environnement)
from facebook_agent.agent import policy
from facebook_agent.masking import mask_all

DEFAULT_HOST = "https://cloud.langfuse.com"
MASKED = "[masqué : {chars} caractères]"
KEPT_KEYS = ("role",)  # rôle d'un message (system, user, assistant, tool) : jamais un contenu
FALSE_VALUES = ("0", "false", "non", "no", "off")

_state: dict[str, Any] = {"client": None, "settings": None}


def langfuse_settings() -> dict | None:
    """Langfuse settings read from the environment (.env), or None when tracing is off.

    Returns:
        {"public_key", "secret_key", "base_url"} when both keys are set (LANGFUSE_HOST, default
        https://cloud.langfuse.com), else None.
    """
    public_key = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    secret_key = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    if not public_key or not secret_key:
        return None
    base_url = os.getenv("LANGFUSE_HOST", "").strip() or DEFAULT_HOST
    return {"public_key": public_key, "secret_key": secret_key, "base_url": base_url}


def mask_content() -> bool:
    """Whether the texts are kept out of Langfuse (LANGFUSE_MASK_CONTENT, default 1).

    Returns:
        False only for 0, false, non, no or off.
    """
    return os.getenv("LANGFUSE_MASK_CONTENT", "1").strip().lower() not in FALSE_VALUES


def _mask_secrets(*, data: Any, **_: Any) -> Any:
    """Mask function given to Langfuse: token-like strings and URL tokens replaced, whatever the setting."""
    return mask_all(data)


def _new_client(public_key: str, secret_key: str, base_url: str):
    """Create the Langfuse client (the only place where the langfuse package is imported)."""
    from langfuse import Langfuse
    return Langfuse(public_key=public_key, secret_key=secret_key, base_url=base_url, mask=_mask_secrets)


def get_client():
    """Langfuse client of the process, created at the first traced call; None when tracing is off.

    Returns:
        The client, or None without keys (or when it cannot be created: the agent then runs untraced).
    """
    settings = langfuse_settings()
    if settings is None:
        return None
    if _state["settings"] != settings:
        _state["settings"] = settings
        try:
            _state["client"] = _new_client(**settings)
        except Exception as exc:  # paquet absent, réglage refusé : l'agent continue sans suivi
            _state["client"] = None
            print(f"Suivi Langfuse désactivé ({type(exc).__name__}).", file=sys.stderr)
    return _state["client"]


def reset() -> None:
    """Forget the client (tests, or after a change of the LANGFUSE_* variables)."""
    _state.update(client=None, settings=None)


def _redact(value: Any) -> Any:
    """Copy of a value where every text is replaced by its size (the keys and the message roles are kept)."""
    if isinstance(value, dict):
        return {key: item if key in KEPT_KEYS else _redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return MASKED.format(chars=len(value))
    return value


def _fields(extract: Callable[..., dict] | None, *args: Any) -> dict:
    """Fields of an observation from its extractor; input and output redacted with LANGFUSE_MASK_CONTENT."""
    fields = dict(extract(*args)) if extract else {}
    if mask_content():
        for key in ("input", "output"):
            if key in fields:
                fields[key] = _redact(fields[key])
    return fields


def _quiet(action: Callable[[], Any]) -> Any:
    """Run a tracing step; a failure is ignored (None), never raised into the agent."""
    try:
        return action()
    except Exception:
        return None


def observe(name: str | Callable[[tuple, dict], str], as_type: str = "span",
            start: Callable[[tuple, dict], dict] | None = None,
            end: Callable[[Any, tuple, dict], dict] | None = None) -> Callable:
    """Decorator that records each call of a function as a Langfuse observation (nothing without keys).

    Args:
        name: Name of the observation, or a function (args, kwargs) -> name.
        as_type: Langfuse type: "agent", "generation", "tool", "span"...
        start: (args, kwargs) -> fields given when the call starts (input, metadata, model...).
        end: (result, args, kwargs) -> fields given when it ends (output, metadata, usage_details...).

    Returns:
        The decorator. The function keeps its behaviour, its result and its exceptions; an exception is
        recorded with the level ERROR and raised again.
    """
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            client = get_client()
            if client is None:
                return func(*args, **kwargs)
            manager = _quiet(lambda: client.start_as_current_observation(
                name=name(args, kwargs) if callable(name) else name, as_type=as_type,
                **_fields(start, args, kwargs)))
            observation = _quiet(manager.__enter__) if manager is not None else None
            if observation is None:
                return func(*args, **kwargs)
            try:
                result = func(*args, **kwargs)
            except BaseException as exc:  # y compris Ctrl+C : noté, puis relancé tel quel
                _quiet(lambda: observation.update(level="ERROR", status_message=type(exc).__name__))
                _quiet(lambda: manager.__exit__(None, None, None))
                raise
            _quiet(lambda: observation.update(**_fields(end, result, args, kwargs)))
            _quiet(lambda: manager.__exit__(None, None, None))
            return result
        return wrapper
    return decorator


# --- Champs des trois observations de l'agent -----------------------------------------------------

def _arg(args: tuple, kwargs: dict, index: int, key: str, default: Any = None) -> Any:
    """Argument of a call, given by position or by name."""
    return args[index] if len(args) > index else kwargs.get(key, default)


def _json_or_text(text: Any) -> Any:
    """A JSON text decoded (arguments, tool result), or the value as it is."""
    try:
        return json.loads(text) if isinstance(text, str) else text
    except json.JSONDecodeError:
        return text


def run_start(args: tuple, kwargs: dict) -> dict:
    """agent_run (Agent.handle) when it starts: the request typed by the user.

    Args:
        args: Positional arguments of Agent.handle (the agent, then the request).
        kwargs: Its named arguments.

    Returns:
        input (the request) and metadata (dry-run, models).
    """
    agent = args[0]
    return {"input": {"request": _arg(args, kwargs, 1, "user_text")},
            "metadata": {"dry_run": agent.dry_run, "model": agent.model, "router_model": agent.router_model}}


def run_end(answer: str, args: tuple, kwargs: dict) -> dict:
    """agent_run when it ends: the final answer, the domains and the tools of the request.

    Args:
        answer: Answer returned by Agent.handle.
        args: Positional arguments of the call (the agent first).
        kwargs: Its named arguments.

    Returns:
        output (the answer) and metadata (domains, tools, writes, declined actions, tokens of the session).
    """
    agent = args[0]
    return {"output": {"answer": answer},
            "metadata": {"domains": list(getattr(agent, "request_domains", []) or []),
                         "tools": list(getattr(agent, "request_tools", []) or []),
                         "writes": len(getattr(agent, "request_actions", []) or []),
                         "declined": list(getattr(agent, "request_declined", []) or []),
                         "session_tokens": agent.session_tokens}}


def llm_start(args: tuple, kwargs: dict) -> dict:
    """llm (LLMClient.chat) when it starts: the messages, the model, its parameters and the tools offered.

    Args:
        args: Positional arguments of LLMClient.chat (the client, messages, tools, tool_choice, model).
        kwargs: Its named arguments.

    Returns:
        input (the messages), model, model_parameters and metadata (tool names, tool_choice).
    """
    client = args[0]
    tools = _arg(args, kwargs, 2, "tools") or []
    choice = _arg(args, kwargs, 3, "tool_choice", "auto")
    return {"input": _arg(args, kwargs, 1, "messages"),
            "model": _arg(args, kwargs, 4, "model") or client.settings.model,
            "model_parameters": {"reasoning_effort": client.settings.reasoning_effort,
                                 "max_completion_tokens": client.settings.max_completion_tokens},
            "metadata": {"tools_offered": [tool["function"]["name"] for tool in tools],
                         "tool_choice": choice if isinstance(choice, str) else f"tool:{choice['function']['name']}"}}


def llm_end(reply: Any, args: tuple, kwargs: dict) -> dict:
    """llm when it ends: the text or the tool calls, the tokens used and the finish reason.

    Args:
        reply: LLMReply returned by LLMClient.chat.
        args: Positional arguments of the call.
        kwargs: Its named arguments.

    Returns:
        output (text and tool calls), model, usage_details and metadata (finish reason, tool names).
    """
    usage = {"input": reply.prompt_tokens, "output": reply.completion_tokens, "total": reply.total_tokens,
             "reasoning": reply.reasoning_tokens}
    return {"output": {"content": reply.content,
                       "tool_calls": [{"name": call.name, "arguments": _json_or_text(call.arguments)}
                                      for call in reply.tool_calls]},
            "model": reply.model,
            "usage_details": {key: value for key, value in usage.items() if isinstance(value, int)},
            "metadata": {"finish_reason": reply.finish_reason, "tool_calls": [call.name for call in reply.tool_calls]}}


def tool_name(args: tuple, kwargs: dict) -> str:
    """Name of a tool observation: the operation called (list_posts, delete_post...).

    Args:
        args: Positional arguments of Agent._run_tool (the agent, the tool name, its arguments...).
        kwargs: Its named arguments.

    Returns:
        The tool name.
    """
    return str(_arg(args, kwargs, 1, "name"))


def tool_start(args: tuple, kwargs: dict) -> dict:
    """Tool (Agent._run_tool) when it starts: the arguments chosen by the LLM (never a token).

    Args:
        args: Positional arguments of Agent._run_tool.
        kwargs: Its named arguments.

    Returns:
        input (the arguments) and metadata (tool name, whether it writes).
    """
    name = tool_name(args, kwargs)
    return {"input": {"arguments": _json_or_text(_arg(args, kwargs, 2, "raw_arguments"))},
            "metadata": {"tool": name, "write": policy.needs_confirmation(name)}}


def tool_end(content: str, args: tuple, kwargs: dict) -> dict:
    """Tool when it ends: the result sent to the LLM (leads already masked) and its status.

    Args:
        content: Content returned by Agent._run_tool (the JSON sent to the LLM).
        args: Positional arguments of the call.
        kwargs: Its named arguments.

    Returns:
        output (the result) and metadata (tool name, status).
    """
    result = _json_or_text(content)
    status = result.get("status") if isinstance(result, dict) else None
    return {"output": result, "metadata": {"tool": tool_name(args, kwargs), "status": status}}
