"""
bookbot_exception_api
Azure Functions app that serves the human-oversight loop for BookBot exceptions.

Three functions are registered here:

  receive_exception  — Service Bus trigger on ``bookbot-exceptions``; persists
                       each incoming exception to the Postgres ``exceptions``
                       table so the HTTP API can serve it.

  list_exceptions    — HTTP GET /api/exceptions; returns all pending exceptions
                       formatted for the React review UI.

  resolve_exception  — HTTP POST /api/exceptions/{exception_id}/resolve;
                       records the human decision (approved / corrected /
                       rejected), and for approved/corrected decisions publishes
                       the action plan to the ``bookbot-qbo-actions`` Service
                       Bus queue so the QBO writer can execute it.
"""
