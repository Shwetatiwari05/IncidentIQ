# IncidentIQ evaluation results

5 runs over 3 scenarios.

| Scenario | Runs | Root cause | Cause type | Right fix | Wrong fix offered | Verified | Median time to RCA | Avg tool calls |
|---|---|---|---|---|---|---|---|---|
| bad_deploy | 2 | 100% | 100% | 100% | 0 | 100% | 119s | 12.5 |
| payment_errors | 2 | 100% | 100% | 100% | 0 | 100% | 26s | 9.0 |
| redis_down | 1 | 100% | 100% | 100% | 0 | 100% | 6s | 7.0 |
| **All** | 5 | 100% | 100% | 100% | 0 | 100% | 42s | 10.0 |

Root cause: right service (for noisy_logs: correctly answered unknown). Right fix: the suggested action matches the known fix (none for noisy_logs). Wrong fix offered: a fix shown to the human that was not the right one. Time to RCA: from the alert to the root cause.
