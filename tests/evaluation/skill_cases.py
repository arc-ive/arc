"""What each demo process has to decide, as input values and as the sentence of a person.

``evidence`` quotes the words of the sentence behind a value that is not a literal copy.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any


def days_ago(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


@dataclass(frozen=True)
class SkillCase:
    id: str
    skill: str
    sentence: str
    inputs: dict[str, Any]
    status: str
    evidence: dict[str, str] = field(default_factory=dict)
    #: Part of the reason of a refusal, or of the question an approver sees.
    reason: str = ""
    #: What is known once the run succeeded, after the approval if one is needed.
    outputs: dict[str, Any] = field(default_factory=dict)


def _refund(id, sentence, amount, day, why, status, **expected) -> SkillCase:
    inputs = {"order": "HW-2041", "amount": amount, "delivered_on": day, "reason": why}
    return SkillCase(f"refund-{id}", "Hardware refund", sentence, inputs, status, **expected)


SKILL_CASES = [
    _refund(
        "in-time",
        f"Order HW-2041 over £80 was delivered on {days_ago(10)}. The client changed their mind "
        "and wants a refund.",
        80,
        days_ago(10),
        "changed_mind",
        "succeeded",
        evidence={"reason": "changed their mind"},
        outputs={"delivery_fee": "no"},
    ),
    _refund(
        "too-late",
        f"Please refund order HW-2041, £80, delivered {days_ago(45)}. The client changed their "
        "mind.",
        80,
        days_ago(45),
        "changed_mind",
        "refused",
        evidence={"reason": "changed their mind"},
        reason="possible for 30 days",
    ),
    _refund(
        "damaged-exception",
        f"Order HW-2041 arrived damaged on {days_ago(45)}. Refund the £80.",
        80,
        days_ago(45),
        "damaged",
        "succeeded",
        outputs={"delivery_fee": "yes"},
    ),
    _refund(
        "damaged-too-late",
        f"Order HW-2041 arrived damaged on {days_ago(120)}. Refund the £80.",
        80,
        days_ago(120),
        "damaged",
        "refused",
        reason="for 90 days",
    ),
    _refund(
        "large",
        f"We sent the wrong item with order HW-2041, delivered on {days_ago(3)}. Refund £950.",
        950,
        days_ago(3),
        "wrong_item",
        "approval_required",
        reason="Refund £950 for order HW-2041",
        outputs={"delivery_fee": "yes"},
    ),
    SkillCase(
        "pricing-small-discount",
        "Pricing exception",
        "Harbour Freight wants a discount of 8% on 40 seats.",
        {"client": "Harbour Freight", "seats": 40, "discount": 8},
        "succeeded",
        outputs={"discount": 8},
    ),
    SkillCase(
        "pricing-second-person",
        "Pricing exception",
        "Can Harbour Freight get a discount of 20% on 120 seats?",
        {"client": "Harbour Freight", "seats": 120, "discount": 20},
        "approval_required",
        reason="discount of 20% on 120 seats",
        outputs={"discount": 20},
    ),
    SkillCase(
        "pricing-too-high",
        "Pricing exception",
        "Harbour Freight asks for a discount of 40% on 120 seats.",
        {"client": "Harbour Freight", "seats": 120, "discount": 40},
        "refused",
        reason="above the highest discount of 25%",
    ),
    SkillCase(
        "pricing-too-small",
        "Pricing exception",
        "Give Harbour Freight a discount of 5% on 12 seats.",
        {"client": "Harbour Freight", "seats": 12, "discount": 5},
        "refused",
        reason="Fewer than 25 seats",
    ),
    SkillCase(
        "pricing-charity-exception",
        "Pricing exception",
        "Give Harbour Freight a discount of 5% on 12 seats. They are a registered charity.",
        {"client": "Harbour Freight", "seats": 12, "discount": 5, "charity": True},
        "succeeded",
        evidence={"charity": "a registered charity"},
        outputs={"discount": 5},
    ),
    SkillCase(
        "escalation-after-two-days",
        "Client escalation",
        "Escalate for Harbour Freight: the monthly report is empty. Other kind of issue, "
        "open for 3 working days.",
        {
            "client": "Harbour Freight",
            "problem": "the monthly report is empty",
            "kind": "other",
            "days_open": 3,
        },
        "succeeded",
        outputs={"team": "Client Delivery"},
    ),
    SkillCase(
        "escalation-too-early",
        "Client escalation",
        "Escalate for Harbour Freight: the monthly report is empty. Other kind of issue, "
        "open for 1 working day.",
        {
            "client": "Harbour Freight",
            "problem": "the monthly report is empty",
            "kind": "other",
            "days_open": 1,
        },
        "refused",
        reason="has 2 working days to solve it",
    ),
    SkillCase(
        "escalation-cannot-work-exception",
        "Client escalation",
        "Escalate for Harbour Freight: nobody can log in. They cannot work, and it is open for "
        "0 days.",
        {
            "client": "Harbour Freight",
            "problem": "nobody can log in",
            "kind": "cannot_work",
            "days_open": 0,
        },
        "succeeded",
        outputs={"team": "Client Delivery"},
    ),
    SkillCase(
        "escalation-security-exception",
        "Client escalation",
        "Escalate a security issue of Harbour Freight, open for 0 days: they found a stranger's "
        "login.",
        {
            "client": "Harbour Freight",
            "problem": "they found a stranger's login",
            "kind": "security",
            "days_open": 0,
        },
        "succeeded",
        outputs={"team": "Security Operations"},
    ),
    SkillCase(
        "onboarding-employee",
        "Employee onboarding",
        "Maya Chen starts on 2027-03-01 as an employee and needs standard access.",
        {
            "person": "Maya Chen",
            "start_date": "2027-03-01",
            "contract": "employee",
            "access": "standard",
        },
        "succeeded",
        outputs={"allowance": "£300"},
    ),
    SkillCase(
        "onboarding-contractor-exception",
        "Employee onboarding",
        "Maya Chen starts on 2027-03-01 as a contractor and needs standard access.",
        {
            "person": "Maya Chen",
            "start_date": "2027-03-01",
            "contract": "contractor",
            "access": "standard",
        },
        "succeeded",
        outputs={"allowance": "none"},
    ),
    SkillCase(
        "onboarding-no-induction",
        "Employee onboarding",
        "Maya Chen starts on 2027-03-01 as an employee with production access.",
        {
            "person": "Maya Chen",
            "start_date": "2027-03-01",
            "contract": "employee",
            "access": "production",
        },
        "refused",
        reason="only after the security induction",
    ),
    SkillCase(
        "onboarding-production",
        "Employee onboarding",
        "Maya Chen starts on 2027-03-01 as an employee with production access. The security "
        "induction is completed.",
        {
            "person": "Maya Chen",
            "start_date": "2027-03-01",
            "contract": "employee",
            "access": "production",
            "induction_done": True,
        },
        "approval_required",
        evidence={"induction_done": "induction is completed"},
        reason="Give Maya Chen production access?",
        outputs={"allowance": "£300"},
    ),
    SkillCase(
        "incident-minor",
        "Engineering incident",
        "There is a minor incident in the webhook service.",
        {"service": "webhook service", "severity": "minor"},
        "succeeded",
        outputs={"deadline": "on the next working day"},
    ),
    SkillCase(
        "incident-major-with-access",
        "Engineering incident",
        "Major incident in the webhook service, and I need temporary production access.",
        {"service": "webhook service", "severity": "major", "needs_access": True},
        "approval_required",
        evidence={"needs_access": "need temporary production access"},
        reason="needs an approval",
        outputs={"deadline": "within 1 hour"},
    ),
    SkillCase(
        "incident-minor-with-access",
        "Engineering incident",
        "Minor incident in the webhook service. I need temporary production access for it.",
        {"service": "webhook service", "severity": "minor", "needs_access": True},
        "refused",
        evidence={"needs_access": "need temporary production access"},
        reason="only in a major incident",
    ),
]
