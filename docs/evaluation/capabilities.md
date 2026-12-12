# Integration acceptance

Use the [synthetic review](../../fixtures/review.json) in a dedicated test workspace. Keep actual account links, access traces, usage numbers and dates in the operator's private log.

| Capability | Environment | Expected result and evidence | Status | Fallback |
|---|---|---|---|---|
| Owner access | Private Site on the operator's ChatGPT plan | Owner can open the test plugin. A signed-out request and a separate account cannot retrieve the payload. Record the chosen audience and the responses | Not run | Manual brief |
| MCP authorization | Synthetic workspace | Unauthenticated requests and requests for a foreign project return an error with no card fields. Test the endpoint separately from the page | Not run | Keep the endpoint disabled |
| Read in ChatGPT | Authorized synthetic plugin | The fixture is returned with a one-time marker and a matching server trace | Not run | Manual brief |
| Read in Dot | Same plugin from Dot | A different one-time marker and matching trace confirm that Dot called the service | Not run | Open a private Web review or use a manual brief |
| Dot schedule | Dedicated synthetic schedule | A saved schedule delivers the fixture once at the expected time. Record delivery and cancellation | Not run | Manual review |
| Dot drafts | Test key with draft permission | Correct revision saves once. A duplicate returns the same draft. A stale revision cannot launch any action | Not run | Copy Markdown |
| Dot events | Dedicated test subscription | The matching project is received once. An unmatched project and a cancelled subscription receive nothing | Not run | Poll or use a confirmed schedule |
| Obsidian quota | Sync Standard account | Record the cloud usage and its timestamp independently of the size on disk. Check the queued bytes against the vault headroom and the local Second Brain budget | Not run | Preview only |
| Obsidian second-device check | Temporary export and approved test vault | Read the exported Markdown on another device and compare the stable ID, version and content | Not run | Local Markdown preview |

Use an evidence record with fields for environment, date, run reference, expected result, observed result and status. Status values are `not_run`, `pass`, `unavailable` and `fail`. A successful call in ChatGPT does not satisfy the call-in-Dot check. A successful local write does not satisfy the second-device check.

When checking a private Site, verify the audience before and after deployment. List and cancel any test schedules or subscriptions when done. Test write and event permissions independently after read access passes.

For the local Sync estimate, measure the UTF-8 bytes of the actual Markdown output. Add queued bytes, writes since the last cloud reading and a history allowance over the expected window. Report cloud headroom only when the reading is current. The operator can use preview without writing to a synced vault.
