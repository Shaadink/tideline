# Tests for the TIDELINE authorization policy.

package tideline.authz_test

import rego.v1

import data.tideline.authz

test_analyst_can_view_case if {
    authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["ANALYST"], "action": "view_case"}
}

test_analyst_cannot_approve if {
    not authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["ANALYST"], "action": "approve_disposition"}
}

test_approver_can_approve if {
    authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["APPROVER"], "action": "approve_disposition"}
}

test_observer_can_view if {
    authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["OBSERVER"], "action": "view_case"}
}

test_observer_cannot_create if {
    not authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["OBSERVER"], "action": "create_case"}
}

test_admin_can_manage_portfolio if {
    authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["ADMIN"], "action": "manage_portfolio"}
}

test_admin_cannot_approve if {
    not authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["ADMIN"], "action": "approve_disposition"}
}

test_compliance_can_release if {
    authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["COMPLIANCE"], "action": "release_to_regulator"}
}

test_no_roles_denied if {
    not authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": [], "action": "view_case"}
}

test_no_roles_gives_reason if {
    "no roles granted" in authz.reasons with input as {"actor_id": "u1", "tenant_id": "t1", "roles": [], "action": "view_case"}
}

test_unknown_action_denied if {
    not authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["ANALYST"], "action": "delete_everything"}
}

test_multi_role_union if {
    authz.allow with input as {"actor_id": "u1", "tenant_id": "t1", "roles": ["ANALYST", "ADMIN"], "action": "manage_portfolio"}
}
