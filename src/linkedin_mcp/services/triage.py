"""Explainable first-pass sorting. Only the reviewing human or host writes a reply."""

import re
from typing import Any

# Order matters. An opt-out or a vendor's demo offer is not a buying signal.
_RULES = (
    (
        "opt_out",
        r"\b(?:stop (?:contacting|calling|messaging|emailing|reaching out)|remove me|unsubscribe|"
        r"(?:do not|don't|please don't) (?:contact|call|message|email|reach out)|not interested|no thanks|no thank you|not a fit|take me off your list|^(?:please )?stop(?=[.!\s]*$))\b",
        "low",
        "Respect the decline. Do not follow up or add to outreach.",
    ),
    (
        "sensitive",
        r"\b(?:security incident|data breach|refund|complaint|escalate|unacceptable|disappointed)\b",
        "high",
        "Review the issue personally. Acknowledge it without sharing private details or making promises.",
    ),
    (
        "pitch",
        r"\b(?:we help|we offer|my services|our services|i help|we specialize|book a demo with us|"
        r"(?:would you like|can i give you) (?:a |an )?(?:quick |short )?(?:demo|tour) of (?:our|my)|"
        r"(?:show|give|offer) you (?:a |our )?(?:demo|free)|interested in (?:our|my)|"
        r"(?:you|your team) (?:be )?(?:open to|interested in) (?:a |an )?(?:quick |short )?(?:call|demo))\b",
        "low",
        "Check whether this is a vendor pitch. No follow-up required unless relevant.",
    ),
    (
        "commercial_request",
        r"\b(?:your (?:rates?|pricing|availability|fees?|services)|(?:send|share|give|provide) "
        r"(?:us |me )?(?:a |an |your )?(?:quote|proposal|estimate|pricing)|"
        r"how much (?:do|would|does|will)|hire you|looking (?:for|to hire) (?:a |an )?"
        r"(?:partner|agency|consultant|team)|need help (?:with|building)|ballpark (?:figures?|cost|price|estimate|range)|request for proposal|rfp)\b",
        "high",
        "Answer the ask first. Clarify one missing detail about scope or timeline before quoting.",
    ),
    (
        "meeting_request",
        r"\b(?:can we|could we|let's|i'd like to|when can we|are you available to) "
        r"(?:compare notes|meet|talk|chat|(?:have|book|schedule|set up|jump on|hop on) (?:a |an )?(?:quick )?(?:call|meeting|demo))\b",
        "high",
        "Confirm the objective and ask for a time zone or a couple of windows. Check availability first.",
    ),
    (
        "introduction",
        r"\b(?:introduce you|connect you with|refer you|make an introduction|good connection for you|partner with you)\b",
        "high",
        "Clarify the fit and ask permission before sharing anyone's details.",
    ),
    (
        "question",
        r"\?|^(?:how|what|why|where|when|which|could you|can you)\b",
        "normal",
        "Answer the specific question. Ask for missing context only if needed.",
    ),
    (
        "acknowledgment",
        r"^(?:thank you|thanks|great post|congrats|congratulations|love this|nice work)[.!\s]*$",
        "low",
        "A short acknowledgment is optional.",
    ),
)


def triage(
    text: str,
    *,
    direction: str,
    public: bool,
    group: bool = False,
    profile_management: bool = False,
) -> dict[str, Any]:
    """An intent is a review hint with quoted evidence, never a qualification decision."""
    value = " ".join(text.split()).replace("’", "'")
    intent, priority, evidence = "conversation", "normal", None
    action = "Read the context and decide whether a personal response would help."
    for label, pattern, rank, instruction in _RULES:
        # Community Management data is for managing a profile, not sales prospecting.
        if profile_management and label not in {
            "sensitive",
            "opt_out",
            "question",
            "acknowledgment",
        }:
            continue
        if match := re.search(pattern, value, re.IGNORECASE):
            intent, priority, evidence, action = label, rank, match.group(), instruction
            break

    if direction == "outbound":
        return {
            "intent": "outbound",
            "priority": "low",
            "evidence": None,
            "next_step": "You wrote the latest message. Check for any commitments you made.",
            "draft_recommended": False,
        }
    if not value:
        intent, action = "missing_text", "Inspect the original for attachments or context."
    draft = bool(value) and intent not in {"opt_out", "pitch", "acknowledgment", "sensitive"}
    if direction == "unknown":
        action = "Verify the author and direction before responding. " + action
        draft, priority = False, "normal" if priority == "high" else priority
    if group:
        action = "Check whether this is a group and verify the participants. " + action
        draft = False
    if public and draft:
        action += " Keep it useful in public. Move personal or commercial details to a private channel with permission."
    return {
        "intent": intent,
        "priority": priority,
        "evidence": evidence,
        "next_step": action,
        "draft_recommended": draft,
    }
