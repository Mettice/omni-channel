"""
One chat turn as a LangGraph graph (design 6, step 2).

    START -> route -> wants a person, or gave a contact -> handoff -> END
                   -> anything else -> retrieve -> agent -> check_reply -> END

The graph decides what runs next. It is not the safety guard: confirmation and
run-once stay in ActionRunner and its database table, because a graph can't
stop two requests from racing.

ChatState is what the steps fill in. ChatContext is what the server fixes for
this one message: who the customer is, what they may use, and the functions
that reach the outside world (so tests can pass fakes).
"""
from dataclasses import dataclass
from typing import Any, Callable, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

try:
    from .agent import run_turn
    from .handoff import ASK_REPLY, SECOND_MISS_REPLY, Handoff, after_reply, before_reply, open_ticket
    from .kb.prompting import build_kb_instructions
except ImportError:  # flat import mode (python retell/server.py)
    from agent import run_turn
    from handoff import ASK_REPLY, SECOND_MISS_REPLY, Handoff, after_reply, before_reply, open_ticket
    from kb.prompting import build_kb_instructions


class ChatState(TypedDict, total=False):
    history: list                # earlier messages, without the current one
    message: str
    handoff: Optional[Handoff]
    passages: Optional[list]     # None = knowledge base off
    response: str
    tools_used: Optional[list]   # None = tools off


@dataclass
class ChatContext:
    customer_id: str
    domain: str
    system_prompt: str
    tools: list
    can_escalate: bool
    runner: Any                   # runs tools; None when there are none
    complete: Callable            # model call that can ask for tools
    plain: Callable               # model call without tools
    retrieve: Optional[Callable]  # knowledge base search; None = off


async def _route(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    # Design 5: asking for a person, or giving the contact we asked for, doesn't need the LLM
    can_escalate = runtime.context.can_escalate
    return {"handoff": before_reply(state["history"], state["message"]) if can_escalate else None}


def _after_route(state: ChatState) -> str:
    return "handoff" if state["handoff"] else "retrieve"


async def _handoff(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    if state["handoff"].action != "open_ticket":
        return {"response": ASK_REPLY, "tools_used": []}
    response, ok = await open_ticket(runtime.context.runner, runtime.context.customer_id, state["handoff"])
    return {"response": response, "tools_used": [{"name": "escalate_to_human", "ok": ok}]}


async def _retrieve(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    search = runtime.context.retrieve
    return {"passages": await search(state["message"], state["history"]) if search else None}


async def _agent(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    ctx = runtime.context
    prompt = ctx.system_prompt
    if state["passages"] is not None:
        prompt += "\n\n" + build_kb_instructions(
            state["passages"], tools_available=bool(ctx.tools), can_escalate=ctx.can_escalate)
    messages = [{"role": "system", "content": prompt}, *state["history"],
                {"role": "user", "content": state["message"]}]
    if not ctx.tools:
        return {"response": await ctx.plain(messages), "tools_used": None}
    # Called here, not added as a node: a subgraph hands back its whole message list, and
    # appending that to ours would repeat the conversation. We only want its answer.
    reply = await run_turn(messages, ctx.tools, ctx.complete, ctx.runner,
                           customer_id=ctx.customer_id, domain=ctx.domain)
    return {"response": reply.text, "tools_used": reply.tools_used}


async def _check_reply(state: ChatState, runtime: Runtime[ChatContext]) -> dict:
    second_miss = runtime.context.can_escalate and after_reply(state["history"], state["response"])
    return {"response": SECOND_MISS_REPLY if second_miss else state["response"]}


CHAT_GRAPH = (
    StateGraph(ChatState, context_schema=ChatContext)
    .add_node("route", _route)
    .add_node("handoff", _handoff)
    .add_node("retrieve", _retrieve)
    .add_node("agent", _agent)
    .add_node("check_reply", _check_reply)
    .add_edge(START, "route")
    .add_conditional_edges("route", _after_route, ["handoff", "retrieve"])
    .add_edge("handoff", END)
    .add_edge("retrieve", "agent")
    .add_edge("agent", "check_reply")
    .add_edge("check_reply", END)
    .compile()
)


async def run_chat_turn(history: list, message: str, context: ChatContext) -> ChatState:
    return await CHAT_GRAPH.ainvoke({"history": history, "message": message}, context=context)
