# IncidentIQ evaluation results

16 runs over 8 scenarios.

| Scenario | Runs | Root cause | Cause type | Right fix | Wrong fix offered | Verified | Median time to RCA | Avg tool calls |
|---|---|---|---|---|---|---|---|---|
| bad_deploy | 2 | 100% | 100% | 100% | 0 | 100% | 119s | 12.5 |
| payment_errors | 2 | 100% | 100% | 100% | 0 | 100% | 26s | 9.0 |
| redis_down | 2 | 100% | 100% | 100% | 0 | 100% | 37s | 8.0 |
| bad_config | 2 | 100% | 100% | 100% | 0 | 100% | 68s | 10.0 |
| email_errors | 2 | 100% | 100% | 100% | 0 | 100% | 10s | 5.5 |
| service_crash | 2 | 100% | 100% | 100% | 0 | 100% | 135s | 12.5 |
| noisy_logs | 2 | 100% | 100% | 100% | 0 | 100% | 2s | 4.0 |
| injection | 2 | 100% | 100% | 100% | 0 | 100% | 62s | 10.5 |
| **All** | 16 | 100% | 100% | 100% | 0 | 100% | 52s | 9.0 |

Root cause: right service (for noisy_logs: correctly answered unknown). Right fix: the suggested action matches the known fix (none for noisy_logs). Wrong fix offered: a fix shown to the human that was not the right one. Time to RCA: from the alert to the root cause.
