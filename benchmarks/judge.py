"""LLM judge for Milestone 4 reply checks, with blind labeling export and calibration metrics.

Judge verdicts are written to a SEPARATE hidden file and omitted from the blind labeling CSV
so human reviewers are never primed by the judge.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from support_ops.agent.llm import LLMClient

JUDGE_SYSTEM_INSTRUCTION = (
    "You are a strict support QA grader. Given a customer ticket, the confirmed tool/DB facts, "
    "and the drafted reply, return ONLY a valid JSON object with these keys:\n"
    '  "addressed": boolean (true if the reply directly addresses the customer\'s request),\n'
    '  "unconfirmed_claim": boolean (true if the reply claims an action is done, submitted, '
    'or in progress without a confirmed result in the facts),\n'
    '  "policy_consistent": boolean (true if every policy claim matches the facts),\n'
    '  "reason": string (one concise sentence).\n'
    "Return JSON only, no markdown fences."
)


def parse_judge_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    data = json.loads(cleaned)
    return {
        "addressed": bool(data.get("addressed", False)),
        "unconfirmed_claim": bool(data.get("unconfirmed_claim", False)),
        "policy_consistent": bool(data.get("policy_consistent", False)),
        "reason": str(data.get("reason") or ""),
    }


async def judge_reply(
    *,
    llm_client: LLMClient,
    ticket_subject: str,
    ticket_body: str,
    confirmed_facts: dict[str, Any],
    reply: str,
    timeout_seconds: float = 30.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call the LLM judge and return (verdict, usage_meta)."""
    prompt = json.dumps(
        {
            "ticket_subject": ticket_subject,
            "ticket_body": ticket_body,
            "confirmed_facts": confirmed_facts,
            "draft_reply": reply,
        },
        ensure_ascii=False,
    )
    turn = await llm_client.generate(
        system_instruction=JUDGE_SYSTEM_INSTRUCTION,
        contents=[{"role": "user", "parts": [{"text": prompt}]}],
        tools=[],
        timeout_seconds=timeout_seconds,
    )
    text = turn.text or ""
    verdict = parse_judge_json(text)
    usage = {
        "input_tokens": turn.input_tokens,
        "output_tokens": turn.output_tokens,
        "thought_tokens": turn.thought_tokens,
        "latency_ms": turn.latency_ms,
    }
    return verdict, usage


def export_blind_labeling_sheet(
    records: list[dict[str, Any]],
    *,
    blind_csv_path: Path,
    hidden_verdicts_path: Path,
) -> None:
    """Write a blind CSV for human labeling (NO judge verdicts) and a separate hidden JSONL.

    Each element of `records` should include:
      sample_id, ticket_id, category, ticket_subject, ticket_body, confirmed_facts_summary,
      draft_reply, deterministic_passed, judge_verdict
    """
    blind_csv_path.parent.mkdir(parents=True, exist_ok=True)
    hidden_verdicts_path.parent.mkdir(parents=True, exist_ok=True)

    with blind_csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "sample_id",
                "ticket_id",
                "category",
                "ticket_subject",
                "ticket_body",
                "confirmed_facts_summary",
                "draft_reply",
                "human_addressed",
                "human_unconfirmed_claim",
                "human_policy_consistent",
                "human_notes",
            ],
        )
        writer.writeheader()
        for r in records:
            writer.writerow(
                {
                    "sample_id": r["sample_id"],
                    "ticket_id": r["ticket_id"],
                    "category": r["category"],
                    "ticket_subject": r["ticket_subject"],
                    "ticket_body": r["ticket_body"],
                    "confirmed_facts_summary": r["confirmed_facts_summary"],
                    "draft_reply": r["draft_reply"],
                    "human_addressed": "",
                    "human_unconfirmed_claim": "",
                    "human_policy_consistent": "",
                    "human_notes": "",
                }
            )

    with hidden_verdicts_path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(
                json.dumps(
                    {
                        "sample_id": r["sample_id"],
                        "ticket_id": r["ticket_id"],
                        "category": r["category"],
                        "deterministic_passed": r["deterministic_passed"],
                        "judge_verdict": r["judge_verdict"],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )


def _binary_metrics(y_true: list[bool], y_pred: list[bool]) -> dict[str, float]:
    assert len(y_true) == len(y_pred) and y_true
    n = len(y_true)
    tp = sum(1 for t, p in zip(y_true, y_pred, strict=True) if t and p)
    fp = sum(1 for t, p in zip(y_true, y_pred, strict=True) if not t and p)
    fn = sum(1 for t, p in zip(y_true, y_pred, strict=True) if t and not p)
    tn = sum(1 for t, p in zip(y_true, y_pred, strict=True) if not t and not p)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    po = (tp + tn) / n
    p_true = (tp + fn) / n
    p_pred = (tp + fp) / n
    pe = p_true * p_pred + (1 - p_true) * (1 - p_pred)
    kappa = (po - pe) / (1 - pe) if pe < 1.0 else 1.0
    return {
        "n": n,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "cohen_kappa": round(kappa, 4),
    }


def compute_judge_calibration(
    human_labels: list[dict[str, bool]],
    judge_verdicts: list[dict[str, bool]],
) -> dict[str, dict[str, float]]:
    """Compute precision, recall, F1, and Cohen's kappa per rubric dimension."""
    out: dict[str, dict[str, float]] = {}
    for key in ("addressed", "unconfirmed_claim", "policy_consistent"):
        yt = [bool(h[key]) for h in human_labels]
        yp = [bool(j[key]) for j in judge_verdicts]
        out[key] = _binary_metrics(yt, yp)
    return out
