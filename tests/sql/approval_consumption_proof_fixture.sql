-- Disposable fixture for the isolated PostgreSQL acceptance runner only.
BEGIN;

-- Give the proof its own tables, separate from the application schema.
CREATE SCHEMA approval_consumption_proof;

-- Model one synthetic approver whose authority can change per exact scope.
CREATE TABLE approval_consumption_proof.scope_grants (
    scope text PRIMARY KEY,
    active boolean NOT NULL
);

-- Only a consumed approval has an execution reference.
CREATE TABLE approval_consumption_proof.approvals (
    approval_id uuid PRIMARY KEY,
    state text NOT NULL,
    execution_id uuid UNIQUE,
    authority_scope text REFERENCES approval_consumption_proof.scope_grants (scope),
    CHECK (
        (state IN ('approved', 'revoked') AND execution_id IS NULL)
        OR (state = 'consumed' AND execution_id IS NOT NULL)
    )
);

-- Allow one consumption event per approval. The named constraint lets the
-- rollback test verify that the database rejected the intended audit write.
CREATE TABLE approval_consumption_proof.consumption_events (
    approval_id uuid PRIMARY KEY
        REFERENCES approval_consumption_proof.approvals (approval_id),
    execution_id uuid NOT NULL UNIQUE,
    event_type text NOT NULL,
    CONSTRAINT proof_consumption_event_type CHECK (event_type = 'consumed')
);

-- Give each proof scenario an independent approval row.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES
    ('11111111-1111-4111-8111-111111111111', 'approved'),
    ('22222222-2222-4222-8222-222222222222', 'approved'),
    ('66666666-6666-4666-8666-666666666666', 'approved'),
    ('77777777-7777-4777-8777-777777777777', 'approved'),
    ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'approved');

-- Keep the control and revocation scenarios independent.
INSERT INTO approval_consumption_proof.scope_grants (scope, active)
VALUES ('control-scope', true), ('revocation-scope', true);

-- Bind each approval to the exact grant checked during consumption.
INSERT INTO approval_consumption_proof.approvals (approval_id, state, authority_scope)
VALUES
    ('dddddddd-dddd-4ddd-8ddd-dddddddddddd', 'approved', 'control-scope'),
    ('eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee', 'approved', 'revocation-scope');

-- Isolate committed approvals used by the three reader-boundary fault cases.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES
    ('10000000-0000-4000-8000-000000000001', 'approved'), -- Missing reported result.
    ('10000000-0000-4000-8000-000000000002', 'approved'), -- Wrong reported execution.
    ('10000000-0000-4000-8000-000000000003', 'approved'); -- Unavailable verification.

-- Keep the start-only control separate from the post-commit close-error scenario.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES
    ('30000000-0000-4000-8000-000000000001', 'approved'), -- Normally acknowledged start.
    ('30000000-0000-4000-8000-000000000002', 'approved'); -- Saved start with close error.

-- Separate pre-commit rollback from confirmation loss after a real start commit.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES
    ('30000000-0000-4000-8000-000000000003', 'approved'), -- Start INSERT is rolled back.
    ('30000000-0000-4000-8000-000000000004', 'approved'); -- Start commit stays saved.

-- A lost consumption acknowledgement must never release a start delivery.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000005', 'approved'); -- Separate prerequisite case.

-- Normal consumption confirmation does not excuse failed independent verification.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES
    ('30000000-0000-4000-8000-000000000006', 'approved'), -- Missing delivered evidence.
    ('30000000-0000-4000-8000-000000000007', 'approved'), -- Wrong delivered audit ID.
    ('30000000-0000-4000-8000-000000000008', 'approved'); -- Unavailable observation.

-- Confirmed consumption must not release a start for another execution.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000009', 'approved'); -- Separate reference case.

-- A rejected consumption audit must roll back this separate attempted claim.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000010', 'approved'); -- Rollback-before-start case.

-- Commit revocation before the one rejected claim in this separate start proof.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000011', 'approved'); -- Revoked-before-claim case.

-- Saved policy/binding evidence must not release this approval after failed delivery.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000012', 'approved'); -- Binding-close gate case.

-- Both policy/binding INSERTs roll back before this approval can be claimed.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000013', 'approved'); -- Pair-rollback gate case.

-- Keep matching and mismatched post-start item comparisons on separate approvals.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES
    ('30000000-0000-4000-8000-000000000014', 'approved'), -- Matching item 1.
    ('30000000-0000-4000-8000-000000000015', 'approved'); -- Item 2 against saved item 1.

-- Missing post-start lookup evidence must not revive this spent approval.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000016', 'approved'); -- Empty-result case.

-- A reader-boundary exception must leave this separate consumed approval spent.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000017', 'approved'); -- Reader-error case.

-- Malformed candidate input must not revive this separately spent approval.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000018', 'approved'); -- Boolean-item case.

-- An unsupported delivered binding format must not revive this spent approval.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000019', 'approved'); -- Format-version case.

-- Valid format with an unrelated policy reference must leave this ticket spent.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000020', 'approved'); -- Policy-reference case.

-- A boolean delivered item must not be accepted as integer item 1 after start.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000021', 'approved'); -- Delivered-item type case.

-- Multiple delivered copies must not revive this separately spent approval.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000022', 'approved'); -- Ambiguous-result case.

-- Successful cardinality must still distinguish item matching from item mismatch.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES
    ('30000000-0000-4000-8000-000000000023', 'approved'), -- Singleton matching item.
    ('30000000-0000-4000-8000-000000000024', 'approved'); -- Singleton mismatched item.

-- Reserve a separate approval for a matching binding followed by final policy DENY.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000025', 'approved');

-- Reserve a separate approval for the final evaluator exception.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000026', 'approved');

-- Reserve a separate approval for final policy ALLOW.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000027', 'approved');

-- Reserve a separate approval for lost completion acknowledgement.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000028', 'approved');

-- Reserve a separate approval for completion transaction rollback.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000029', 'approved');

-- Reserve a separate approval for the completion close-report failure.
INSERT INTO approval_consumption_proof.approvals (approval_id, state)
VALUES ('30000000-0000-4000-8000-000000000030', 'approved');

COMMIT;
