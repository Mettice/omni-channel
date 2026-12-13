"""
Handing a customer to a person (design 5).

The model can escalate by itself; this is the safety net under it, in code so it
can be tested and can't be talked out of it:

- before_reply: the customer asks for a person -> ask once for an email or phone
  number, then open a ticket. The LLM is not called.
- after_reply:  the bot couldn't answer twice in a row -> ask for a contact.
- before_voice_reply: the same for calls. It asks for a phone number, because emails are
  hard to hear, and reads it back, because digits are easy to mishear.
- open_ticket:  runs escalate_to_human and tells the customer what really happened.

Where the customer is in this is read from the recent messages: no extra state.

contact_error checks the contact detail on every escalation, the model's too.
Customers are anonymous, so a ticket without a real email or phone number is one
nobody can act on, and one with an invented address is worse.
"""
import re
from datetime import timedelta
from typing import NamedTuple, Optional

try:
    from .config import logger
    from .kb.prompting import OFFER_PERSON, is_dont_know
except ImportError:  # flat import mode (python retell/server.py)
    from config import logger
    from kb.prompting import OFFER_PERSON, is_dont_know

ASK_CONTACT = "What's the best email or phone number to reach you?"
ASK_REPLY = f"Of course. {ASK_CONTACT}"
SECOND_MISS_REPLY = f"I don't know that one either. Let me get a person to help. {ASK_CONTACT}"
VOICE_ASK = "what's the best phone number to reach you?"
VOICE_ASK_REPLY = f"Sure, {VOICE_ASK}"
VOICE_SECOND_MISS = f"If so, {VOICE_ASK}"  # said right after the offer, which was already streamed
COOLDOWN = timedelta(hours=2)  # one ticket per customer in this time

# Asking for a person, not merely complaining: the knowledge base explains how to file a complaint
_PERSON = re.compile(
    r"\b(?:(?:a|an actual|another) (?:real |live |actual )?(?:human|person)|real person|human agent|"
    r"(?:a|the|your) (?:manager|supervisor)|someone (?:senior|in charge|real)|"
    r"(?:speak|talk) (?:to|with) (?:someone|somebody|an? agent)|escalate)\b", re.IGNORECASE)
_YES = re.compile(r"\W*(?:(?:yes|yeah|yep|sure|ok|okay|please|please do|go ahead|thanks|thank you)\W*)+", re.IGNORECASE)
# Stricter than _PHONE below: this one searches free text, where dates and container numbers look similar
_PHONE_IN_TEXT = re.compile(r"(?<![\w-])\+?\(?\d(?:[\s().\-/]{0,2}\d){7,14}(?![\w-])")
_DATE = re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}")

_EMAIL = re.compile(r"[^\s@,;:<>()]+@[^\s@,;:<>()]+\.[a-z]{2,}", re.IGNORECASE)
_PHONE = re.compile(r"\+?\d(?:[\s().\-/]{0,2}\d){6,14}")  # 7 to 15 digits, usual separators


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def contact_error(contact: str, customer_words: Optional[list[str]]) -> Optional[str]:
    """
    Why this contact can't be used, or None if it can. "" = the customer gave none.

    customer_words: the customer's own messages; the contact must be in one of them.
    None skips that check, for voice: "ana at example dot com" never matches word for word.
    """
    contact = contact.strip()
    if not contact:
        return None
    is_email = bool(_EMAIL.fullmatch(contact))
    if not is_email and not _PHONE.fullmatch(contact):
        return "contact must be an email address or phone number, or empty if the customer gave none"
    if customer_words is None:
        return None
    for text in customer_words:
        if is_email:
            found = [m.rstrip(".").lower() for m in _EMAIL.findall(text)]
            if contact.lower() in found:
                return None
        # Country code or leading 0 may be added or dropped, so compare the last 9 digits
        elif any(_digits(m)[-9:] == _digits(contact)[-9:] for m in _PHONE.findall(text)):
            return None
    return "The customer did not write that contact. Ask them for an email or phone number; never guess one."


class Handoff(NamedTuple):
    action: str        # "ask_contact", "open_ticket", or "read_back" (voice only)
    reason: str        # a reason escalate_to_human accepts
    contact: str = ""


def _find_email(text: str) -> str:
    match = _EMAIL.search(text)
    return match.group() if match else ""


def _find_contact(text: str) -> str:
    phones = [m.strip() for m in _PHONE_IN_TEXT.findall(text) if not _DATE.fullmatch(m.strip())]
    return _find_email(text) or (phones[0] if phones else "")


def _said(history: list[dict], role: str) -> list[str]:
    return [m["content"] for m in history if m["role"] == role]


def _for_quote(text: str) -> bool:
    """The model asking for a quote's contact, or to confirm a quote: the answer must not open a ticket."""
    return bool(re.search(r"\bquot(?:e|ation)\b", text, re.IGNORECASE)) and VOICE_ASK not in text


def before_reply(history: list[dict], message: str) -> Optional[Handoff]:
    """What to do instead of calling the LLM, or None for a normal reply."""
    agent = _said(history, "assistant")
    last = agent[-1] if agent else ""
    asks = [text for text in agent if ASK_CONTACT in text and not _for_quote(text)]
    if last in asks:
        contact = _find_contact(message)
        if contact:
            return Handoff("open_ticket", "cannot_answer" if is_dont_know(last) else "customer_request", contact)
    if not _PERSON.search(message) and not (OFFER_PERSON in last and _YES.fullmatch(message)):
        return None  # includes a customer who ignored our question and asked something else
    # An earlier email can be reused; an earlier number may be an order or a quantity, so only this message's
    earlier = [e for e in map(_find_email, _said(history, "user")) if e]
    contact = _find_contact(message) or (earlier[-1] if earlier else "")
    if contact or asks:
        return Handoff("open_ticket", "customer_request", contact)
    return Handoff("ask_contact", "customer_request")


def after_reply(history: list[dict], reply: str) -> Optional[Handoff]:
    """Second miss in a row: ask for a contact. Never opens a ticket: the customer hasn't asked for one."""
    agent = _said(history, "assistant")
    if not is_dont_know(reply) or not agent or not is_dont_know(agent[-1]):
        return None
    if any(ASK_CONTACT in text or _VOICE_ASKED.search(text) for text in agent):
        return None  # already asked, and they chose to carry on
    return Handoff("ask_contact", "cannot_answer")


# --- Voice ---

# Matched loosely: a transcript can change punctuation, or stop where the caller interrupted
_VOICE_ASKED = re.compile(r"best phone number", re.IGNORECASE)
_RIGHT = re.compile(r"\W*(?:yes|yeah|yep|correct|right|that's (?:right|correct|it)|that is (?:right|correct))\b", re.IGNORECASE)
_WRONG = re.compile(r"\W*(?:no|nope|wrong|not (?:right|quite|correct)|that's (?:wrong|not))\b", re.IGNORECASE)
_DIGIT_WORDS = {w: str(i) for i, w in enumerate("zero one two three four five six seven eight nine".split())} | {"oh": "0"}
_ONE_DIGIT = rf"(\d|{'|'.join(_DIGIT_WORDS)})\b"


def voice_turns(transcript: list[dict]) -> tuple[list[dict], str]:
    """
    Retell transcript -> (history, what the caller has said since the agent last spoke).
    The transcript is used, not our saved history, because Retell can discard a reply:
    a question the caller never heard must not count as asked.
    """
    turns: list[dict] = []
    for utterance in transcript:
        role = "user" if utterance.get("role") == "user" else "assistant"
        text = (utterance.get("content") or "").replace("\u2019", "'").strip()
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] = f"{turns[-1]['content']} {text}".strip()
        else:
            turns.append({"role": role, "content": text})
    if turns and turns[-1]["role"] == "user":
        return turns[:-1], turns[-1]["content"]
    return turns, ""


def _spoken_digits(text: str) -> str:
    """"double six, oh nine" -> "66  0 9". Speech-to-text may write digits or words."""
    text = text.lower().replace(",", " ").replace("plus ", "+")
    for word, times in (("double", 2), ("triple", 3)):
        text = re.sub(rf"\b{word} {_ONE_DIGIT}", lambda m: " ".join([m[1]] * times), text)
    text = re.sub(rf"\b{_ONE_DIGIT}", lambda m: _DIGIT_WORDS.get(m[1], m[1]), text)
    return re.sub(r"\s+", " ", text)


def spoken_number(text: str) -> str:
    """The phone number in what was said, as digits (with + if given), or ""."""
    match = _PHONE_IN_TEXT.search(_spoken_digits(text))
    if not match or _DATE.fullmatch(match.group().strip()):
        return ""
    return ("+" if match.group().startswith("+") else "") + _digits(match.group())


def read_back(number: str) -> str:
    digits = _digits(number)
    groups = [" ".join(digits[i:i + 3]) for i in range(0, len(digits), 3)]
    return f"I have {', '.join(groups)}. Is that right?"


def before_voice_reply(history: list[dict], message: str, known_words: list[str] = ()) -> Optional[Handoff]:
    """before_reply for a call. known_words: the customer's saved messages, for an email typed in chat."""
    if not message:
        return None
    agent, caller = _said(history, "assistant"), _said(history, "user")
    last = agent[-1] if agent else ""
    asks = [text for text in agent if _VOICE_ASKED.search(text) and not _for_quote(text)]
    reason = "cannot_answer" if asks and is_dont_know(asks[-1]) else "customer_request"
    asked_enough = len(asks) >= 2
    number = spoken_number(message)

    given = spoken_number(caller[-1]) if caller else ""
    if asks and given and not _for_quote(last):  # the caller gave a number, and then the agent said `last`
        heard_it_all = _digits(given) in _digits(_spoken_digits(last))
        if (heard_it_all or read_back(given).startswith(last)) and number in ("", given):
            if _WRONG.match(message):
                return Handoff("open_ticket", reason) if asked_enough else Handoff("ask_contact", reason)
            if _RIGHT.match(message) or number:
                return Handoff("open_ticket" if heard_it_all else "read_back", reason, given)
        elif heard_it_all and number:
            return Handoff("read_back", reason, number)
    if last in asks:
        if number:
            return Handoff("read_back", reason, number)
        if _YES.fullmatch(message):  # "yes" to the offer, but no number yet
            return Handoff("open_ticket", reason) if asked_enough else Handoff("ask_contact", reason)
    if not _PERSON.search(message) and not ("connect you to a person" in last and _YES.fullmatch(message)):
        return None
    if number:
        return Handoff("read_back", "customer_request", number)
    emails = [e for e in map(_find_email, known_words) if e]
    if emails or asks:
        return Handoff("open_ticket", "customer_request", emails[-1] if emails else "")
    return Handoff("ask_contact", "customer_request")


def _only_contact_talk(text: str) -> bool:
    """True for "it's 699 123 456", "yes please", "no, that's wrong": no use in a ticket summary."""
    rest = _EMAIL.sub(" ", _spoken_digits(text))
    rest, numbers = _PHONE_IN_TEXT.subn(" ", rest)
    words = len(re.findall(r"[a-z']+", rest))
    if numbers or _EMAIL.search(text):
        return words <= 3
    return bool(_YES.fullmatch(text)) or (words <= 3 and bool(_RIGHT.match(text) or _WRONG.match(text)))


async def open_ticket(runner, customer_id: str, handoff: Handoff,
                      words: Optional[list[str]] = None) -> tuple[str, bool]:
    """
    Escalate through the ActionRunner. Returns (what to tell the customer, whether a ticket exists).
    words: the customer's messages for the summary; by default the ones the runner checks contacts against.
    """
    words = [w for w in words or runner.customer_words or [] if w]
    words = [w for w in words if not _only_contact_talk(w)] or words
    args = {"reason": handoff.reason, "contact": handoff.contact,
            "summary": "Last messages: " + " / ".join(w[:150] for w in words[-3:])}
    try:
        recent = await runner.recent_done("escalate_to_human", customer_id, COOLDOWN)
        # A ticket without a contact doesn't stop a second one that has it
        if recent and (recent["args"].get("contact") or not handoff.contact):
            ref = (recent.get("result") or {}).get("ticket_ref")
            return f"Our team already has your request{f', reference {ref}' if ref else ''}.", True
        result = await runner.run("escalate_to_human", args, customer_id, "")
    except Exception as e:
        logger.error(f"Handoff failed before a ticket was sent: {type(e).__name__}")
        result = {"error": "not sent"}
    if "error" not in result:
        ref = result.get("ticket_ref")
        reply = "Thanks, I've passed this to our team." + (f" Your reference is {ref}." if ref else "")
        if not handoff.contact:
            reply += " We have no contact details for you, so please keep that reference."
        return reply, True
    if result.get("reference"):
        return (f"I couldn't confirm that your request reached our team. If you don't hear from us, "
                f"please contact us and quote {result['reference']}."), False
    return "Sorry, I couldn't reach our team just now. Please try again in a few minutes.", False
