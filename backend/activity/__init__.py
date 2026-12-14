"""Platform activity instrumentation.

What this process is doing right now, for the admin's Platform -> Activity
view: which database connections it holds and for whose work (``holder``; the
pool events live in ``backend.db.activity_pool``), the model and tool calls in
flight (``inflight``, ``tracked_model``), and the small per-process snapshot
written to ``process_activity`` every few seconds (``snapshot``, ``publisher``).

Nothing here records content: no prompt, answer, tool argument or result, no
conversation title - only ids, names of models/tools/servers, counts and
timestamps.

This ``__init__`` imports nothing, so ``backend.db.activity_pool`` can import
``holder`` without pulling the service layer in.
"""
