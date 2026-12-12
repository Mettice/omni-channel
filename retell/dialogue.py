"""
The parts of a call that don't need the model (design 6): silence, "say that again",
and "that's all, bye". Pure functions on what was said; graph.py decides what runs.

When in doubt, wants_to_end says no. A goodbye we miss costs a few seconds of silence,
and then the check-in ends the call. Hanging up on someone who wasn't finished is worse.

Phrases are English only. Messages come from handoff.voice_turns.
"""
import re

try:
    from .speech import SENTENCE_END, spoken
except ImportError:  # flat import mode (python retell/server.py)
    from speech import SENTENCE_END, spoken

CHECK_IN = "Are you still there?"
GOODBYE = "Thanks for calling. Goodbye."
VOICE_FILLER = "One moment, let me check that."


def _only(phrases: str) -> re.Pattern:
    """Matches a message made of these phrases and nothing else."""
    return re.compile(rf"\W*(?:(?:{phrases})\b\W*)+", re.IGNORECASE)


# --- Silence ---

_CHECK_IN_AT_END = re.compile(r"\s*are you still there\W*$", re.IGNORECASE)
_HERE = re.compile(r"\W*(?:(?:yes|yeah|yep|hello|hi|sorry)\W+)*(?:i'm|i am) (?:still )?(?:here|there)(?:\W+(?:sorry|yes))*\W*",
                   re.IGNORECASE)


def _last_agent_turn(history: list[dict]) -> str:
    return history[-1]["content"] if history and history[-1]["role"] == "assistant" else ""


def checked_in(history: list[dict]) -> bool:
    """True if "Are you still there?" was the last thing said."""
    return bool(_CHECK_IN_AT_END.search(_last_agent_turn(history)))


def only_says_here(message: str) -> bool:
    """"Yes, I'm here" answers the check-in, not the question we asked before it."""
    return bool(_HERE.fullmatch(message))


# --- "Say that again" ---

_REPEAT_CORE = (
    r"repeat(?: (?:that|it|yourself|what you (?:just )?said))?|say (?:that|it) (?:again|one more time|once more)|"
    r"one more time|come again|pardon(?: me)?|what did you (?:just )?say|what was that|"
    r"i (?:didn't|did not|couldn't|could not) (?:catch|hear) (?:that|you|it|what you said)|i can't hear you")
_REPEAT = _only(rf"{_REPEAT_CORE}|sorry|excuse me|please|(?:can|could|would) you|again|once more|for me")
_HAS_REPEAT = re.compile(rf"\b(?:{_REPEAT_CORE})\b", re.IGNORECASE)
_SORRY = re.compile(r"\W*sorry\W*", re.IGNORECASE)


def asks_to_repeat(message: str) -> bool:
    """Wants the same words again. "I don't understand" is not that: the model explains it differently."""
    return bool(_SORRY.fullmatch(message) or (_HAS_REPEAT.search(message) and _REPEAT.fullmatch(message)))


def _letters(text: str) -> str:
    """As spoken, because a reply that was cut off may be only partly back in its written form."""
    return re.sub(r"[^a-z0-9]", "", spoken(text).lower())


def last_heard(history: list[dict], last_reply: str) -> str:
    """
    The reply to say again. People often ask for a repeat by interrupting, so the transcript
    may hold only its start: then use last_reply, the full text we sent. If the caller never
    heard last_reply, use what they did hear. "" = nothing to repeat.
    """
    heard = _last_agent_turn(history)
    if not heard:
        return ""
    heard = _CHECK_IN_AT_END.sub("", heard).replace(VOICE_FILLER, "").strip()
    return last_reply if _letters(last_reply).startswith(_letters(heard)) else heard


def for_rules(history: list[dict]) -> list[dict]:
    """
    The conversation without check-ins and repeats, for the handoff rules: they look at the
    last question and answer, and "Are you still there?" or "pardon?" would hide them.
    """
    turns: list[dict] = []
    for turn in history:
        text = turn["content"]
        if turn["role"] == "assistant":
            text = _CHECK_IN_AT_END.sub("", text)
            if len(turns) >= 2 and turns[-1]["role"] == "user" and asks_to_repeat(turns[-1]["content"]):
                del turns[-2:]  # the reply, and "pardon?": this turn says it again
        turns.append({**turn, "content": text})
    return turns


# --- "That's all, bye" ---

_BYE = r"good ?bye|bye"
_DONE = (r"(?:that's|that is) (?:all(?! right)|everything)(?: i (?:need|needed|wanted))?|"
         r"that(?:'ll| will) be all|nothing else")
_NO = r"no|nope|nah|that's it|that is it|i'm (?:good|done|all set)|i am (?:good|done|all set)"
_AGREES = r"yes|yeah|yep|sure|ok|okay|please|great|perfect|thanks|thank you(?: (?:very|so) much)?"
_POLITE = r"right|alright|well|so|and|then|now|cheers|i think|that's fine|for now|for today|for your help|have a (?:nice|good|great) (?:day|one|evening|weekend)"
_CLOSING = _only(f"{_BYE}|{_DONE}|{_NO}|{_AGREES}|{_POLITE}")
_HAS_BYE, _HAS_DONE, _HAS_NO, _HAS_AGREES = (
    re.compile(rf"\b(?:{p})\b", re.IGNORECASE) for p in (_BYE, _DONE, _NO, _AGREES))
_ASKED_ANYTHING_ELSE = re.compile(
    r"(?:^|[.!?,]\s*)(?:is there )?anything else(?: (?:i|we) can (?:help|do)[^.?!]*)?\?$", re.IGNORECASE)


def wants_to_end(message: str, last_agent: str) -> bool:
    """
    True if the caller clearly finished. The same words mean different things after different
    questions: "no, that's all" to "Which products?" completes the list, not the call.
    """
    if not _CLOSING.fullmatch(message):
        return False  # any other word means there is something to answer
    bye, done, no = (bool(p.search(message)) for p in (_HAS_BYE, _HAS_DONE, _HAS_NO))
    last = _CHECK_IN_AT_END.sub("", last_agent).strip()
    if _ASKED_ANYTHING_ELSE.search(last):
        return bye or done or no
    if not last.endswith("?"):
        return bye or done
    if _HAS_AGREES.search(message) and not no:
        return False  # "yes, bye" to "Shall I send it?": hanging up would lose the request
    return bye or (done and "connect you to a person" in last)


# --- The open question ---

# Added to the prompt only when it applies, so the prompt itself stays short. The question is not
# quoted: it is already in the conversation, and model text doesn't belong in the system prompt.
OPEN_QUESTION_NOTE = (
    "Open question: the customer has not answered your last question yet. Answer their message first, then ask "
    "that question again once, in a few words. If their message already answers it, carry on instead.")

_NOT_OPEN = re.compile(r"anything else|\bhelp you\b|\b(?:can|may) i help\b|connect you to a person|still there", re.IGNORECASE)
_SIDE_QUESTION = re.compile(
    r"\W*(?:(?:and|but|ok|okay|so|sorry|wait|well|actually|first)\W+)*"
    r"(?:how|what|when|where|which|who|why|can|could|do|does|is|are|will)\b", re.IGNORECASE)


def open_question(reply: str) -> str:
    """The last question in our reply that needs an answer, or "". Polite ones don't."""
    questions = [s for s in SENTENCE_END.split(reply.strip()) if s.endswith("?")]
    return questions[-1] if questions and not _NOT_OPEN.search(questions[-1]) else ""


def is_side_question(message: str) -> bool:
    """Probably a question instead of an answer. Only a hint: the model sees the message and decides."""
    return message.rstrip().endswith("?") or bool(_SIDE_QUESTION.match(message))


def was_heard(question: str, history: list[dict]) -> bool:
    return _letters(question) in _letters(" ".join(m["content"] for m in history if m["role"] == "assistant"))
