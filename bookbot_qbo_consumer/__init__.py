"""
bookbot_qbo_consumer
====================
Azure Function App that drains the ``bookbot-qbo-actions`` Service Bus queue
and dispatches each approved action plan to the appropriate QBO adapter.

Messages arrive from two sources:
  1. The orchestrator — auto-approved high-confidence items published directly
     after Claude evaluation.
  2. The exception review API — human-approved or human-corrected items
     published by ``resolve_exception_http`` once a reviewer accepts them.

The single function registered here (``process_qbo_action``) receives each
message, routes on ``action_plan.entity_type``, and calls the appropriate
handler.  Real QBO client calls are stubbed pending Task #7; the dry-run
guard (``BOOKBOT_QBO_WRITES_ENABLED``) ensures no live writes happen until
that wiring is complete and explicitly enabled.
"""
