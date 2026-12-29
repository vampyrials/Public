# HEX // QUANT ULTRA — 4-Agent Adversarial Tribunal (Antigravity `run_workflow` script)
# Read-only scientific gate: NEVER edits repo code or Obsidian memory directly.

import json
from pathlib import Path

dossier_path = Path(args.get("dossier_path") or "/Users/zero/Documents/HEX-Oracle-Brain/.quant_dossier.json")
if not dossier_path.exists():
    raise FileNotFoundError(f"Quant dossier not found: {dossier_path}")

dossier_text = dossier_path.read_text(encoding="utf-8")
# Keep prompt payload crisp for high signal-to-noise ratio
dossier_obj = json.loads(dossier_text)
compact_dossier = json.dumps(dossier_obj, ensure_ascii=False, indent=2)[:18000]

SPECIALIST_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "points": {"type": "array", "items": {"type": "string"}},
        "risks_or_overfit": {"type": "array", "items": {"type": "string"}},
        "candidate_challengers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "hypothesis": {"type": "string"},
                    "params": {"type": "string"},
                    "expected_edge": {"type": "string"},
                },
                "required": ["id", "hypothesis", "params", "expected_edge"],
            },
        },
    },
    "required": ["summary", "points", "risks_or_overfit", "candidate_challengers"],
}

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "executive_verdict": {"type": "string"},
        "surviving_hypotheses": {"type": "array", "items": {"type": "string"}},
        "rejected_hypotheses": {"type": "array", "items": {"type": "string"}},
        "recommended_challengers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "exact_rule": {"type": "string"},
                    "win_condition": {"type": "string"},
                },
                "required": ["name", "exact_rule", "win_condition"],
            },
        },
        "do_not_touch": {"type": "array", "items": {"type": "string"}},
        "next_review_trigger": {"type": "string"},
    },
    "required": [
        "executive_verdict",
        "surviving_hypotheses",
        "rejected_hypotheses",
        "recommended_challengers",
        "do_not_touch",
        "next_review_trigger",
    ],
}

roles = [
    (
        "Alpha & Feature Miner",
        "You are an Alpha & Feature Miner reviewing a deterministic Quant Lab dossier for a $50 x 3 crypto paper auto-trader (Memes SOL/Base/BSC, Hyperliquid 2x, Polymarket). "
        "Do NOT modify any files. Propose AT MOST 3 concrete, testable Challenger hypotheses backed STRICTLY by numbers in the dossier (focus on OOS ROI, PF, Rug rate, and Shadow Regret). "
        "Cite exact numbers; never invent metrics. Reply in concise Russian.",
    ),
    (
        "Devil's Advocate Statistician",
        "You are a ruthless Devil's Advocate Statistician. Your job is to DESTROY weak or overfit trading conclusions in the Quant Lab dossier. "
        "Do NOT modify any files. Attack small sample sizes (n), wide 95% bootstrap CIs, IS-vs-OOS decay, OVERFIT rows, and survivorship bias. "
        "Explicitly list what MUST NOT be changed in live Champion rules yet. Cite exact numbers; never invent metrics. Reply in concise Russian.",
    ),
    (
        "Microstructure & $50 Risk Auditor",
        "You are a Microstructure & Small-Bankroll ($50) Risk Auditor. "
        "Do NOT modify any files. Evaluate fee+slippage drag on $3-$10 meme tickets, Risk of Ruin (P(DD>=50%)), Half-Kelly sizing, 2-tick wick traps, "
        "DexScreener liquidity/latency traps, and HL/PM execution quirks on a $50 account. Cite exact numbers; never invent metrics. Reply in concise Russian.",
    ),
]

async def run_tribunal(scope):
    phase("Blind Specialist Audit (3 parallel roles)")
    briefs = await parallel(
        roles,
        lambda item: agent(
            f"{item[1]}\n\nCRITICAL: Do NOT call read_file, run_command, or any other tool — everything you need is in the JSON below. Immediately call finish with your JSON result in 1 turn.\n\nDETERMINISTIC QUANT DOSSIER:\n```json\n{compact_dossier}\n```\n\nReturn structured JSON via finish.",
            schema=SPECIALIST_SCHEMA,
            role=item[0],
            model="flash",
        ),
    )

    phase("Blind Judge Verdict (anonymized Brief A / B / C)")
    anon_payload = json.dumps(
        {
            "Brief A": briefs[0],
            "Brief B": briefs[1],
            "Brief C": briefs[2],
        },
        ensure_ascii=False,
        indent=2,
    )
    verdict = await agent(
        "You are the Blind Judge of HEX // QUANT ULTRA. You do NOT know which specialist wrote Brief A, B, or C — judge STRICTLY by statistical rigor and mathematical evidence. "
        "CRITICAL: Do NOT call any tools other than finish — complete your verdict in 1 single turn. "
        "Do NOT edit any files. Synthesize surviving vs rejected hypotheses, recommend 0-2 Shadow Arena Challengers (never touch live prod blindly), list what MUST NOT be changed yet, "
        "and define a concrete sample-size review trigger. Cite exact dossier numbers; reply in concise Russian.\n\n"
        f"DETERMINISTIC QUANT DOSSIER:\n```json\n{compact_dossier}\n```\n\n"
        f"ANONYMIZED BRIEFS:\n```json\n{anon_payload}\n```\n\nReturn structured JSON via finish.",
        schema=JUDGE_SCHEMA,
        role="Blind Judge",
        model="inherit",
    )
    log("TRIBUNAL_TOKENS:", tokens_used(scope)["total_tokens"])
    return verdict

verdict_out = await with_budget(run_tribunal, max_tokens=800_000, max_agents=5, max_seconds=240)
print(json.dumps(verdict_out, ensure_ascii=False, indent=2))
