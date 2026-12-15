"""Learning-agent domain logic: BKT mastery tracing, SM-2 spaced repetition, next-best-activity, session scheduling."""
from __future__ import annotations

from engine.tools import ToolError

TENANTS = ["acme", "globex"]
SEED_LEARNERS = {
    "LRN-001": {"name": "Synthetic Learner A", "topics": {
        "Fractions": {"p_known": 0.42, "ease": 2.3, "interval_days": 3, "reps": 2, "due_in_days": 0},
        "Python Loops": {"p_known": 0.81, "ease": 2.6, "interval_days": 14, "reps": 5, "due_in_days": 6},
        "Cell Division": {"p_known": 0.55, "ease": 2.1, "interval_days": 6, "reps": 3, "due_in_days": -1}}},
    "LRN-002": {"name": "Synthetic Learner B", "topics": {
        "Newton Laws": {"p_known": 0.9, "ease": 2.7, "interval_days": 21, "reps": 6, "due_in_days": 9}}},
}


def setup(store) -> None:
    store.entity_seed(TENANTS, "learner", SEED_LEARNERS)
    store.entity_seed(TENANTS, "review_session_index", {"_": {"count": 0}})


# ------------------------------------------------------------------ pure algorithms
def bkt_update(p_known: float, correct: bool, p_slip: float = 0.1, p_guess: float = 0.2, p_transit: float = 0.15) -> float:
    """Bayesian knowledge tracing posterior after one observed answer, then learning transition."""
    if correct:
        post = p_known * (1 - p_slip) / (p_known * (1 - p_slip) + (1 - p_known) * p_guess)
    else:
        post = p_known * p_slip / (p_known * p_slip + (1 - p_known) * (1 - p_guess))
    return post + (1 - post) * p_transit


def sm2_update(ease: float, interval_days: int, reps: int, quality: int) -> tuple[float, int, int]:
    """SuperMemo-2: quality 0-5. Returns (ease, interval_days, reps)."""
    if quality < 3:
        return max(1.3, ease), 1, 0
    ease = max(1.3, ease + 0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02))
    reps += 1
    interval = 1 if reps == 1 else 6 if reps == 2 else round(interval_days * ease)
    return ease, interval, reps


def next_best_activity(topics: dict) -> dict:
    due = sorted((t for t, v in topics.items() if v["due_in_days"] <= 0), key=lambda t: topics[t]["due_in_days"])
    pick = due[0] if due else min(topics, key=lambda t: topics[t]["p_known"])
    return {"next_topic": pick, "due_reviews": due,
            "average_mastery": round(sum(v["p_known"] for v in topics.values()) / max(1, len(topics)), 3)}


# -------------------------------------------------------------------------- tools
def get_learning_plan(ctx, args: dict) -> dict:
    learner = ctx.store.entity_get(ctx.tenant_id, "learner", args["learner_id"])
    if not learner or not learner["topics"]:
        raise ToolError("not_found", "learner not found")
    return {"learner_id": args["learner_id"], **next_best_activity(learner["topics"])}


def schedule_review_session(ctx, args: dict) -> dict:
    with ctx.store.tx():
        learner = ctx.store.entity_get(ctx.tenant_id, "learner", args["learner_id"])
        if not learner:
            raise ToolError("not_found", "learner not found")
        if args["topic"] not in learner["topics"]:
            raise ToolError("unknown_topic", "learner has no such topic")
        sid = "RS-" + (ctx.idempotency_key or "adhoc")  # approval id => exactly one session per approval
        aid = ctx.store.record_action(ctx.tenant_id, "schedule_review_session", args,
                                      {"session_id": sid}, ctx.user_id, action_id=f"act-{sid}")
        return {"session_id": sid, "topic": args["topic"], "minutes": args["minutes"], "action_id": aid}


TOOLS = {"get_learning_plan": get_learning_plan, "schedule_review_session": schedule_review_session}


# ---------------------------------------------------------------------- AI logic
def ai_logic(question: str, evidence: list[dict]) -> dict:
    """Verified, computed study facts from authorized curriculum records (never model output)."""
    plans = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "recommended weekly practice"]
    marks = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "mastery threshold"]
    verified = []
    if plans:
        verified.append(f"Combined recommended practice across {len(plans)} topic(s): {sum(a['n'] for a in plans)} minutes/week "
                        f"(~{round(sum(a['n'] for a in plans) / 7)} min/day)")
    if marks:
        top = max(marks, key=lambda a: a["n"])
        verified.append(f"Strictest mastery threshold: {top['subject']} at {top['n']} percent")
    return {"verified": verified}
