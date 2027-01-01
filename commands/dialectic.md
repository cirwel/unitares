---
description: "Request a UNITARES dialectic review for the current agent"
---

Call `request_review(issue_description="...")` (advertised by default; one-call
request + thesis) or, for a neutral two-call request,
`use_tool(tool_name="dialectic", arguments={"action": "request", "issue_description": "..."})`
(direct `dialectic(...)` works under `UNITARES_TOOL_ADVERTISEMENT=full`). If the
user didn't provide a reason, ask for a brief explanation of why they want a
review (e.g., "disagreement with verdict", "want peer verification",
"high-stakes decision").

Report the result — whether a dialectic session was created and the session ID.

If the user is trying to answer an existing dialectic session rather than create one, use `/dialectic-respond` instead.
