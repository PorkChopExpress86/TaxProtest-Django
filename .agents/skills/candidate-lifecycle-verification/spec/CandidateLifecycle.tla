---- MODULE CandidateLifecycle ----
(* Formal model of TaxProtest-Django's shared Candidate lifecycle, writer
   reservation, PostgreSQL advisory-lock fencing, coverage review, and crash
   reconciliation.

   Covered modules (counties/common/):
   - candidate_lifecycle.py: prepare, publish, apply
   - candidate_transitions.py: end_preparation, block_unsaved_preparation,
       block_unfinished, decide_review, publish_candidate
   - import_review.py: check_recorded_qualification, checked_binding,
       authorize_publication, review_candidate
   - import_writers.py: county_writer, fenced_write, recover_writer
   - import_audit.py: audited_operation, _reconcile_dead_operations
   - import_states.py: CandidateState, RETIRED_CANDIDATE_STATES
*)

EXTENDS Integers, FiniteSets

CONSTANTS Candidates, Workers

VARIABLES
    writerOwner,         \* "none" or w \in Workers (CountyWriter.operation)
    lockHolder,          \* "none" or w \in Workers (pg_try_advisory_lock)
    workerPc,            \* [w \in Workers -> state]
    opFinished,          \* [w \in Workers -> BOOLEAN] (ImportOperation.finished_at /= NULL)
    candState,           \* [c \in Candidates -> CandidateState]
    candOwner,           \* [c \in Candidates -> "none" \cup Workers]
    candSchema,          \* [c \in Candidates -> BOOLEAN] (staged schema exists)
    candBaseline,        \* [c \in Candidates -> 0..2] (publishedVersion at prepare)
    candNeedsReview,     \* [c \in Candidates -> BOOLEAN]
    candReviewedByValid, \* [c \in Candidates -> BOOLEAN]
    candFallbackBlocked, \* [c \in Candidates -> BOOLEAN] (#192 non-atomic fallback)
    publishedVersion,    \* 0..2
    publishedCand        \* "none" or c \in Candidates

vars == <<
    writerOwner,
    lockHolder,
    workerPc,
    opFinished,
    candState,
    candOwner,
    candSchema,
    candBaseline,
    candNeedsReview,
    candReviewedByValid,
    candFallbackBlocked,
    publishedVersion,
    publishedCand
>>

CandidateStates == {
    "none", "preparing", "prepared", "awaiting_review",
    "blocked", "approved", "rejected", "published", "superseded"
}

RetiredStates == {"blocked", "rejected", "published", "superseded"}

WorkerPcs == {
    "idle", "row_reserved", "reconciled", "prepared_ok",
    "save_failed", "crashed", "done"
}

Init ==
    /\ writerOwner = "none"
    /\ lockHolder = "none"
    /\ workerPc = [w \in Workers |-> "idle"]
    /\ opFinished = [w \in Workers |-> FALSE]
    /\ candState = [c \in Candidates |-> "none"]
    /\ candOwner = [c \in Candidates |-> "none"]
    /\ candSchema = [c \in Candidates |-> FALSE]
    /\ candBaseline = [c \in Candidates |-> 0]
    /\ candNeedsReview = [c \in Candidates |-> FALSE]
    /\ candReviewedByValid = [c \in Candidates |-> FALSE]
    /\ candFallbackBlocked = [c \in Candidates |-> FALSE]
    /\ publishedVersion = 0
    /\ publishedCand = "none"

(* import_writers.py: county_writer acquires CountyWriter row before advisory lock *)
AcquireWriterRow(w) ==
    /\ workerPc[w] = "idle"
    /\ writerOwner = "none"
    /\ writerOwner' = w
    /\ workerPc' = [workerPc EXCEPT ![w] = "row_reserved"]
    /\ opFinished' = [opFinished EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<lockHolder, candState, candOwner, candSchema, candBaseline,
                   candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* import_writers.py: county_writer takes pg_try_advisory_lock; if free, enters body *)
AcquireAdvisoryLock(w) ==
    /\ workerPc[w] = "row_reserved"
    /\ writerOwner = w
    /\ lockHolder = "none"
    /\ lockHolder' = w
    /\ UNCHANGED <<writerOwner, workerPc, opFinished, candState, candOwner, candSchema,
                   candBaseline, candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* import_audit.py: _reconcile_dead_operations under fenced_write() *)
ReconcileDead(w) ==
    /\ workerPc[w] = "row_reserved"
    /\ writerOwner = w
    /\ lockHolder = w
    /\ workerPc' = [workerPc EXCEPT ![w] = "reconciled"]
    /\ candState' = [c \in Candidates |->
        IF candOwner[c] /= "none"
           /\ candOwner[c] /= w
           /\ candState[c] = "preparing"
           /\ (workerPc[candOwner[c]] = "crashed" \/ opFinished[candOwner[c]])
        THEN "blocked"
        ELSE candState[c]]
    /\ candSchema' = [c \in Candidates |->
        IF candOwner[c] /= "none"
           /\ candOwner[c] /= w
           /\ (workerPc[candOwner[c]] = "crashed" \/ opFinished[candOwner[c]])
           /\ candState[c] \in {"preparing", "blocked"}
           /\ ~opFinished[candOwner[c]]
        THEN FALSE
        ELSE IF candOwner[c] /= "none"
                /\ candOwner[c] /= w
                /\ candState[c] = "preparing"
                /\ opFinished[candOwner[c]]
        THEN FALSE
        ELSE candSchema[c]]
    /\ opFinished' = [u \in Workers |->
        IF u /= w /\ workerPc[u] = "crashed" THEN TRUE ELSE opFinished[u]]
    /\ UNCHANGED <<writerOwner, lockHolder, candOwner, candBaseline,
                   candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* candidate_lifecycle.py: prepare() creates candidate in preparing + staged schema *)
StartPrepare(w, c, needsReview) ==
    /\ workerPc[w] = "reconciled"
    /\ writerOwner = w
    /\ lockHolder = w
    /\ candState[c] = "none"
    /\ candState' = [candState EXCEPT ![c] = "preparing"]
    /\ candOwner' = [candOwner EXCEPT ![c] = w]
    /\ candSchema' = [candSchema EXCEPT ![c] = TRUE]
    /\ candBaseline' = [candBaseline EXCEPT ![c] = publishedVersion]
    /\ candNeedsReview' = [candNeedsReview EXCEPT ![c] = needsReview]
    /\ candReviewedByValid' = [candReviewedByValid EXCEPT ![c] = FALSE]
    /\ candFallbackBlocked' = [candFallbackBlocked EXCEPT ![c] = FALSE]
    /\ UNCHANGED <<writerOwner, lockHolder, workerPc, opFinished, publishedVersion, publishedCand>>

(* candidate_transitions.py: end_preparation(..., PREPARED or AWAITING_REVIEW) *)
FinishPrepareOk(w, c) ==
    /\ workerPc[w] = "reconciled"
    /\ writerOwner = w
    /\ lockHolder = w
    /\ candOwner[c] = w
    /\ candState[c] = "preparing"
    /\ candState' = [candState EXCEPT ![c] =
        IF candNeedsReview[c] THEN "awaiting_review" ELSE "prepared"]
    /\ workerPc' = [workerPc EXCEPT ![w] = "prepared_ok"]
    /\ UNCHANGED <<writerOwner, lockHolder, opFinished, candOwner, candSchema,
                   candBaseline, candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* candidate_transitions.py: end_preparation(..., BLOCKED) drops schema atomically *)
FinishPrepareBlocked(w, c) ==
    /\ workerPc[w] = "reconciled"
    /\ writerOwner = w
    /\ lockHolder = w
    /\ candOwner[c] = w
    /\ candState[c] = "preparing"
    /\ candState' = [candState EXCEPT ![c] = "blocked"]
    /\ candSchema' = [candSchema EXCEPT ![c] = FALSE]
    /\ UNCHANGED <<writerOwner, lockHolder, workerPc, opFinished, candOwner,
                   candBaseline, candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* candidate_transitions.py: block_unsaved_preparation (#192) autocommits
   BLOCKED; if drop_candidate_schema raises DatabaseError, it stays blocked
   with its schema until source retention's cleanup_sources reclaims it *)
PrepareSaveFailsBlockOnly(w, c) ==
    /\ workerPc[w] = "reconciled"
    /\ writerOwner = w
    /\ lockHolder = w
    /\ candOwner[c] = w
    /\ candState[c] = "preparing"
    /\ candState' = [candState EXCEPT ![c] = "blocked"]
    /\ candFallbackBlocked' = [candFallbackBlocked EXCEPT ![c] = TRUE]
    /\ workerPc' = [workerPc EXCEPT ![w] = "save_failed"]
    /\ UNCHANGED <<writerOwner, lockHolder, opFinished, candOwner, candSchema,
                   candBaseline, candNeedsReview, candReviewedByValid, publishedVersion, publishedCand>>

(* import_review.py: review_candidate approves awaiting_review candidate under fenced_write *)
ReviewApprove(w, c) ==
    /\ workerPc[w] = "reconciled"
    /\ writerOwner = w
    /\ lockHolder = w
    /\ candState[c] \in {"prepared", "awaiting_review"}
    /\ candSchema[c] = TRUE
    /\ candBaseline[c] = publishedVersion
    /\ candState' = [candState EXCEPT ![c] = "approved"]
    /\ candReviewedByValid' = [candReviewedByValid EXCEPT ![c] = TRUE]
    /\ UNCHANGED <<writerOwner, lockHolder, workerPc, opFinished, candOwner,
                   candSchema, candBaseline, candNeedsReview, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* import_review.py + candidate_transitions.py: decide_review(..., REJECTED) drops schema *)
ReviewReject(w, c) ==
    /\ workerPc[w] = "reconciled"
    /\ writerOwner = w
    /\ lockHolder = w
    /\ candState[c] \in {"prepared", "awaiting_review", "approved", "blocked"}
    /\ candState' = [candState EXCEPT ![c] = "rejected"]
    /\ candSchema' = [candSchema EXCEPT ![c] = FALSE]
    /\ candFallbackBlocked' = [candFallbackBlocked EXCEPT ![c] = FALSE]
    /\ UNCHANGED <<writerOwner, lockHolder, workerPc, opFinished, candOwner,
                   candBaseline, candNeedsReview, candReviewedByValid, publishedVersion, publishedCand>>

(* import_retention.py: cleanup_sources reclaims schemas of retired candidates *)
CleanupSources(w) ==
    /\ workerPc[w] = "reconciled"
    /\ writerOwner = w
    /\ lockHolder = w
    /\ \E c \in Candidates : candState[c] \in RetiredStates /\ candSchema[c] = TRUE
    /\ candSchema' = [c \in Candidates |->
        IF candState[c] \in RetiredStates THEN FALSE ELSE candSchema[c]]
    /\ candFallbackBlocked' = [c \in Candidates |->
        IF candState[c] \in RetiredStates THEN FALSE ELSE candFallbackBlocked[c]]
    /\ UNCHANGED <<writerOwner, lockHolder, workerPc, opFinished, candState, candOwner,
                   candBaseline, candNeedsReview, candReviewedByValid, publishedVersion, publishedCand>>

(* candidate_lifecycle.py + import_review.py + candidate_transitions.py:
   publish() under fenced_write() checks authorize_publication(), supersedes
   any published candidate, publishes c, drops its schema, bumps publishedVersion *)
PublishCandidate(w, c) ==
    /\ workerPc[w] \in {"reconciled", "prepared_ok"}
    /\ writerOwner = w
    /\ lockHolder = w
    /\ publishedVersion < 2
    /\ candState[c] \notin ({"none", "preparing"} \cup RetiredStates)
    /\ candSchema[c] = TRUE
    /\ candBaseline[c] = publishedVersion
    /\ (~candNeedsReview[c] \/ (candState[c] = "approved" /\ candReviewedByValid[c]))
    /\ candState' = [x \in Candidates |->
        IF x = c THEN "published"
        ELSE IF candState[x] = "published" THEN "superseded"
        ELSE candState[x]]
    /\ candSchema' = [x \in Candidates |->
        IF x = c \/ candState[x] = "published" THEN FALSE ELSE candSchema[x]]
    /\ publishedVersion' = publishedVersion + 1
    /\ publishedCand' = c
    /\ UNCHANGED <<writerOwner, lockHolder, workerPc, opFinished, candOwner,
                   candBaseline, candNeedsReview, candReviewedByValid, candFallbackBlocked>>

(* import_writers.py + import_audit.py: normal exit of county_writer and audited_operation *)
ReleaseWriter(w) ==
    /\ workerPc[w] \in {"reconciled", "prepared_ok", "save_failed"}
    /\ writerOwner = w
    /\ lockHolder = w
    /\ writerOwner' = "none"
    /\ lockHolder' = "none"
    /\ workerPc' = [workerPc EXCEPT ![w] = "done"]
    /\ opFinished' = [opFinished EXCEPT ![w] = TRUE]
    /\ UNCHANGED <<candState, candOwner, candSchema, candBaseline,
                   candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* Worker process dies mid-operation: PostgreSQL drops its session advisory lock,
   leaving CountyWriter.operation populated and operation unfinished *)
WorkerCrash(w) ==
    /\ workerPc[w] \in {"row_reserved", "reconciled", "prepared_ok"}
    /\ writerOwner = w
    /\ lockHolder' = IF lockHolder = w THEN "none" ELSE lockHolder
    /\ workerPc' = [workerPc EXCEPT ![w] = "crashed"]
    /\ UNCHANGED <<writerOwner, opFinished, candState, candOwner, candSchema,
                   candBaseline, candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* import_writers.py: recover_writer proves lock free and crashed session gone, clears row *)
RecoverWriter(w) ==
    /\ lockHolder = "none"
    /\ writerOwner /= "none"
    /\ workerPc[writerOwner] = "crashed"
    /\ w /= writerOwner
    /\ opFinished' = [opFinished EXCEPT ![writerOwner] =
        IF \E c \in Candidates : candOwner[c] = writerOwner THEN FALSE ELSE TRUE]
    /\ writerOwner' = "none"
    /\ UNCHANGED <<lockHolder, workerPc, candState, candOwner, candSchema,
                   candBaseline, candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

(* Allow an idle/done worker to start a new operation if not crashed *)
RestartWorker(w) ==
    /\ workerPc[w] = "done"
    /\ workerPc' = [workerPc EXCEPT ![w] = "idle"]
    /\ UNCHANGED <<writerOwner, lockHolder, opFinished, candState, candOwner, candSchema,
                   candBaseline, candNeedsReview, candReviewedByValid, candFallbackBlocked,
                   publishedVersion, publishedCand>>

Done ==
    /\ \A w \in Workers : workerPc[w] \in {"done", "crashed"}
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Workers :
        \/ AcquireWriterRow(w)
        \/ AcquireAdvisoryLock(w)
        \/ ReconcileDead(w)
        \/ CleanupSources(w)
        \/ ReleaseWriter(w)
        \/ WorkerCrash(w)
        \/ RecoverWriter(w)
        \/ RestartWorker(w)
        \/ \E c \in Candidates :
            \/ \E nr \in BOOLEAN : StartPrepare(w, c, nr)
            \/ FinishPrepareOk(w, c)
            \/ FinishPrepareBlocked(w, c)
            \/ PrepareSaveFailsBlockOnly(w, c)
            \/ ReviewApprove(w, c)
            \/ ReviewReject(w, c)
            \/ PublishCandidate(w, c)
    \/ Done

Spec == Init /\ [][Next]_vars

(* ---------------- Safety Invariants ---------------- *)

TypeOK ==
    /\ writerOwner \in ({"none"} \cup Workers)
    /\ lockHolder \in ({"none"} \cup Workers)
    /\ workerPc \in [Workers -> WorkerPcs]
    /\ opFinished \in [Workers -> BOOLEAN]
    /\ candState \in [Candidates -> CandidateStates]
    /\ candOwner \in [Candidates -> ({"none"} \cup Workers)]
    /\ candSchema \in [Candidates -> BOOLEAN]
    /\ candBaseline \in [Candidates -> 0..2]
    /\ candNeedsReview \in [Candidates -> BOOLEAN]
    /\ candReviewedByValid \in [Candidates -> BOOLEAN]
    /\ candFallbackBlocked \in [Candidates -> BOOLEAN]
    /\ publishedVersion \in 0..2
    /\ publishedCand \in ({"none"} \cup Candidates)

SingleActiveWriter ==
    (lockHolder /= "none") => (writerOwner = lockHolder)

AtMostOnePublished ==
    Cardinality({c \in Candidates : candState[c] = "published"}) <= 1

NoUnauthorizedPublication ==
    \A c \in Candidates :
        candState[c] = "published" =>
            (~candNeedsReview[c] \/ candReviewedByValid[c])

RetiredHasNoSchema ==
    \A c \in Candidates :
        (candState[c] \in RetiredStates
         /\ candOwner[c] /= "none"
         /\ opFinished[candOwner[c]]
         /\ ~candFallbackBlocked[c]) =>
            ~candSchema[c]

PublishedConsistentWithState ==
    (publishedCand /= "none") => (candState[publishedCand] = "published")

====
