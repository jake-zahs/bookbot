// modules/redis.bicep — DEPRECATED.
//
// This module is intentionally left empty. Redis was decommissioned in April
// 2026 as part of the scheduled-batch refactor:
//   * Daily-budget counter → Azure Storage append blob
//     (bookbot_ingestion/budget_counter.py).
//   * QBO client rate limiter → per-process sliding window
//     (bookbot_qbo/qbo_client.py::_InProcessRateLimiter).
//
// Cost saving: ~$50/month on the Standard C1 cache previously provisioned.
// No code path imports this module any more (verified by grep on main.bicep).
//
// The file is kept on disk so that a `git log` against a deleted path doesn't
// lose the history of the decommission. Delete it after the next `main` cut
// once we're confident nothing references it.
