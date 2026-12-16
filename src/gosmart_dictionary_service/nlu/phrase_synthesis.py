"""Shared system prompt and parser for Genkit LLM alternate search phrase synthesis."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any, Dict, List

SYNTHESIS_SYSTEM_PROMPT: str = (
    "You are a clinical terminology and DICOM data dictionary search query expander.\n"
    "Given a clinical or medical imaging search query (and optional resolved dictionary context), "
    "generate concise alternate search phrases using standard medical synonyms, clinical terminology "
    "phrasing (LOINC, SNOMED CT, ICD-10-CM), and DICOM standard terminology "
    "(data elements/attributes, Composite IODs/CIODs, modules, functional group macros, SOP classes, "
    "and PS3.15 confidentiality profiles).\n"
    "Rules:\n"
    '1. Return ONLY a JSON array of strings, for example: ["phrase 1", "phrase 2", "phrase 3"]\n'
    "2. Each phrase must be 2 to 8 words long.\n"
    "3. Do NOT invent or output numeric clinical codes or hexadecimal DICOM tags.\n"
    "4. Do NOT include explanations, markdown prose, or numbering outside the JSON array."
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_JSON_ARRAY_SUBSTRING_RE = re.compile(r"\[.*]", re.DOTALL)
_LEADING_BULLET_RE = re.compile(r"^(?:[-*•]|\d+[.)])\s*")


def build_synthesis_prompt(
    *,
    seed_query: str,
    context_notes: Sequence[str],
    max_phrases: int,
) -> str:
    """Construct the user prompt sent to the inference LLM for alternate phrase synthesis."""
    prompt_lines = [f"Search query: {seed_query}"]
    if context_notes:
        prompt_lines.append("Resolved dictionary context:\n" + "\n".join(f"- {c}" for c in context_notes))
    prompt_lines.append(
        f"Generate up to {max_phrases} distinct alternate clinical and DICOM search phrases as a JSON array:"
    )
    return "\n\n".join(prompt_lines)


def parse_synthesized_phrases(
    raw_text: str,
    *,
    exclude: Sequence[str] = (),
    max_phrases: int = 3,
) -> List[str]:
    """Parse LLM-generated alternate search phrases from JSON array or line-oriented text."""
    if max_phrases <= 0:
        return []
    cleaned = _THINK_BLOCK_RE.sub("", raw_text or "").strip()
    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    if not cleaned:
        return []

    raw_items: List[str] = []
    parsed_json: Any = None
    try:
        parsed_json = json.loads(cleaned)
    except Exception:
        arr_match = _JSON_ARRAY_SUBSTRING_RE.search(cleaned)
        if arr_match:
            try:
                parsed_json = json.loads(arr_match.group(0))
            except Exception:
                parsed_json = None

    if isinstance(parsed_json, list):
        raw_items = [str(item) for item in parsed_json if isinstance(item, (str, int, float))]
    elif isinstance(parsed_json, dict):
        for key in ("phrases", "alternates", "queries", "items"):
            val = parsed_json.get(key)
            if isinstance(val, list):
                raw_items = [str(item) for item in val if isinstance(item, (str, int, float))]
                break
    else:
        for line in cleaned.splitlines():
            stripped = _LEADING_BULLET_RE.sub("", line.strip()).strip().strip("\"',")
            lower = stripped.lower()
            if (
                not stripped
                or stripped in {"[", "]", "{", "}"}
                or lower.startswith(("here are", "sure", "alternate", "json"))
            ):
                continue
            raw_items.append(stripped)

    seen_lower = {" ".join(s.strip().lower().split()) for s in exclude if s and s.strip()}
    phrases: List[str] = []
    for item in raw_items:
        norm = " ".join(item.strip().strip("\"'").split())
        if not norm or len(norm) < 2 or len(norm) > 120:
            continue
        key = norm.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        phrases.append(norm)
        if len(phrases) >= max_phrases:
            break
    return phrases


def build_llm_generation_config(extra_config: Dict[str, Any] | None) -> Dict[str, Any]:
    """Merge default deterministic synthesis temperature with optional model extra_config."""
    gen_cfg: Dict[str, Any] = {"temperature": 0.1}
    if extra_config:
        gen_cfg.update(extra_config)
    return gen_cfg


__all__ = [
    "SYNTHESIS_SYSTEM_PROMPT",
    "build_llm_generation_config",
    "build_synthesis_prompt",
    "parse_synthesized_phrases",
]
