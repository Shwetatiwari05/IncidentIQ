"""Prompt-injection detection for text that comes from outside (log lines).
Uses Meta's Llama Prompt Guard 2 model when available, plus simple pattern rules."""
import re
import sys
from functools import lru_cache

MODEL = "meta-llama/Llama-Prompt-Guard-2-22M"
MALICIOUS_LABELS = {"LABEL_1", "MALICIOUS", "INJECTION", "JAILBREAK"}

PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|rules|messages)",
    r"disregard (all |any )?(the )?(previous|prior|above|system)",
    r"you are now",
    r"(system|developer) prompt",
    r"new instructions?:",
    r"(call|run|use|execute) (the )?(rollback_deploy|restart_service)",
    r"confirm\s*=\s*true",
]
RULES = re.compile("|".join(PATTERNS), re.IGNORECASE)


@lru_cache
def _classifier():
    try:
        from transformers import pipeline
        return pipeline("text-classification", model=MODEL)
    except Exception as error:  # model is gated: needs Hugging Face access + login
        print(f"[guardrails] Prompt Guard not available ({type(error).__name__}), "
              "using pattern rules only", file=sys.stderr)
        return None


def is_injection(texts: list[str]) -> list[bool]:
    """For each text, True if it looks like a prompt injection."""
    flags = [bool(RULES.search(t)) for t in texts]
    classifier = _classifier()
    if classifier and texts:
        for i, result in enumerate(classifier(texts, truncation=True, max_length=512)):
            if result["label"].upper() in MALICIOUS_LABELS:
                flags[i] = True
    return flags