import importlib.util

import pytest

from conftest import ROOT, make_rt, principal, run

spec = importlib.util.spec_from_file_location("learn_logic", ROOT / "domains/learning/logic.py")
L = importlib.util.module_from_spec(spec)
spec.loader.exec_module(L)


def test_bkt_moves_in_right_direction_and_stays_a_probability():
    p = 0.4
    assert L.bkt_update(p, True) > p > L.bkt_update(p, False)  # correct raises belief, wrong lowers it
    x = 0.01
    for _ in range(50):
        x = L.bkt_update(x, True)
        assert 0 <= x <= 1
    assert x > 0.95 and L.bkt_update(0.9, False) < 0.9


def test_sm2_schedule_matches_reference():
    ease, iv, reps = 2.5, 0, 0
    ease, iv, reps = L.sm2_update(ease, iv, reps, 5)
    assert (iv, reps) == (1, 1)
    ease, iv, reps = L.sm2_update(ease, iv, reps, 5)
    assert (iv, reps) == (6, 2)
    ease, iv, reps = L.sm2_update(ease, iv, reps, 4)
    assert iv == round(6 * ease) and reps == 3 and ease >= 1.3
    assert L.sm2_update(2.5, 20, 5, 2) == (2.5, 1, 0)   # lapse resets
    assert L.sm2_update(1.3, 5, 3, 3)[0] >= 1.3          # ease floor


def test_next_best_activity_prefers_most_overdue_then_weakest():
    t = {"A": {"p_known": 0.9, "due_in_days": -3}, "B": {"p_known": 0.2, "due_in_days": 5}, "C": {"p_known": 0.5, "due_in_days": 0}}
    assert L.next_best_activity(t)["next_topic"] == "A" and L.next_best_activity(t)["due_reviews"] == ["A", "C"]
    t2 = {"B": {"p_known": 0.2, "due_in_days": 5}, "D": {"p_known": 0.7, "due_in_days": 9}}
    assert L.next_best_activity(t2)["next_topic"] == "B"


def test_schedule_session_only_after_approval_and_once_and_tenant_scoped():
    rt = make_rt("learning")
    tutor, boss = principal(rt, "tutor", user="t1"), principal(rt, "instructor", user="i1")
    st = run(rt.agent.run(tutor, rt.agent.start(tutor, "Schedule a 30 minute review of Fractions for learner LRN-001", "c1")))
    assert st.status == "awaiting_approval" and st.plan["args"] == {"learner_id": "LRN-001", "topic": "Fractions", "minutes": 30}
    assert rt.store.list_actions("acme") == []
    rt.tools.decide(boss, st.approval_id, True)
    rt.tools.decide(boss, st.approval_id, True)
    assert len(rt.store.list_actions("acme")) == 1 and rt.store.list_actions("globex") == []
    bad = run(rt.agent.run(tutor, rt.agent.start(tutor, "Schedule a 30 minute review of Calculus for learner LRN-001", "c2")))
    rt.tools.decide(boss, bad.approval_id, True)  # unknown topic -> execution fails safely, no action recorded
    assert len(rt.store.list_actions("acme")) == 1
    learner = principal(rt, "learner")
    assert run(rt.agent.run(learner, rt.agent.start(learner, "Schedule a 30 minute review of Fractions for learner LRN-001", "c3"))).status in ("escalated", "failed", "succeeded")
    assert len(rt.store.list_actions("acme")) == 1  # learners can never cause a write


def test_plan_tool_returns_valid_plan():
    rt = make_rt("learning")
    p = principal(rt, "tutor")
    st = run(rt.agent.run(p, rt.agent.start(p, "Show the learning plan for learner LRN-001", "c4")))
    assert st.status == "succeeded" and "Fractions" in st.answer
