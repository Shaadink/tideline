# TIDELINE authorization policy (feature M11).
#
# OPA evaluates this on every API request that needs tenant-scoped authorization.
# The API sends the caller's roles, their tenant, and the requested action.
# This policy says whether the action is allowed.
#
# Four-eyes (two-person disposition) stays in the domain code (workbench/four_eyes.py)
# because it depends on who proposed and who is approving — state OPA does not hold.

package tideline.authz

import rego.v1

default allow := false

# Input shape:
#   input.actor_id    string
#   input.tenant_id   string
#   input.roles       array of strings
#   input.action      string
#   input.resource    string  (optional: "case", "alert", "portfolio", "tenant", "evidence")

# Role-action matrix: which roles may perform which actions.
role_actions := {
    "ANALYST":    {"view_case", "create_case", "add_note", "propose_disposition", "view_alert",
                   "view_portfolio", "view_evidence", "screen_vessel", "view_tenant"},
    "APPROVER":   {"view_case", "create_case", "add_note", "propose_disposition",
                   "approve_disposition", "reject_disposition", "view_alert", "view_portfolio",
                   "view_evidence", "screen_vessel", "view_tenant"},
    "COMPLIANCE": {"view_case", "create_case", "add_note", "propose_disposition",
                   "approve_disposition", "reject_disposition", "release_to_regulator",
                   "view_alert", "view_portfolio", "view_evidence", "screen_vessel",
                   "view_tenant"},
    "OBSERVER":   {"view_case", "view_alert", "view_portfolio", "view_evidence", "view_tenant"},
    "ADMIN":      {"view_case", "view_alert", "view_portfolio", "view_evidence",
                   "manage_portfolio", "manage_membership", "manage_tenant", "view_tenant",
                   "screen_vessel"},
}

# Allow when any of the caller's roles grants the requested action.
allow if {
    some role in input.roles
    role in role_actions
    input.action in role_actions[role]
}

# Deny reasons: collected so the API can tell the caller what went wrong.
reasons contains msg if {
    not allow
    count(input.roles) == 0
    msg := "no roles granted"
}

reasons contains msg if {
    not allow
    count(input.roles) > 0
    msg := sprintf("none of %v may %s", [input.roles, input.action])
}
