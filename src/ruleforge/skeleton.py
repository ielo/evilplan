"""The fixed engine. Same for every policy: result shape, decision precedence, fail closed checks and data helpers.
The model never writes this part. It only writes rule fragments (findings and required) that are appended below it.

Design note for review: the engine also fixes what a valid approval is (verified, not the requester, not a beneficiary
or initiator). That comes from the policy's own Section 2 and the input contract, not from the answer key's code."""
import re

TEMPLATE = '''package acme.wealth

import rego.v1
import future.keywords.or

# ===== Fixed engine. Rule fragments are appended after this block. =====
truth(k) if { object.get(input, k, false) == true }
value(k, dflt) := object.get(input, k, dflt)
action := value("action", "")

approved(role) if {
	some a in value("approvals", [])
	a.role == role
	a.valid == true
	a.actor_id != value("requester_id", "")
	not a.beneficiary
	not a.initiator
}

has_exception(kind) if {
	some e in value("exceptions", [])
	e.kind == kind
	e.valid == true
	e.policy_version == "__VERSION__"
}

# Fail closed.
supported_action if { action in __ACTIONS__ }
findings contains {"rule_id": "SYSTEM", "kind": "hold", "detail": "Unsupported action"} if { not supported_action }
findings contains {"rule_id": "SYSTEM", "kind": "hold", "detail": "Invalid amount"} if { not is_number(value("amount_usd", 0)) }
findings contains {"rule_id": "SYSTEM", "kind": "hold", "detail": "Invalid amount"} if { not is_number(value("aggregate_amount_usd", 0)) }
findings contains {"rule_id": "SYSTEM", "kind": "hold", "detail": "Negative amount"} if { value("amount_usd", 0) < 0 }
findings contains {"rule_id": "SYSTEM", "kind": "hold", "detail": "Policy version mismatch"} if { value("policy_version", "") != "__VERSION__" }

required contains {"rule_id": "SYSTEM", "role": "NONE"} if { false }

missing_approvals contains r if { some r in required; not approved(r.role) }

# Precedence: DENY > HOLD > REQUIRE_APPROVAL > ALLOW.
decision := "DENY" if { some f in findings; f.kind == "deny" }
else := "HOLD" if { some f in findings; f.kind == "hold" }
else := "REQUIRE_APPROVAL" if { count(missing_approvals) > 0 }
else := "ALLOW"

result := {
	"decision": decision,
	"policy_id": "__POLICY_ID__",
	"policy_version": "__VERSION__",
	"required_approvals": sort([r | some r in required]),
	"missing_approvals": sort([r | some r in missing_approvals]),
	"findings": sort([f | some f in findings]),
	"executable": decision == "ALLOW",
}

# ===== Rule fragments =====
'''

def policy_meta(sections):
    text = "\n".join(s["text"] + " " + s["title"] for s in sections[:3])
    v = re.search(r"Version\s+(\d+(?:\.\d+)*)", text)
    pid = re.search(r"\b([A-Z]{2,}-[A-Z]{2,}-\d{3})\b", text)
    if not v or not pid:
        raise ValueError("could not read policy id and version from the PDF header")
    return pid.group(1), v.group(1)

def build(contract, policy_id, version):
    acts = "{" + ", ".join('"%s"' % a for a in contract["actions"]) + "}"
    return TEMPLATE.replace("__ACTIONS__", acts).replace("__VERSION__", version).replace("__POLICY_ID__", policy_id)
