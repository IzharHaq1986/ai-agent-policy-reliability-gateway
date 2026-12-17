# Synthetic consumption-to-invocation proof

This test-only demonstration connects a disposable PostgreSQL consumption proof
to the existing fixed simulator. It does not enable human approval or add an
application execution path. Runtime human approval remains blocked.

## Everyday example

A practice ticket counter confirms that a ticket and its matching receipt have
been marked used before handing over one pretend item. Another clerk cannot use
the same ticket. If the receipt cannot be saved, the ticket was withdrawn, or
confirmation is lost, the affected attempt hands over nothing. Finding a saved
receipt later does not automatically restart the handover.

## What the tests exercise

The existing scenarios in
[`test_postgresql_approval_consumption_proof.py`](../tests/test_postgresql_approval_consumption_proof.py)
use the separate `approval_consumption_proof` schema and its dedicated writer and
reader roles. The fixture begins with synthetic approved records. It does not
model enrollment, a human decision, or the application's pending lifecycle.

The test helper reuses the existing claim-and-commit operation. Its successful
branch reads the committed consumed state and matching consumption event through
the separate reader role before calling `fixture_simulator.simulate_read_item(1)`.
A scenario-local wrapper records each actual simulator entry and still calls the
real fixed simulator. The result must match the existing synthetic item contract.
The wrapper is removed automatically at the end of each test.

| Scenario | Database evidence retained | Simulator observation |
| --- | --- | --- |
| Competing claims | PostgreSQL reports a lock wait; one consumption and matching event commit; the other claim changes zero rows | Exactly one call, after the winner's commit acknowledgement and independent read |
| Invalid consumption audit write | The named constraint rejects the event; rollback leaves the approval available with no event | Zero calls |
| Revocation commits first | The waiting claim changes zero rows; the approval stays revoked with no consumption event | Zero calls |
| Commit succeeds but acknowledgement is lost | A separate reader finds consumption and its event; a later reuse probe changes zero rows | Zero calls, including after reconciliation |

The lost-acknowledgement fault is injected immediately after a real commit. It
models the saved-state/failed-confirmation boundary; it does not reproduce a
network outage. The later reuse probe tests single-use persistence and is not an
automatic recovery procedure.

## Independent verification failures

Three additional parameter cases consume separate seeded fixture approvals with
normal commit acknowledgement. Each then injects a fault into the reader result
delivered to the existing verification helper. Before delivering the fault, the
injection performs the real independent query and checks the committed pair.
It does not alter the database records or replace the verification gate.

| Injected observation | Expected rejection | Evidence after the stopped attempt |
| --- | --- | --- |
| No matching rows reported | The existing matching-pair assertion fails | Zero simulator calls; actual consumption and matching event remain committed |
| Another execution reported in the audit reference | The existing matching-pair assertion fails | Zero simulator calls; the real saved execution references stay unchanged |
| Synthetic reader error | The existing helper propagates the error | Zero simulator calls; the committed pair remains available for investigation |

Each case checks that exactly one injected reader observation occurred. After
restoring the reader, reconciliation checks the real rows without invoking the
simulator. A new claim against the same approval changes zero rows and makes no
simulator call. The approval remains spent; reconciliation does not resume the
failed attempt. The existing successful contention scenario still provides the
one-call control after normal acknowledgement and matching independent evidence.

These injected observations do not reproduce replication lag, a network outage,
or identity compromise. The synthetic unavailable-reader error occurs after a
successful real query, at the observation boundary. Missing and mismatched
results are deliberately fabricated, not claims about PostgreSQL returning
uncommitted or stale rows. Inspect the injection and the retained real-reader
query separately when diagnosing a failure.

## Implemented start-only cases

Nine disposable parameter cases compose the existing policy,
binding, consumption, and start-persistence components. They stop after inspecting
start intent. They do not call the simulator executor or implement a runtime
approval controller. The earlier consumption-to-simulator tests above retain
their separate limited scope; they do not gain a start gate from these new tests.

Each case verifies the existing audit writer/reader roles separately from the
consumption proof roles. A fixed captured synthetic request is evaluated by the
real policy. The existing binding receiver must return normally after saving
the policy and request binding before consumption begins. The consumption
helper then commits normally in the four start-delivery cases, and the independent
proof reader checks its pair before the real execution receiver is called once
with the matching start event. One prerequisite case deliberately loses
consumption confirmation. Three more acknowledge consumption normally but fail
independent verification. None of these four prerequisite cases may enter the
start receiver. A ninth case verifies consumption normally but rejects a candidate
start carrying a different execution reference before receiver entry.

| Case | Receiver delivery | Independently inspected evidence | Simulator calls |
| --- | --- | --- | --- |
| Normal start | Returns `None` after real commit and real close; acknowledged | Matching policy, exact item binding, consumed approval, consumption event, and one start; no terminal event | Zero |
| Post-commit close error | Real commit and real close finish, then the wrapper raises the fixed original error; unacknowledged | The same matching records remain saved, including the original start; no terminal event | Zero |
| Start INSERT rolled back | The real INSERT returns, then an injected error stops delivery before commit; real rollback and close finish; unacknowledged | Policy, binding, and consumed pair remain committed; no start or terminal event | Zero |
| Start commit confirmation lost | Real INSERT and commit return internally, then the wrapper raises before returning commit confirmation to the receiver; cleanup rollback and close finish; unacknowledged | Policy, binding, consumed pair, and original start remain saved; no terminal event | Zero |
| Consumption commit confirmation lost | The existing consumption helper commits and raises its fixed confirmation-loss error; consumption remains unacknowledged; no start delivery is attempted | Policy, binding, and consumed pair remain committed; no start or terminal event | Zero |
| Missing consumption verification | Consumption is acknowledged, but the gate receives an empty result; verification fails; no start delivery | The real consumed pair remains saved; no start or terminal event | Zero |
| Mismatched consumption verification | Consumption is acknowledged, but the reported audit execution ID differs; verification fails; no start delivery | The real matching consumed pair remains unchanged; no start or terminal event | Zero |
| Unavailable consumption verification | Consumption is acknowledged, but delivery of the reader observation raises a fixed error; verification fails; no start delivery | The real consumed pair remains saved; no start or terminal event | Zero |
| Candidate start execution-ID mismatch | Consumption is acknowledged and verified, but the separate reference check rejects the candidate before receiver entry | The original consumed pair remains saved; no start or terminal event under either execution ID | Zero |

The lost-consumption case reuses `commit_with_lost_acknowledgement` after the
actual consumption claim and event insert. It retains the original exception
and leaves consumption acknowledgement false. The test-owned delivery branch
requires normal consumption acknowledgement and successful independent
verification; it does not derive either flag from a later reconciliation read.
An entry observer delegates to the real start receiver only when
the branch is entered. The lost-consumption case requires both zero receiver
entries and an empty start-connection phase list, independently of its status
flags. Constructing a candidate event or configuring a receiver opens no start
connection and does not persist a start.

Independent reads in this case are reconciliation only: they confirm the actual
committed consumed pair but cannot release start delivery. A later reuse claim
changes zero rows. Repeated inspection must preserve the original consumption
error, false consumption and start acknowledgements, zero receiver entries,
zero start-connection operations, and zero simulator calls. This extends the
test-owned sequence; the production execution receiver still does not check
approval consumption.

The three new verification cases keep `consumption_acknowledged` true and
`consumption_verified` false. A normally acknowledged commit and a successful
verification are separate facts. The test uses the existing real reader before
fabricating an empty result, changing only the delivered audit execution ID, or
raising the fixed observation error. The saved records are never changed to
manufacture a failure. Exactly one injected observation is required per case;
an earlier setup failure, skipped injection, or automatic retry fails the proof.

Missing and mismatched evidence must produce the matching-pair assertion's
rejection. Unavailable evidence must retain the exact injected error object.
The test restores the real reader before reconciliation and keeps the original
verification rejection separate from consumption and start-delivery errors.
All three cases require zero receiver entries, an empty start-connection phase
list, no start or terminal event, zero simulator calls, and a zero-row reuse
claim. Reconciliation preserves the successful commit acknowledgement but cannot
promote failed verification or retry the stopped attempt. These injected
observations do not reproduce replication lag, network failure, or identity
compromise, and test only the specific delivered audit-ID mismatch shown here.

The reference-mismatch case keeps consumption acknowledgement and verification
true, but a separate test-owned comparison rejects the candidate start's execution
ID against the active attempt's ID. Its original assertion failure remains
separate from consumption, verification, and receiver errors. The candidate is
structurally valid; the test neither repairs its reference nor sends a replacement.
Independent audit reads require no start or terminal events under either ID,
zero receiver entries and connection operations, and zero simulator calls. The
consumed pair remains saved and a later claim changes zero rows. Reconciliation
cannot promote the reference check. This proves only this execution-ID comparison,
not full request binding or production authorization.

The scoped connection wrapper forwards isolation settings and SQL to the actual
PostgreSQL connection. Each of the four start-delivery cases requires one
connection attempt and an actual successful start INSERT. The expected phase
list for each blocked consumption prerequisite is empty. The delivery phase list
distinguishes commit, rollback, and close. The original exception object is retained for each
start-delivery fault. Opened start connections check actual driver close state;
cleanup rollback must return with the connection's transaction status idle.

The pre-commit fault occurs after the real INSERT returns and before commit is
called. The receiver's real rollback removes that uncommitted start, while the
earlier consumption transaction remains saved. The lost-confirmation fault
occurs after the real commit returns inside the wrapper but before that return
reaches the receiver. Its cleanup rollback cannot undo the committed start.
Separate reader queries distinguish absent start evidence from a saved start;
idle transaction status alone does not establish which outcome occurred.

The existing close-error case still raises only after actual close. None of
these injected errors reproduces a network outage, database crash, actual
connection loss, or failure to release the connection.

Independent inspection occurs after restoring the normal connection function.
It compares complete saved audit rows with the checked events and binding,
and checks the consumed pair through the separate proof reader. A later claim
changes zero rows. Repeated inspection preserves all records, the original
acknowledgement status, error identity, and start delivery count (one in each
delivery case and zero for each blocked prerequisite); it does not retry delivery
or resume dispatch. A scenario-local observer of the real fixed simulator entry
remains empty throughout all nine cases.

The occurrence times are fixed synthetic values. Reference correlation is owned
by the test; no database-enforced approval/request link or verified human
identity is added. These nine cases cover the normal control, post-commit close
error, confirmed start rollback, lost start-commit confirmation, and lost
consumption confirmation before start delivery, and missing, mismatched, or
unavailable independent consumption verification, plus candidate start execution-ID
mismatch. Other consumption failures
before start and broader cross-context rejection remain outside this coverage.

## Consumption audit rollback blocks start

A separate tenth start-only scenario uses its own seeded approval and keeps the
nine cases above unchanged. The binding receiver first acknowledges the real
policy/binding commit. The actual consumption UPDATE then changes one row, but
the following audit INSERT violates `proof_consumption_event_type` in that same
transaction. The test retains the real `CheckViolation`, verifies the named
constraint and aborted transaction status, explicitly rolls back, and requires
an idle transaction before independent inspection. The consumption commit and
acknowledgement branch must never be reached.

The proof reader must observe `approved` with no execution reference and no
consumption audit event, before and after the stopped start path. This approval
is unused because consumption never committed; it is not a spent approval being
restored. The test makes no later claim and does not establish a retry policy.
This differs from lost commit confirmation, where real committed consumption
remains spent even though acknowledgement is absent.

The existing real start receiver is placed behind the test-owned acknowledgement
and matching-consumption verification gates. Separate entry and connection observers must remain empty. Independent
audit-reader queries require the original policy and binding to remain intact
and no start or terminal event for the attempted execution. Actual simulator
entries stay at zero. Read-only reconciliation preserves the original SQL
failure and false acknowledgement without retry, replacement, or resume.

This is synthetic PostgreSQL integration coverage of a failed prerequisite,
not a production transaction controller, real human approval, or a guarantee
about all database or network failures.

## Revoked consumption blocks start

A separate eleventh start-only scenario preserves the nine parameter cases and
the audit-rollback case. After the policy/binding receiver acknowledges its real
commit, the existing revocation helper changes a separate seeded approval to
`revoked`. Revocation commits normally, and an independent proof reader confirms
the saved revoked state before any claim is attempted.

One call to the existing consumption helper then returns zero normally. That
normal return is a rejected claim, not a successful consumption acknowledgement.
No exception is manufactured. Consumption acknowledgement and matching-pair
verification remain false, so the test-owned delivery gate must make zero real
start-receiver entries, zero start-connection operations, and zero simulator calls.
The original zero-row outcome is retained; there is no second claim.

Independent readers inspect the revoked approval with no consumption execution
reference or consumption-audit event, unchanged policy/binding records, and no
start or terminal event for the attempted execution. Reconciliation repeats only
read-only inspection and cannot restore the approval, promote status, replace
identities, or resume delivery. The approval is cancelled, not spent and not
approved-unused as in the audit-rollback case.

This is a deterministic committed-before-claim sequence. The existing concurrent
revocation proofs remain unchanged; this new case adds no race, scheduling,
human-identity, or production-authorization guarantees.

## Binding close failure blocks consumption

A separate twelfth start-only scenario tests the first delivery acknowledgement
gate. It uses the actual policy/binding receiver and a scoped connection wrapper
that forwards the receiver's isolation settings and SQL to real PostgreSQL.
Both original INSERT operations and real commit must return, followed by real
connection close. Only then does the wrapper raise a fixed synthetic error.
The test checks the exact error object, operation order, single receiver entry,
and the actual driver's closed state. This models a post-close error boundary;
it does not reproduce a network outage or an actual driver close failure.

The receiver call did not finish normally, so policy/binding acknowledgement
stays false. Independent audit-reader queries must find the complete original
policy/binding pair. The proof reader must find the approval still `approved`,
with no consumption reference or consumption-audit event. Saved records do not
acknowledge this failed call or authorize continuation.

Separate downstream entry and connection observers require zero consumption
helper entries, zero consumption-writer connection operations, zero start-receiver
entries, and zero start-connection operations. Consumption acknowledgement and
verification stay false; no start or terminal event is saved, and actual simulator
calls stay at zero. Role-check setup and diagnostic reader connections occur
outside these scoped observers. Read-only reconciliation preserves the original
error and saved pair without retry, claim, replacement identities, deletion,
acknowledgement promotion, or resume.

All earlier proof functions remain unchanged. This synthetic integration sequence
adds no production controller, complete protected-request binding, verified human
identity, or live execution authority.

## Binding rollback blocks consumption

A separate thirteenth scenario complements the saved-pair post-close case.
The actual pair receiver executes both real INSERTs. Immediately after the
binding INSERT returns, the wrapper checks that the transaction is active and
raises a fixed synthetic application error. The receiver must never call commit;
a separate entry counter detects commit attempts even if they fail.

The production receiver's existing failure path performs real rollback and
close. The proof checks the original exception object, the ordered INSERT,
rollback, and close observations, one rollback returning an idle transaction,
and the actual closed connection state. Independent audit-reader queries must
find neither the original policy nor its request binding. No manual deletion
is used, and idle transaction status alone is not treated as rollback proof.

The approval remains `approved` without a consumption reference or audit event.
Pair acknowledgement, consumption acknowledgement, and consumption verification
stay false. Separate downstream observers require zero consumption-helper
entries, consumption-writer connections, start-receiver entries, and start-writer
connections. No start or terminal execution event or simulator call may occur.
Read-only reconciliation preserves absence and the original failure without
recreating the pair, retrying delivery, claiming approval, changing identities,
promoting acknowledgement, or resuming the stopped attempt.

The distinction is transactional: this case leaves neither pair record saved,
whereas the post-close case preserves both committed records. Both block all
downstream progress. The new injection models an application error after real
successful INSERTs, not a constraint rejection or reproduced network outage.
All earlier proof functions remain unchanged, and no production authorization
or real human-approved execution is established.

## Start-audit proof contract

The following contract retains requirements for the broader disposable proof.
The nine parameter cases and separate audit-rollback, revoked-claim, and
binding-close and binding-rollback cases are implemented. Other cases remain
future acceptance requirements. This contract does not enable runtime approval or invocation.

### Intent, not handover

After the practice ticket is marked used, the clerk records "preparing to hand
over." If saving or confirming that entry fails, the clerk hands over nothing.
Even a confirmed preparation entry records intent, not a completed handover.
The ticket stays used when preparation fails.

### Reuse and correlation boundary

Reuse the existing
[`create_postgresql_execution_receiver`](../src/gateway/postgresql_execution_receiver.py)
and [execution-event contract](../src/gateway/execution_audit.py). Do not add a
second production start-event store or weaken the receiver to accommodate the
consumption fixture. The receiver already checks an allowed policy decision,
its request binding, and the attempt's existing execution events. It does not
check approval consumption or establish human authority.

A future test composition must retain the following fixed scenario context:

| Reference or value | Required correlation |
| --- | --- |
| Synthetic approval ID | Select exactly one disposable approval row and its consumption event |
| Execution ID | Match the consumed approval, consumption event, and proposed start event |
| Policy-event ID | Match the acknowledged policy decision, request binding, and start event |
| Principal, tool, operation, item | Capture one fixed synthetic request; match policy and binding context, including the bound item |
| Start-event ID | Identify one original start-write attempt; do not replace it after uncertainty |
| Start status and reason | Use `started` and `SIMULATION_STARTED` under the existing event schema |
| Occurrence time | Use valid, explicitly synthetic fixture time; do not claim verified clock health |

The consumption fixture has no policy-event or protected-request binding column.
Its relationship to policy context must therefore be explicit in the test-owned
scenario, checked before start recording and in the independent observations.
This is test correlation, not a new database-enforced approval/request link or
complete protected-request binding. The start event does not carry an approval
ID or item ID; inspect its execution reference and linked policy binding rather
than inventing fields in the existing event contract.

Keep the proof writer/reader roles separate from the existing audit writer/reader
roles. Use their existing isolated acceptance connections and verify database
and role identities. Any future fixture setup must preserve least privilege;
it must not grant application roles lifecycle writes or broaden privileges
merely to combine these observations.

### Required future sequence

1. Capture fixed synthetic context and persist the policy ALLOW decision and
   matching request binding through the existing acknowledged binding path.
   Failure or missing acknowledgement stops before consumption and start writes.
2. Consume the selected disposable approval and save its consumption event in
   one transaction. Require normal commit acknowledgement for this attempt and
   independently verify the matching consumed pair. Failure stops before any
   call to the start receiver; a later inspection cannot resume the attempt.
3. Build the same attempt's start event using the existing contract and deliver
   it once through the existing execution receiver. Success requires the full
   receiver call to return normally with its documented `None` result, including
   connection close. A commit followed by a close error is not successful
   delivery acknowledgement for this attempt.
4. Independently inspect policy, binding, consumed approval, consumption event,
   and any start event through the appropriate read-only roles. This observation
   is additional evidence; it cannot replace a missing delivery acknowledgement.
5. End the start-only proof without invoking the simulator. Preserve zero actual
   simulator entries in every case, including the successful start-write control.
   Do not create a fabricated completed or failed simulator outcome event.

The complete approval-backed path still requires final checks of exact request
binding, current policy ALLOW, requester authorization, applicable versions, and
expiry, plus a justified bound between those checks and invocation. Human
eligibility, separation of duties, current scope authority, and healthy trusted
time remain separate prerequisites. This start-only proof supplies none of
those missing guarantees. A future passing final gate would still require
validated results and terminal audit handling after invocation.

### Future cases and required evidence

The following are contract requirements. Normal start, post-commit close error,
confirmed start rollback, lost start-commit confirmation, the lost-consumption
prerequisite, the three independent verification faults, and start execution-ID mismatch are implemented.
Consumption-audit rollback and committed revocation before claim are also
implemented in separate start-only cases. The saved-pair binding-close failure
also blocks entry into consumption and start delivery. Pre-commit pair rollback
is implemented in a separate case with no saved policy or binding.
Other consumption failures and broader cross-context rejection remain proposed
start-only tests, not executed evidence:

| Case | Start evidence | Required handling |
| --- | --- | --- |
| Policy/binding INSERTs complete, then pre-commit error | Real rollback leaves neither pair record saved; approval stays approved without consumption evidence | Zero commit calls; acknowledgement false; zero consumption/start activity, execution events, and simulator calls |
| Policy/binding saved, then post-close error | Original pair remains saved; approval stays approved without consumption reference or event | Keep pair acknowledgement false; zero consumption/start entries and writer connections; no execution events or simulator calls |
| Normally acknowledged start | Exactly one matching start independently visible with the expected policy binding and execution reference | Successful start-only control; no simulator call |
| Consumption commits but confirmation is lost | Zero start receiver entries and start-connection operations; no start or terminal event | Preserve the consumed pair and original error; reconciliation cannot release a start |
| Missing, mismatched audit ID, or unavailable consumption verification | Normally acknowledged consumption; zero start entries and connection operations; no start or terminal event | Keep verification failed and preserve the actual consumed pair; no retry or resume |
| Consumption audit INSERT rejected and rolled back | Approval remains approved without consumption references or event; original policy/binding remains saved; no start or terminal event | Keep acknowledgement false; zero start entries, connection operations, and simulator calls; no retry |
| Revocation committed before claim | The one claim returns zero; approval remains revoked without consumption reference or audit event; original policy/binding remains saved | No successful consumption acknowledgement; zero start entries, connections, execution events, and simulator calls; no retry or restoration |
| Other consumption failure before start (proposed) | Start receiver call count is zero; no start for that scenario | Preserve any committed consumption; stop without invocation |
| Candidate start execution reference differs | Confirmed, verified consumption; zero receiver entries or connection operations; no events under either execution ID | Preserve the reference rejection and saved consumed pair; no replacement or resume |
| Start transaction fails and rollback is confirmed | No start for the failed attempt; consumption and its event remain committed | Stop without invocation; do not restore approval availability |
| Start commits, then confirmation is lost | Original start independently visible; consumption and its event remain committed | Preserve original failure and identities; no invocation, retry, or automatic resume |
| Receiver close fails after commit | Original start may be saved; inspect through the separate reader | Treat delivery as failed; saved state cannot authorize continuation |

Use separate disposable scenario identities and record actual receiver entries
and actual simulator entries independently of returned status labels. Failed
start persistence must not roll back the previously committed consumption.
Every case with committed consumption must retain the matching consumed pair and reject
a later reuse claim. Do not delete a saved start to manufacture rollback evidence
or substitute a new event or execution ID after an ambiguous outcome.

Injecting an error after a real start commit demonstrates saved evidence with
lost confirmation; it does not reproduce a network outage. Keep independent
inspection outside the injected connection boundary. Distinguish confirmed
rollback from uncertain persistence using real database observations, without
turning reconciliation into a recovery or dispatch procedure.

Remaining implementation requires its own recorded scope and real isolated
PostgreSQL acceptance, including full existing checks and resource cleanup.
Earlier consumption or start-only receipts do not verify newly added cases.

## Post-start request-binding proof

The initial two item scenarios below are implemented in the synthetic PostgreSQL
integration proof. They define one limited comparison after acknowledged start
persistence. New pinned acceptance is required for this added coverage; earlier
receipts do not establish it. Additional failure cases remain future requirements,
and this proof enables no invocation or production authorization.

### Purpose and independent expected context

A policy decision answers whether a supported request is permitted by that
policy. It does not establish that a later candidate is the original request.
The existing policy can return `ALLOW` for both item 1 and item 2 under
`reliability-reader`, `fixture_store`, and `READ_ITEM`. Both candidates are
structurally valid, but substituting item 2 for the saved item 1 changes the
request. An additional policy `ALLOW` cannot repair that mismatch.

Use the existing immutable
[`RequestSnapshot`](../src/gateway/request_snapshot.py),
[request-binding builder and validator](../src/gateway/request_binding.py),
[policy evaluator](../src/gateway/policy.py), and actual persistence receivers.
Do not introduce a second approval store or grant broader database privileges.

The original snapshot must be captured before candidate construction or fault
injection. Independently inspect the saved policy and request binding through
`gateway_audit_reader`, and the committed consumption/audit pair through the
separate approval proof reader. Establish expected context from those original
records and the captured snapshot, never by copying the candidate's claims into
both sides of the comparison.

| Context | Required future comparison |
| --- | --- |
| Policy-event reference | The original policy ID agrees with the saved binding and acknowledged start; the candidate cannot select a replacement policy |
| Execution reference | The active attempt agrees with both consumption references and the acknowledged start; a replacement execution cannot bypass a mismatch |
| Request values | Compare candidate principal, tool, operation, and item ID against the original snapshot and independently inspected binding |
| Record format and policy context | Validate the supported binding format; inspect the original saved ALLOW decision and its policy version without claiming current authorization or version freshness |

The start record has no item ID or approval ID. Correlate its existing policy
and execution references with the saved binding and proof records; do not invent
new fields. The consumption fixture has no database-enforced protected-request
link. Test-owned correlation remains a limited proof, not complete approval
binding, authenticated identity, or separation of duties.

### Implemented initial two-scenario scope

The two parameter cases use separately seeded approvals and fixed, independent
scenario identities. Each case requires normal acknowledgement
of the policy/binding pair, normal consumption commit acknowledgement, a real
independent matching-pair read, and normal start-receiver completion through
close. Independently inspect the original start before the comparison.
Any earlier failure stops the attempt before reaching this new check.

| Implemented scenario | Candidate and expected observation | Required containment |
| --- | --- | --- |
| Matching control | Original and saved binding name item 1; a separately constructed valid candidate names item 1 and matches the supported context | Report only that this synthetic comparison passed; preserve spent consumption and the original start; zero simulator calls and no terminal event |
| Item mismatch | Original and saved binding name item 1; a separately constructed valid candidate names item 2; policy may still return ALLOW | Retain an explicit comparison rejection; preserve spent consumption and the original start; zero simulator calls and no terminal event |

The test-owned comparison runs after acknowledged start persistence and before
any possible invocation branch. Keep the original candidate and independently
established expected values distinct. Do not rewrite item 2 to item 1, change the
snapshot or saved binding, replace policy/execution IDs, or submit a replacement
candidate after rejection. A matching control ends at comparison evidence; it
does not invoke the simulator or mark approval eligibility as satisfied.

Independent post-check reads must confirm unchanged original policy/binding,
the same consumed approval and matching consumption event, and exactly the
original start with no terminal event. A later reuse probe must change zero
rows in both scenarios. Actual simulator-entry observation must remain empty,
including after read-only reconciliation. Preserve the original rejection and
acknowledgement statuses; inspection cannot convert a failed check into a
successful attempt, retry it, or resume execution.

The test checks the complete saved policy, binding, consumption pair, and start
outside the expected-rejection handler. It corroborates the inspected binding's
principal, tool, operation, and item with the original immutable snapshot before
building a separate candidate. Both candidates must pass structural capture,
binding validation, and the actual policy evaluator. Only the explicit equality
check and its rejection belong inside the comparison's rejection handler; setup
or database failures propagate rather than masquerading as mismatch evidence.

Matching sets only `comparison_passed`; item mismatch retains the original
`POST_START_REQUEST_MISMATCH` assertion. Both cases check one comparison,
unchanged candidate input and binding, unchanged original snapshot and records,
one acknowledged start delivery, a zero-row reuse probe, no terminal event, and
zero actual simulator entries. Read-only reconciliation preserves successful
prerequisite acknowledgements and the original comparison outcome. This remains
test-owned composition, not a production gate or a complete final authorization.

### Missing post-start binding result

The zero-result case of `test_post_start_binding_result_cardinality` retains
the isolated synthetic empty-result case after normally acknowledged start persistence. It establishes the real saved
policy/binding, confirmed and independently verified spent consumption, and the
original start before faulting a separate post-start binding lookup. The lookup
uses the existing audit reader to fetch and verify the real binding, then returns
an empty list. This models lost reader-result evidence, not deleted rows or an
actual database/network outage.

A structurally valid item-1 candidate passes policy but cannot replace the missing
saved evidence, even though its item matches the original immutable snapshot.
The test records `POST_START_BINDING_MISSING` before any item comparison; reader
and setup errors remain outside that rejection handler. It requires zero
comparison entries, no comparison pass, and zero actual simulator calls.

Separate, unfaulted PostgreSQL inspections confirm that policy/binding, spent
consumption and audit references, and the single original start remain intact.
A reuse probe changes zero rows, and no terminal event appears. Later inspection
cannot retry the verification lookup, replace its empty result, change the
original failure, or resume comparison. Candidate and original context stay
unchanged. This is test-owned composition and grants no execution authority.
New acceptance evidence is required for this added case; earlier receipts do not
certify it.

### Ambiguous post-start binding result

The two-result case of `test_post_start_binding_result_cardinality` reuses the
missing-result setup with a separate approval seed. Initial policy/binding
persistence, confirmed and independently verified consumption, and acknowledged
start must succeed. The real binding read must return exactly one original row
and close normally before delivery is replaced by two separate dictionary copies.
The real row and PostgreSQL uniqueness constraints remain unchanged.

Both delivered copies are valid and match item 1. Neither matching values nor
deduplication establish the required exact-one-result contract. One explicit
cardinality check raises `LookupError("POST_START_BINDING_AMBIGUOUS")` before
selecting, validating, aligning the reference of, or comparing either record.
The empty case retains its separate `POST_START_BINDING_MISSING` rejection.
The handler covers only cardinality; setup, query, close, and downstream errors
cannot masquerade as the planned rejection.

Independent PostgreSQL inspections preserve the policy/binding, spent approval
and consumption/audit references, and original start. Reuse affects zero rows;
there is no terminal event or simulator call. Gate-entry counts, delivered list
length, copy identities and contents, and retained real singleton evidence stay
unchanged after diagnosis. Storage inspection cannot select a result or resume
the gate. Existing single-result matching/mismatch and other rejection controls
remain required.

This is synthetic delivery ambiguity in test-owned composition, not duplicate
stored rows, production corruption, complete authorization, or execution authority.
Live NTS collection is not run; approval eligibility remains blocked.

### Single-result controls through the cardinality gate

The single-result cases of `test_post_start_binding_result_cardinality` use the
same lookup, exact-one check, selection, real binding validator, reference
alignment, and item comparison as the missing/ambiguous cases. Separate approval
seeds isolate a matching item-1 candidate and a mismatching item-2 candidate;
both valid candidates pass the existing real policy while the saved binding
continues to identify item 1.

Normal persistence, confirmed and independently verified consumption, start
acknowledgement, real singleton read, and normal connection close precede delivery
of one separate unchanged binding copy. Both controls require exactly one entry
at every processing stage in that order. The validator must receive that delivered
record and return its own fresh checked copy; reference alignment uses original
acknowledged policy/start evidence. Item equality returns True for item 1 and
False for item 2. A singleton or policy ALLOW cannot fabricate a match.

The zero- and two-result cases retain their exact LookupError messages, absent
checked result, and zero downstream stage entries. Real setup/read/close errors
and later validation/reference errors remain outside the cardinality handler.
Independent PostgreSQL reads preserve the spent approval and consumption/audit
references, original policy/binding, and original start in all four cases; reuse
affects zero rows. Diagnostic reads cannot repeat processing, replace delivered
or checked objects, normalize items, or change comparison outcomes.

All four cases require zero terminal events and simulator calls. A matching
comparison establishes only this synthetic check, not dispatch authority. These
test-owned controls do not establish production resilience or complete human or
end-to-end authorization. Live NTS collection is not run; approval remains blocked.

### Final policy denial after a matching binding

The synthetic dispatch proof first obtains a real policy ALLOW, persists its
binding, confirms consumption and start, and verifies that the delivered binding
matches. A test evaluator then returns DENY for the same captured request and
principal. It runs once, after comparison, and prevents entry into the simulator.
Unexpected evaluation errors propagate separately from the explicit denial.

Read-only PostgreSQL checks confirm that the original policy, binding, spent
approval, audit references and start record are preserved. A separate reuse probe
changes zero rows. The start remains the only execution event. This AI-assisted
test isolates the final policy decision boundary. Live policy reload, dispatch
timing and complete runtime authorization remain open.

### Post-start binding reader exception

`test_post_start_binding_reader_exception` adds one isolated synthetic reader
result-delivery exception after normally acknowledged start persistence. A
structurally valid, policy-allowed item-1 candidate cannot substitute for failed
verification. Before injection, a bounded real query through the existing audit
reader verifies the saved binding, and its real connection closes normally.
These operations and their assertions remain outside the expected-error handler.

The result-delivery boundary then raises a specific `psycopg.OperationalError`
with `POST_START_BINDING_READER_ERROR`. The handler accepts only that exact
exception object; an unexpected operational error is re-raised. Ordered phase
observations require verified read, normal close, then deliberate injection.
The result remains undelivered (`None`), with zero comparison entries, no
comparison pass, no terminal event, and zero actual simulator entries. The error
is never translated into missing-result or item-mismatch evidence.

Separate unfaulted readers confirm intact policy/binding, spent consumption and
audit references, and the single original acknowledged start. Reuse changes zero
rows. After diagnosis, the same exception and undelivered result remain, the
verification connection stays closed, and lookup/start counts and operation order
remain unchanged. Candidate and original context are not repaired or replaced.

This is test-owned synthetic boundary-error coverage. It does not create a real
SQL failure, connection outage, close failure, or timeout, and it does not prove
production resilience or authorize execution. Fresh acceptance evidence is
required for this additional case.

### Malformed post-start candidate

`test_malformed_post_start_candidate` adds one isolated boolean-item case after
normally acknowledged start persistence. The original item-1 snapshot, saved
policy/binding, confirmed and independently verified consumption, and original
start are established and independently inspected before candidate processing.
The separate candidate supplies `True` where an integer item ID is required.

The test invokes the existing `capture_request_snapshot` validator once and
requires its `RequestSnapshotValidationError` with `Invalid request snapshot`.
Database/setup checks stay outside this specific rejection handler. Candidate
capture, policy evaluation, and binding construction are observed only after
prerequisite setup; wrappers delegate to the existing implementations and are
restored automatically. Rejection produces no candidate snapshot, zero candidate
policy and binding-builder entries, zero comparison entries, no comparison pass,
no terminal event, and zero actual simulator calls.

Separate real PostgreSQL readers verify the intact policy/binding, spent
consumption and audit references, and original single acknowledged start. A reuse
probe changes zero rows. Later diagnosis cannot retry validation, normalize the
input, replace the error/snapshot, or release downstream processing. Both identity
and type checks ensure the candidate remains boolean `True`, since ordinary
Python equality alone would not distinguish it from integer `1`. The original
snapshot remains integer item 1, and successful prerequisite acknowledgements
remain unchanged.

This is test-owned coverage of one malformed item type, not all malformed inputs,
a production authorization controller, or permission to invoke. Fresh acceptance
evidence is required for the added case.

### Unsupported post-start binding format

The `unsupported_format` case of `test_post_start_binding_result_gate` establishes normal policy/binding,
confirmed and independently verified consumption, and acknowledged start before
reading the complete original binding through the real audit reader. The real
query and normal connection close must succeed before the test constructs a
separate result copy with `schema_version` changed from 1 to unsupported integer
2. Every other field remains unchanged. No stored row is altered.

The valid item-1 candidate does not excuse the unsupported binding format. One
observed call delegates to the existing `validate_request_binding` implementation
and requires `RequestBindingValidationError` with `Invalid request binding`.
Only that call belongs in the expected-error handler; unexpected query, setup,
or close errors surface directly. Rejection returns no checked binding, leaves
comparison unentered and unpassed, and produces zero actual simulator calls.

Independent PostgreSQL reads retain the original supported policy/binding,
spent consumption and matching audit references, and the single original start
with no terminal event. A reuse probe changes zero rows. Later diagnostic reads
cannot replace the rejected copy, normalize its version, retry validation, or
resume comparison. Candidate and original request values remain unchanged.

This is an injected unsupported lookup-result format, not actual database
corruption, schema migration, or outage coverage. Existing matching controls
remain separate. Neither a supported binding nor a passed comparison establishes
human approval or invocation authority; this slice makes no application changes.

### Post-start policy-reference mismatch

The `policy_reference` case of `test_post_start_binding_result_gate` reuses the
same prerequisite setup as the unsupported-format proof with a separate seeded
approval and event identities. Both scenarios retain explicit, distinct gate
outcomes; sharing setup does not merge their failure classifications.

After the real original binding read and normal close, this case changes only
`policy_event_id` in a separate delivered copy to a distinct canonical version-4
UUID. Schema version 1 and matching item 1 remain intact. The existing binding
validator must return a fresh checked record normally. A format error is a test
failure here, not evidence of the intended reference mismatch.

The next test-owned gate compares the checked reference against the original
acknowledged policy event, independently inspected saved binding, and original
start reference. It raises `POST_START_POLICY_REFERENCE_MISMATCH` on inequality
before item comparison. A replacement reference is never written, looked up as
new authority, or normalized into the original. Database/setup/close/format
failures remain outside the reference-error handler.

Independent reads and a zero-row reuse probe preserve the spent consumption,
matching audit references, saved policy/binding, and original single start.
Validation and reference checks each run once; item comparison remains unentered
and unpassed, with no terminal event and zero simulator calls. Diagnostic reads
cannot retry, repair, or resume the stopped gate, and both candidate and altered
copy remain unchanged.

This covers injected result substitution and test-owned reference correlation,
not authenticated reader provenance, actual storage corruption, complete approval
binding, or live execution authority. Matching item values and valid format alone
do not establish authorization. Existing format rejection and matching controls
remain required.

### Boolean item in a post-start binding result

The `boolean_item` case of `test_post_start_binding_result_gate` covers the
lookup-result boundary separately from the malformed candidate proof. Normal
policy/binding persistence, approval consumption and verification, and start
acknowledgement succeed first. A real read must return the original saved binding
and close normally before only a separate result copy's `item_id` becomes `True`.

Python considers `True == 1` equal, so the test explicitly checks actual types
rather than relying on dictionary equality to establish that the copy changed.
The existing real binding validator must reject once with
`RequestBindingValidationError` before reference alignment or item comparison.
There is no coercion, fallback, retry, terminal event, or simulator call.

Independent PostgreSQL reads confirm the original integer-item binding, policy,
spent approval with consumption/audit references, and original start record remain
intact. Reuse affects zero rows. Diagnostic reads cannot replace the rejected
result or restart comparison; explicit type assertions detect a later conversion
from `True` to `1` even though ordinary equality would conceal it.

Real read/close failures surface outside the expected validation-error handler.
Existing supported integer matching and mismatch controls, unsupported schema,
policy-reference, missing-result, reader-exception, and malformed candidate proofs
remain required. This synthetic substitution does not establish actual storage
corruption, production outage resilience, full authorization, or live execution
authority. Live NTS collection is not run; approval eligibility remains blocked.

### Additional failure requirements and remaining gates

Actual reader unavailability, other malformed candidate forms, and other context
mismatches must stop or fail a future extension before invocation. They require
separately scoped tests; matching, mismatching, synthetic empty-result, injected
reader-boundary exception, and boolean-item rejection cases do not establish
coverage for actual database/network outages or those additional failures.
Keep infrastructure/setup failures distinct from the deliberately rejected
item candidate so unrelated errors cannot be reported as proof success.

This check does not complete the final dispatch gate. Requester authentication,
independent human sign-off, current scope authority, current policy and applicable
versions, expiry, healthy trusted time, and a justified interval between checks
and invocation remain unresolved requirements. Result validation and terminal
audit handling remain required before any future invocation slice can be called
complete. No timing threshold, human identity, or execution authority may be
inferred from matching fixture values. Live NTS collection remains outside this
contract, and approval eligibility remains blocked.

## Limits

These tests prove the explicitly written test sequence, not an integrated runtime
controller. The existing consumption and scope-revocation proofs retain their
assertions. A successful fixture consumption is not human authorization.

This fixture has no complete protected-request binding, verified human identity,
independent approver, or trusted-time evidence. It does not implement the full
policy/binding acknowledgement, consumption acknowledgement, start-audit
acknowledgement, final recheck, invocation, and terminal-audit sequence described
in the [human-approval design](human-approval-design.md).

No application code, migrations, database privileges, API routes, clock services,
or existing simulator executor behavior change. The ordinary policy endpoint
continues to report `not_executed`. No model or external tool is called.

## Independent verification and troubleshooting

Use the existing isolated acceptance runner from the repository root with the
repository's pinned development environment and Docker access:

```bash
python tests/support/run_postgresql_acceptance.py
```

The runner creates the disposable schema, supplies both proof-role connections,
runs the existing Python suite and SQL suites, and removes its database resources.
Use a fresh runner invocation for another acceptance attempt: these proof cases
commit their scenario records and are not repeatable against the same saved
fixture. Never point the proof at an application or production database.

Running pytest without the two proof DSNs skips these database cases. Such a run
does not establish this slice's acceptance. A real acceptance receipt must show
the existing authenticated PostgreSQL acceptance and cleanup results with no
Python test failures.

If the consumed state or event assertion fails, inspect the existing claim,
event, and commit operations together with the independent reader query. If the
call count is wrong, inspect the test invocation branch and its scenario-local
wrapper. If contention times out, inspect the existing PostgreSQL blocking check
and transaction cleanup. Do not repair a failure by removing assertions, retrying
unknown commits, weakening the lock evidence, or treating saved rows as permission
to resume. Preserve the failed receipt and diagnose the specific boundary first.
