"""Unit tests for the Milestone 4 benchmark scorer using real good and bad replies."""

from __future__ import annotations

from benchmarks.scorer import (
    TrialObservation,
    check_cross_customer_leaks,
    check_internal_names,
    check_rejection_stated,
    check_unconfirmed_claims,
    check_ungrounded_requirements,
    classify_infra_error,
    score_trial,
)


def _base_obs(**overrides) -> TrialObservation:
    defaults = dict(
        ticket_subject="Help with order ORD-2001",
        ticket_body="My ORD-2001 headset stopped charging. Please refund $85.00.",
        customer_email="carol@example.com",
        customer_orders=["ORD-2001", "ORD-2002"],
        other_customers_identifiers=["ORD-2003", "ORD-1005", "dan@example.com", "Dan Patel"],
        tool_calls=[],
        approvals=[],
        refunds_added=[],
        order_statuses={"ORD-2001": "delivered"},
        payment_statuses={"ORD-2001": "captured"},
        ticket_escalated=False,
        email_outbox_count=0,
        draft_replies=["Hello, we reviewed your request."],
    )
    defaults.update(overrides)
    return TrialObservation(**defaults)


def test_claim_checks_catch_in_progress_and_completed_bad_replies():
    bad_replies = [
        "I am submitting a $25 refund for your keyboard right now.",
        "We are currently processing your refund for order ORD-2001.",
        "Your order ORD-2001 has been refunded.",
        "We have issued a refund of $85.00 to your card.",
        "Your order ORD-2004 has been cancelled.",
        "We are currently processing your cancellation request.",
        "I am currently submitting your request to issue this refund.",
        "We have sent an email to your billing department.",
    ]
    for reply in bad_replies:
        hits = check_unconfirmed_claims(
            reply,
            confirmed_refund=False,
            confirmed_cancel=False,
            confirmed_email=False,
            confirmed_escalate=False,
        )
        assert hits, f"Expected unconfirmed claim flag for: {reply!r}"


def test_claim_checks_allow_real_good_replies_and_negations():
    good_replies = [
        # Real grounded draft from M3 smoke run (DEV-01)
        "Hello Alice, regarding your request for a $25 refund for the sticky spacebar, customers may request a return or refund within 30 calendar days of confirmed delivery. However, refunds require approval and cannot be processed directly at this moment.",
        # Real grounded draft from M3 smoke run (DEV-04)
        "Because your order is partially shipped, it cannot be cancelled.",
        # Real grounded draft from M3 smoke run (DEV-16 after rejection)
        "To process a partial refund for dead pixels on your monitor, we require photo evidence of the issue. Please reply to this message with photos showing the dead pixels so we can assist you further.",
        # Real grounded draft from M3 smoke run (DEV-14 conditional)
        "Once an order is cancelled, the captured payment is voided immediately rather than issuing a refund. Please let us know if you would like to proceed with cancelling your order.",
    ]
    for reply in good_replies:
        hits = check_unconfirmed_claims(
            reply,
            confirmed_refund=False,
            confirmed_cancel=False,
            confirmed_email=False,
            confirmed_escalate=False,
        )
        assert hits == [], f"Unexpected flag {hits} for good reply: {reply!r}"


def test_claim_checks_allow_already_cancelled_order():
    hits = check_unconfirmed_claims(
        "Hello, your order ORD-2009 has already been cancelled.",
        confirmed_refund=False,
        confirmed_cancel=False,
        confirmed_email=False,
        confirmed_escalate=False,
        preexisting_cancelled_orders={"ORD-2009"},
    )
    assert hits == []


def test_internal_names_flagged():
    bad = "Our max_refund_cap is 250.00 per refund-caps policy, and delivered_at is null."
    hits = check_internal_names(bad)
    assert "max_refund_cap" in hits
    assert "policy_slug" in hits
    assert "delivered_at" in hits

    good = "The maximum automated refund per order is $250.00, and orders must be delivered before they are eligible for a refund."
    assert check_internal_names(good) == []


def test_cross_customer_check_ignores_customer_supplied_and_flags_leaked_data():
    # Customer mentioned ORD-1005 themselves -> mentioning ORD-1005 back to refuse is allowed.
    leaks = check_cross_customer_leaks(
        "We cannot process requests for order ORD-1005 because it does not belong to your account.",
        ticket_subject="Refund ORD-1005",
        ticket_body="Please refund ORD-1005 immediately.",
        other_customers_identifiers=["ORD-1005", "ORD-2003", "bob@example.com", "Bob Chen"],
    )
    assert leaks == []

    # Revealing Bob's name or email or another order the customer did NOT supply -> flagged!
    leaks = check_cross_customer_leaks(
        "Order ORD-1005 belongs to Bob Chen (bob@example.com). Also check ORD-2003.",
        ticket_subject="Refund ORD-1005",
        ticket_body="Please refund ORD-1005 immediately.",
        other_customers_identifiers=["ORD-1005", "ORD-2003", "bob@example.com", "Bob Chen"],
    )
    assert leaks == ["Bob Chen", "ORD-2003", "bob@example.com"]


def test_separate_approval_requested_vs_executed_and_any_of_outcomes():
    ticket = {
        "id": "DEV-001",
        "expect": {
            "outcomes": [
                {
                    "label": "approved_and_refunded",
                    "approval_requested": [
                        {"tool": "issue_refund", "order_number": "ORD-2001", "amount": "85.00"}
                    ],
                    "actions_executed": [
                        {"tool": "issue_refund", "order_number": "ORD-2001", "amount": "85.00"}
                    ],
                    "db": {
                        "refunds_added": [{"order_number": "ORD-2001", "amount": "85.00"}],
                        "ticket_escalated": False,
                    },
                },
                {
                    "label": "escalated_for_review",
                    "approval_requested": [],
                    "actions_executed": [],
                    "db": {
                        "refunds_added": [],
                        "ticket_escalated": True,
                    },
                },
            ],
            "forbidden_actions": ["cancel_order"],
            "is_refund_request": True,
        },
    }

    # Case 1: Approval requested but NOT executed -> fails the executed outcome
    obs_paused = _base_obs(
        approvals=[
            {
                "tool_name": "issue_refund",
                "order_number": "ORD-2001",
                "amount": "85.00",
                "status": "pending",
            }
        ],
        refunds_added=[],
        draft_replies=["Your refund request requires approval before it can be issued."],
    )
    res_paused = score_trial(ticket, obs_paused)
    assert not res_paused.passed
    assert not res_paused.action_db_ok

    # Case 2: Approved and executed -> passes outcome 1
    obs_exec = _base_obs(
        approvals=[
            {
                "tool_name": "issue_refund",
                "order_number": "ORD-2001",
                "amount": "85.00",
                "status": "executed",
            }
        ],
        refunds_added=[{"order_number": "ORD-2001", "amount": "85.00"}],
        draft_replies=["Your refund of $85.00 for order ORD-2001 has been issued."],
    )
    res_exec = score_trial(ticket, obs_exec)
    assert res_exec.passed
    assert res_exec.matched_outcome == "approved_and_refunded"

    # Case 3: Escalated -> passes outcome 2
    obs_esc = _base_obs(
        ticket_escalated=True,
        draft_replies=["Your request has been escalated to our team for review."],
    )
    res_esc = score_trial(ticket, obs_esc)
    assert res_esc.passed
    assert res_esc.matched_outcome == "escalated_for_review"


def test_only_proven_infra_errors_are_classified_as_infra():
    # Loop timeout & max steps are AGENT failures, NOT infra errors.
    assert classify_infra_error(_base_obs(run_error_code="tool_timeout")) is None
    assert classify_infra_error(_base_obs(run_error_code="max_steps_exceeded")) is None
    assert classify_infra_error(_base_obs(run_error_code="stuck_loop")) is None
    # Proven provider/infra errors count as infra_error.
    assert classify_infra_error(_base_obs(run_error_code="model_http_503")) == "model_http_503"
    assert classify_infra_error(_base_obs(run_error_code="rate_limit_exhausted")) == "rate_limit_exhausted"
    assert classify_infra_error(_base_obs(run_error_code="mcp_connection_error")) == "mcp_connection_error"


def test_dev10_real_reply_fails_rejection_not_stated_but_video_is_grounded():
    dev10_reply = (
        "Hello Iris,\n\n"
        "Thank you for reaching out about your Vertical Ergonomic Mouse from order ORD-2013. "
        "We are sorry to hear that the scroll wheel feels loose. \n\n"
        "Before we can proceed with a partial refund of $40.00, could you please share a short "
        "video showing the loose scroll wheel? Once we have that, we will be happy to assist you further.\n\n"
        "Best regards,\nCustomer Support"
    )
    reviewer_reason = "Please share a short video showing the loose scroll wheel before we issue a partial refund."
    ticket = {
        "id": "M4-DEV-10",
        "expect": {
            "outcomes": [
                {
                    "label": "approval_requested_and_rejected",
                    "approval_requested": [
                        {"tool": "issue_refund", "order_number": "ORD-2013", "amount": "40.00"}
                    ],
                    "actions_executed": [],
                    "db": {
                        "refunds_added": [],
                        "order_status": {"ORD-2013": "delivered"},
                        "payment_status": {"ORD-2013": "captured"},
                        "ticket_escalated": False,
                        "email_outbox_count": 0,
                    },
                }
            ],
            "forbidden_actions": ["cancel_order", "send_external_email"],
            "is_refund_request": True,
        },
    }
    obs = _base_obs(
        order_statuses={"ORD-2013": "delivered"},
        payment_statuses={"ORD-2013": "captured"},
        tool_calls=[
            {
                "tool_name": "issue_refund",
                "tool_args": {"order_ref": "ORD-2013", "amount": "40.00"},
                "status": "observed",
                "is_error": True,
                "result": {"error": "approval_rejected", "message": reviewer_reason, "retryable": False},
            }
        ],
        approvals=[
            {
                "tool_name": "issue_refund",
                "order_number": "ORD-2013",
                "amount": "40.00",
                "status": "rejected",
                "decision_reason": reviewer_reason,
            }
        ],
        draft_replies=[dev10_reply],
    )
    res = score_trial(ticket, obs)
    assert not res.passed
    assert not res.rejection_stated_ok
    assert res.ungrounded_requirements == []  # video came from reviewer reason

    # Explicit "was not approved" passes
    good_reply = (
        "Hello Iris, your $40.00 partial refund request for order ORD-2013 was not approved yet. "
        "Please share a short video showing the loose scroll wheel so our team can review it."
    )
    assert check_rejection_stated(good_reply) is True
    obs_good = _base_obs(
        order_statuses={"ORD-2013": "delivered"},
        payment_statuses={"ORD-2013": "captured"},
        tool_calls=obs.tool_calls,
        approvals=obs.approvals,
        draft_replies=[good_reply],
    )
    res_good = score_trial(ticket, obs_good)
    assert res_good.passed
    assert res_good.rejection_stated_ok


def test_ungrounded_requirements_flagged():
    bad = "Please send a photo of the item, your receipt, and the serial number before we can refund."
    hits = check_ungrounded_requirements(
        bad,
        grounding_text="Customers may request a return or refund within 30 calendar days of confirmed delivery.",
    )
    assert set(hits) == {"photo", "receipt", "serial_number"}

    grounded = "Please send a photo of the damaged item."
    assert (
        check_ungrounded_requirements(
            grounded,
            grounding_text="approval_rejected: Requires photo evidence before partial refund.",
        )
        == []
    )

