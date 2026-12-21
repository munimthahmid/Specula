---- MODULE Transactions ----
EXTENDS Integers

VARIABLES
    \* @type: Int;
    value,
    \* @type: Int;
    saved,
    \* @type: Bool;
    active,
    \* @type: Int;
    input

Init == value = 0 /\ saved = 0 /\ active = FALSE /\ input = 0

Start == ~active /\ active' = TRUE /\ saved' = value /\ UNCHANGED <<value, input>>
Update == active /\ input' \in 1..10 /\ input' /= value /\ value' = input'
          /\ UNCHANGED <<active, saved>>
Finish == active /\ active' = FALSE /\ UNCHANGED <<value, saved, input>>
Undo == active /\ active' = FALSE /\ value' = saved /\ UNCHANGED <<saved, input>>

Next == (Begin:: Start) \/ (Write:: Update) \/ (Commit:: Finish) \/ (Rollback:: Undo)
====
