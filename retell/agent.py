"""
The tool loop (design 4, step 2), as a LangGraph graph (design 6, step 1).

    START -> model -> tool calls? -> tools (check + run each) -> model -> ...
                   -> an answer?  -> END

Stops when the model answers with text, or after MAX_TOOL_ROUNDS rounds, when
the model is asked once more with tool_choice "none" so it must answer with
what it has. Every tool call gets exactly one result message (OpenAI rejects
the next request otherwise), including refused and failed ones.

The customer and domain come from the server (the session), never from the
model. The model can only use the tools it was offered. That is why they are in
AgentContext (given for one run) and not in AgentState (what the steps change).
"""
import hashlib
import json
import operator
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

try:
    from .config import logger
    from .tools.registry import Tool, ToolArgsError, parse_tool_call
except ImportError:
    from config import logger
    from tools.registry import Tool, ToolArgsError, parse_tool_call

MAX_TOOL_ROUNDS = 3       # bounds latency and cost per customer message
MAX_CALLS_PER_ROUND = 5   # the model may ask for several tools at once; cap it


@dataclass
class AgentReply:
    text: str
    tools_used: list = field(default_factory=list)  # [{"name", "ok"}], for the response and logs
    waiting: bool = False  # a tool needs the customer's yes before it runs


class AgentState(TypedDict):
    """What the steps read and change. `operator.add` = a node's list is appended, not a replacement."""
    messages: Annotated[list, operator.add]
    tools_used: Annotated[list, operator.add]
    rounds: int  # tool rounds finished


@dataclass
class AgentContext:
    """Fixed for one run, and set by the server."""
    tools: list[Tool]
    complete: Callable
    backend: Any
    customer_id: str
    domain: str
    max_rounds: int


async def _model(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    ctx = runtime.context
    choice = "auto" if state["rounds"] < ctx.max_rounds else "none"  # out of rounds: answer now, no more tools
    msg = await ctx.complete(state["messages"], [t.openai_schema() for t in ctx.tools], choice)
    reply = {"role": "assistant", "content": msg.get("content")}
    if msg.get("tool_calls"):
        reply["tool_calls"] = msg["tool_calls"]
    return {"messages": [reply]}


def _after_model(state: AgentState, runtime: Runtime[AgentContext]) -> str:
    wants_tools = "tool_calls" in state["messages"][-1]
    return "tools" if wants_tools and state["rounds"] < runtime.context.max_rounds else END


async def _tools(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    ctx = runtime.context
    offered = {t.name for t in ctx.tools}
    results, used = [], []
    for i, call in enumerate(state["messages"][-1]["tool_calls"]):
        name = str(call.get("function", {}).get("name", ""))[:40]
        if i >= MAX_CALLS_PER_ROUND:
            result, ok = {"error": "Too many tool calls at once. Ask for fewer."}, False
        elif name not in offered:
            result, ok = {"error": f"Unknown tool: {name}"}, False
        else:
            result, ok = await _execute(name, call["function"].get("arguments"), ctx.domain, ctx.backend,
                                        ctx.customer_id)
        used.append({"name": name, "ok": ok})
        results.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": json.dumps(result)})
    return {"messages": results, "tools_used": used, "rounds": state["rounds"] + 1}


# Built once and shared: each run gets its own state and context
AGENT_GRAPH = (
    StateGraph(AgentState, context_schema=AgentContext)
    .add_node("model", _model)
    .add_node("tools", _tools)
    .add_edge(START, "model")
    .add_conditional_edges("model", _after_model, ["tools", END])
    .add_edge("tools", "model")
    .compile(checkpointer=False)  # never save messages, even if the graph that calls this one saves its state
)


async def run_turn(messages: list, tools: list[Tool], complete, backend,
                   customer_id: str, domain: str, max_rounds: int = MAX_TOOL_ROUNDS) -> AgentReply:
    """
    complete(messages, tools, tool_choice) -> assistant message dict (llm.chat_completion).
    backend.run(tool, args, customer_id, idempotency_key) -> result dict.
    """
    state = await AGENT_GRAPH.ainvoke(
        {"messages": messages, "tools_used": [], "rounds": 0},
        context=AgentContext(tools, complete, backend, customer_id, domain, max_rounds),
        # Backstop only: `rounds` ends the loop first. LangGraph's own default is about 10,000 steps
        config={"recursion_limit": 2 * max_rounds + 2},
    )
    statuses = [json.loads(m["content"]).get("status") for m in state["messages"] if m["role"] == "tool"]
    waiting = bool({"needs_confirmation", "waiting_for_customer"} & set(statuses))
    return AgentReply(state["messages"][-1]["content"] or "", state["tools_used"], waiting)


def idempotency_key(customer_id: str, tool: str, args: dict) -> str:
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"))
    return f"{customer_id}:{tool}:{hashlib.sha256(canonical.encode()).hexdigest()[:16]}"


async def _execute(name: str, arguments, domain: str, backend, customer_id: str):
    try:
        tool, args = parse_tool_call(name, arguments or "{}", domain)
    except ToolArgsError as e:
        return {"error": str(e)}, False  # nothing ran; the model can fix its arguments
    try:
        result = await backend.run(tool.name, args, customer_id, idempotency_key(customer_id, tool.name, args))
    except Exception as e:
        # Internals go to the log, not to the model (and so not to the customer)
        logger.error(f"Tool {tool.name} failed: {e}", exc_info=True)
        return {"error": "The tool is not working right now. Tell the customer, and do not guess the answer."}, False
    return result, "error" not in result
