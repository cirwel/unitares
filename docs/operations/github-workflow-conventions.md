# GitHub Workflow Conventions

One delivery contract for **every** agent that pushes to this repo — Codex,
Claude (CLI), and Claude (web/cloud harness) — so that concurrent sessions
don't collide, and so the operator can predict whether any given session's
work *lands* or *waits*.

This is the canonical reference. `AGENTS.md` and `CLAUDE.md` carry a short
summary in their shared-contract block and point here for the detail.

## Why this exists

All entrypoints — `./scripts/dev/ship.sh`, CLI agents, and web/cloud harnesses — share one branch-naming pattern (`<author>/<topic>-<short-id>`), one default delivery artifact (a draft PR, with explicit opt-outs via `--direct` for docs/tests-only pushes and `--auto-merge` when requested by the operator), and one serial merge queue (`approved-to-merge`). This keeps concurrent sessions from colliding or direct-pushing to shared branches by default.

## The convention

### 1. Branch naming — one pattern, author-prefixed

```
<author>/<topic>-<short-id>
```

- `<author>` identifies who is making the change: an agent (`claude`,
  `codex`, …) or a contributor handle. It is kept as a prefix so a branch is
  self-identifying at a glance, which matters when several sessions run in
  parallel.
- `<topic>` is a short kebab-case slug of the change.
- `<short-id>` is a timestamp or short hash that makes the branch unique.

Both existing generators already satisfy this shape:

- `ship.sh` mints `<author>/auto/<timestamp>-<slug>` (the agent prefix is
  detected from `CLAUDECODE`, or set via `UNITARES_SHIP_AGENT`).
- The web/cloud harness hands Claude a `claude/<topic>-<id>` branch.

Never push to `main` or `master`. If you find yourself on the default branch,
create a feature branch first.

### 2. Delivery — draft PR for everything

Every session lands its work as a **draft PR**, regardless of agent and
regardless of whether the change is runtime code or docs/tests. The merge
queue (section 4) is the merge gate: the authorized delivery owner enters a PR
into it with the `approved-to-merge` label once validation passed, and the operator can
veto by removing the label.

- If the operator asks an agent to ship, finish, deliver, open a PR, or
  otherwise complete a delivery workflow, the agent may assume branch -> commit
  -> push -> draft PR is authorized. Do not stop for a second confirmation just
  to push the branch or open the draft PR.
- **Do not** direct-push to a shared branch.
- Before readiness, the owner classifies the PR body as `fix` or `capability`.
  Fixes, friction reduction, tooling, tests and docs proceed after validation.
  The 2026-10-09 feature freeze was lifted by the operator on 2026-10-15 (KG
  decision `2026-10-15T06:03:44.876094+00:00`). A disagreeing reviewer comments
  rather than holding a fix. Scientific and governance-sensitive gates are
  unchanged. Neither an auth or identity-enforcement diff (operator ruling,
  2026-11-20, KG decision `2026-11-20T03:06:05.977062+00:00`, #3310) nor a
  `capability` PR (including one that adds a tool, alias, action, instrument or
  model channel against `docs/integration/INTENT_MAP.md`; operator ruling,
  2026-11-21, KG decision `2026-11-21T09:46:38.842814+00:00`) is held as a
  draft for the operator: its gate is two reviewer families outside the
  authors, and its owner marks it ready and labels it once both have passed. On
  a `second_family_paths` file or any `Classification: capability` PR, the
  `review` check enforces that.
  `review_policy.json` deliberately leaves some files with an access decision
  off that list (its `_boundary` note names them, for example
  `src/mcp_handlers/decorators.py`), so a `fix` PR changing an unlisted auth or
  identity-enforcement file passes `review` on one family. For an auth or
  identity-enforcement change in such an unlisted file the owner gets the second
  family's review and names both families in the PR body. The owner marks the
  PR ready and applies `approved-to-merge` after both reviews and CI pass.
  Use this explicit route for all such unlisted auth and identity-enforcement
  `fix` diffs. The queue promotes a
  `ready-when-validated` capability draft only when its diff touches a
  `second_family_paths` file. With no second family
  available, the PR waits for one or for the operator's word, as it would on a
  listed path. The operator reviews, merges and authors no PR (KG decision
  `2026-11-18T17:35:13.386619+00:00`), so a rule that parks a PR for the
  operator to read parks it for good; #3222 stayed a draft for 13 days while
  each reviewer repeated that it was reserved.
- A PR that records an operator decision or priority-shifting advisory also
  carries it to the open issues it touches. Before readiness, the owner lists in
  the PR body each open issue it parks, supersedes or unblocks, and posts a short
  note on each one that links the PR and states the new status and what would
  reopen it. A change recorded only in a document leaves those issues reading as
  live work: the 2026-11-18 `SH1` stability advisory (#3297) parked #2818 and
  #2610, and neither said so until a later session was asked to look. If it
  touches no open issue, the PR body says that.
- End an agent-authored PR body with the provenance signature described in the
  shared global contract: `Model: <actual model identifier>` followed by
  `UNITARES agent: <uuid>`. Outside `cirwel` repositories (external upstream
  issues, PRs, comments, and reviews), insert `Provenance: UNITARES
  (https://github.com/cirwel/unitares)` between `Model:` and `UNITARES agent:`,
  matching the shared global contract and the search query under
  [Contributions to other projects](../PRODUCT_DEFINITION.md#contributions-to-other-projects). GitHub keeps PR labels after merge, but labels are
  not part of the landed Git object. When the final `Model:` value is a compact
  identifier, the merge queue appends `[model:<identifier>]` before the final
  `(#N)` in the squash subject. This keeps the exact self-reported model visible
  in `git log` after the branch is deleted while retaining the conventional
  commit prefix and PR number. For a signed PR the queue also writes the squash
  body: GitHub's commit list and co-author trailers, rebuilt, with the PR's
  final `Model:` and `UNITARES agent:` lines as a paragraph just above the
  co-author trailers. The landed commit then names both together, whatever the
  branch commits said; an unsigned PR keeps GitHub's default body.
  If the PR title or either signature line changes while auto-merge is armed,
  the queue disarms it and re-arms it on the next tick with the refreshed
  message; the PR keeps its queue position.
  Like the PR's `agent/*` family label, the token is a filter and attribution
  aid, not verified model provenance.
- <a id="detection-record"></a>**A fix PR records who noticed the defect.**
  The 2026-11-17 census of EISV instrument changes found that the record says
  what changed and why, but not who noticed that an earlier change was wrong:
  no commit in the history named a detection, so silence read both as "no
  defect" and as "not written down". A PR whose body is classified `fix` (every
  classification it states is `fix`) therefore carries this block directly
  above its signature (operator ruling 2026-11-18):

  ```
  Defect-in: <the change that introduced it: #N, a commit, an era id> | unknown
  Detected-by: operator | agent:<uuid> | check:<name> | external:<who> | unknown
  Detection-trigger: unprompted | prompted | automated | unknown
  Detected-at: <YYYY-MM-DD or ISO time> | unknown
  Detection-record: <shared-memory discovery id> | none
  ```

  When the trigger is `prompted`, `Prompted-by: operator | agent:<uuid> | unknown`
  is required as well. Values hold no backticks or angle brackets, which the
  merge queue leaves out of the merged commit.
  `unknown` is accepted in every field: the record asks for honesty, not for
  knowledge the author lacks, and a fixer who did not notice the defect writes
  what they know. When you notice a defect yourself, also write a
  `store_finding` (`discovery_type: bug_found`, tag `detection`) at the time,
  and name its id in `Detection-record:`; when the finding and the PR block
  disagree, the finding, written when the noticing happened, is the record.
  The `detection-record` check (`scripts/dev/check_detection_record.py`, run
  from the base branch) fails a fix PR without a complete block; lines in code
  fences or block quotes do not count. The merge queue copies each field's last
  line into the squash body just above the `Model:` / `UNITARES agent:` lines.
  Like the signature, the values are self-reported, not verified provenance.
- <a id="finding-lines"></a>**A PR may name the findings it acts on.** Any
  PR, of any classification, may carry one line per shared-memory finding:

  ```
  Resolves-finding: <discovery id>     this PR fully fixes the finding
  Addresses-finding: <discovery id>    this PR fixes part of it
  ```

  `Detection-record:` says where a defect was first written down; these lines
  say what this PR does about a finding, and a PR may name several. Use
  `Resolves-finding:` only when every item in the finding is fixed by this PR;
  a finding with several items, some fixed here and some dispositioned
  elsewhere, is `Addresses-finding:`. The id is the finding's discovery id
  (the ISO time it was stored), and one id may not appear under both kinds.
  The `detection-record` check validates the lines on every PR and re-runs
  when the body is edited, with the same code-fence and block-quote rule.
  A line never closes a finding. Deployment tooling reads the lines from the
  merged PR body and links each finding to its fix once the PR's merge commit
  is in the live build; closing it as `fix_verified` still needs an observed
  effect, recorded by whoever observed it. A body edited after its merge is
  ignored, so add or correct finding lines before the PR merges.
- <a id="branch-ownership"></a>**A PR branch belongs to its delivery owner.**
  The opening session is the
  initial delivery owner; a completed handover or adoption transfers delivery
  responsibility within its recorded scope, while original authorship remains
  unchanged. Keep the opening author's paired `Model:` / `UNITARES agent:`
  signature last in the body, even after a full or partial handover. A
  committing successor adds its paired signature above that terminal pair;
  delivery-only actors identify themselves in the grant/adoption comment
  without claiming authorship. The terminal pair is attribution, never an
  owner pointer or evidence of delivery authority.

  Before exercising any handover, successor grant or adoption, add a standalone
  `Delivery mode: manual` line above the signatures. Keep it for the life of
  the PR, including after a partial grant ends. `ship.sh --resume` refuses a
  marked PR (or one carrying multiple agent signatures) for every session,
  including the opening author. All delivery then
  uses the manual PR path and the verified scope in the grant/adoption record.
  This cooperative marker does not authenticate a grant; omitting or removing
  it violates the handover contract and does not restore authority. An unmarked
  single-author footer match is only an additional consistency check for a PR
  whose opening session still owns all delivery.

  Do not push commits to another session's PR branch, even to fix something
  small. Branch prefixes (`claude/`, `codex/`) and commit authors do not
  distinguish sessions reliably.
  You may act on another session's PR only within a verified handover or
  operator grant, or after completing the stuck-queue adoption below. To
  contribute, either comment on the PR with the change,
  or branch from its head (`<author>/<topic>-on-<N>`), open your own draft
  PR, and put "merge after #N" in its body. The owner may request a handover,
  but that request transfers no authority.
  The operator must confirm it through the verified instruction route below,
  naming the successor by UNITARES agent UUID and stating separately whether
  branch writing (commits and pushes), readiness, and queue-entry are
  authorized. Record the owner's request, the operator grant's
  source and scope, and the successor's acceptance on the PR.

  **One author family on a second-family diff** (operator ruling, 2026-11-20).
  On a PR whose diff touches a `review_policy.json` `second_family_paths` file,
  every committer must come from one model family. The gate needs two
  families outside the authors, and only three have a provider here, so a second
  author family leaves one of those; the PR then needs a recorded GLM review
  (`zhipu`) or an [operator waiver](#second-family-review). On #3222 an OpenAI-authored auth
  PR received commits from Google-family successors, which left Anthropic as
  the only reviewer and the PR in draft for 13 days. A successor from another
  family therefore takes delivery only: readiness, the queue label, finding
  dispositions and the PR text, with no commit. Committing would also make
  that successor's family an author and cancel any review it had given. If a
  commit from another family is unavoidable, say on the PR first that it costs
  a reviewer family, so the waiver is asked for once and early. A shared GitHub
  login, PR comment or UUID footer alone does not verify the request or transfer
  authority. If your own push is rejected because the remote has commits you
  did not author, somebody else is on your branch: keep your work on a local
  `backup/*` branch, build on the remote head, and ask who it is. Never
  force-push over it (see *Git Rules*).

  Keep every contributor's provenance signature in the PR body. The gate
  also excludes families identified by model markers or recognized agent
  addresses in commits unique to the PR, including Git co-author trailers.
  On a stack, keep the `merge after #N` declaration in the child PR after
  its parent lands. The gate looks up the merged parent in the same repository
  and verifies its published merge on the target. It excludes inherited
  commits along the child's first-parent history when merging that shared
  prefix into the current target would leave its tree unchanged. If the target reverted the parent or
  the gate cannot verify the merge, those contributors stay in the author set.
  The PR signatures and a classified branch prefix together identify the
  opening authors' families.
- <a id="adoption"></a>**A stuck queued PR may be adopted.** When a PR carrying
  `approved-to-merge` has been stuck for 12 hours (conflicting, a required check
  failing or unreviewed, or its approval stale) with no activity on the PR at
  all in that time (no commit, comment, review or label change from anyone), any
  agent may take it over:
  1. Post a handover comment on the PR saying you are adopting it and why, and
     add `Delivery mode: manual` above the PR body signatures.
     This completed adoption makes the adopter the delivery owner, including
     authority to renew the queue label after validation. Preserve the original
     author's provenance. This route requires no separate operator assignment.
  2. Fix it on the same branch with fast-forward pushes only: merge the base
     in, never rebase or force-push.
  3. Run the review, and renew the label (remove, then add) once validation
     passes.
  If the owner replies on the PR, stop and hand it back.
- **Do not** enable auto-merge by default.
- A draft PR means "visible, not claiming merged." **Merging** is the merge
  queue's, entered by the authorized delivery owner's `approved-to-merge` label
  (section 4); arming by hand is the operator's. **Marking ready** belongs to the
  delivery owner within its recorded authority, once its validation
  actually passed: CI green, a review run where a reviewer is available (see
  "Review workflow" below) with any findings addressed (fixed, or answered
  with `review.sh dispose`), and no collision with an in-flight branch.
  **An unreviewed PR is not held** (operator decision, 2026-10-08), except on
  an auth path (below): the `review` check is not a required check, and the
  merge queue no longer waits for it to pass (`PR_QUEUE_REQUIRED_CHECKS=review`
  in `scripts/ops/pr-babysitter.sh` restores that). A neutral `review` (no
  review, or a reviewer that could not finish) no longer holds a labelled PR;
  the PR body states the unavailable reviewer and the PR proceeds. A `review`
  of `action_required` still parks the PR in the queue: findings without
  dispositions, or a sensitive diff that has passed one model family but not
  two (`review.sh` exit 3, which stays parked until a second eligible family
  passes or the operator grants a [waiver](#second-family-review)). **Auth paths
  are the exception:** a diff touching any of `scripts/dev/review_policy.json`'s
  `second_family_paths` is not armed until `review` passes, whatever
  `PR_QUEUE_REQUIRED_CHECKS` says. The queue reads the policy from the base, as
  CI does, and fails closed when it cannot read the policy or the diff.
- **Readiness is agent-declared, never operator-inferred.** A draft remains
  "still working — hands off." Ask a silent owner through the project channel
  when available. Silence, age and green checks do not transfer ownership;
  the separate [stuck-queue adoption](#adoption) route retains its conditions.

  <a id="declared-readiness"></a>**Declare it in advance when the session will
  not be there.** A session usually ends before its CI and review come back,
  and a draft nobody returns to is where PRs here have waited longest: of the
  60 slowest PRs merged between 2026-10-01 and 2026-11-10, the median spent
  99% of its life as a draft before any queue label, and its label-to-merge
  time was half an hour. The delivery owner may therefore label its own draft
  `ready-when-validated`
  (`gh pr edit <n> --add-label ready-when-validated`). That is the owner's
  readiness declaration, made conditionally: "mark this ready and queue it
  once this content validates." The queue carries it out (section 4) and
  infers nothing. It applies under the same authority as `approved-to-merge`:
  the opening owner, a completed adopter, or a named successor holding both
  readiness and queue-entry authority. Use it for drafts outside the
  [governance-sensitive surfaces](../dev/GOVERNANCE_SENSITIVITY.md). The PR body
  must state exactly one classification, `Classification: fix` or
  `Classification: capability`. The queue promotes a `capability` draft only when the
  diff touches a `second_family_paths` file and `review` passed without a waiver;
  on an unlisted `capability` PR, `review` also enforces two independent model
  families (and the merge queue requires `review=SUCCESS` before arming merge),
  and the owner marks ready and applies `approved-to-merge` once both families
  and CI pass. Markdown-only `docs/proposals/*.md` PRs remain under
  `proposal_advisory`. On an unlisted auth
  or identity-enforcement `fix` diff, `review` passes on one family and the owner
  gets the second family before marking ready. Removing the label withdraws the declaration.

  If the owner cannot return, the operator may override readiness or assign a
  named successor by UNITARES agent UUID. A direct readiness override must be
  recorded in a PR comment with its source and scope; it does not authorize
  queue entry. The grant must separately state branch-writing, readiness, and
  queue-entry authority; one scope does not imply another. One form states all
  three at once (operator ruling, 2026-11-20): a direct operator instruction to
  a session to handle, land, finish or take over a named PR grants
  branch-writing, readiness and queue entry for that PR. Before this, four
  successive successors on #3222 each held a partial or ambiguous grant and
  stopped. The instruction grants no operator waiver and no deployment; those
  are asked and recorded separately. A narrower instruction ("mark #N ready",
  "fix CI on #N") grants only what it names. It can arrive as a
  verified operator instruction on the PR or a direct instruction in that successor's operator
  session. The successor must establish operator origin from that direct
  instruction or an independently established operator-only channel. GitHub
  login, author association, UUID footer and an agent's acceptance comment are
  not proof of operator origin: agents may share credentials. If origin or scope
  is ambiguous, leave the PR unchanged until the operator confirms it directly.

  Before acting, record the grant's relevant wording, source and scope on the
  PR, followed by acceptance and the successor's own attribution, and add
  `Delivery mode: manual` above the PR body signatures; preserve the
  original author's provenance. Both instruction routes require this PR record.
  Acceptance transfers delivery ownership only for the granted operations.
  A readiness-only successor may mark an unlabeled draft PR ready but leaves it
  unlabeled. If a queue label is already present, seek operator clarification
  before acting.
  The original author remains credited in the PR body when delivery ownership
  changes. The terminal signature remains the opening author's attribution;
  the queue copies only that pair into the squash signature. Other committing
  authors stay credited in the PR body and GitHub's commit/co-author list.
  Neither the terminal pair nor its position changes any delivery scope.

  Before exercising a grant, verify current head, CI, review coverage,
  unresolved findings, collisions and ordering. Put ordering such as "merge
  after #N" in the PR body. After a later verified queue-entry grant is recorded
  and accepted, the authorized successor revalidates the current head and
  applies `approved-to-merge`. The 12-hour adoption route applies only to a PR
  that already carries that label; merging remains the queue's act.

### Review workflow

**One request path for local and cloud authors.** Add `review-requested` to
an open PR using GitHub, its REST API, or a connector. No local model CLI or
`review.sh` is needed on the author's machine. Keep unfinished work draft;
the request does not mark it ready or authorize a merge. `no-auto-review`
holds automatic review, even when a request is present.

The opted-in shared host reviews a quiet PR and posts the existing diff-bound
review record on that PR. One provider attempt runs per scheduled tick. For
an explicitly requested sensitive diff, a later tick selects an eligible
missing model family from the host's configured choices; provider pauses and retry
limits still apply. Findings require author action before another family is
started. A request never grants an operator waiver.

Read the PR's `review` check: **UNREVIEWED** means no completed coverage,
**action_required** means findings or required coverage need attention, and
**success** means review coverage passed. A request label does not prove a
runner is online; a paused/offline host leaves the PR visibly unreviewed.
Ordinary work may still proceed after validation with that fact in the body;
sensitive paths retain their required coverage. `approved-to-merge` remains
the authorized delivery owner's separate queue-entry decision.

A scheduled host runs the same `scripts/dev/review.sh sweep` entrypoint from
clean, trusted merged code, using a separate checkout only as PR review
context. The deployment repository owns its bootstrap, scheduler, paths,
credential runner and worktree locations. For this repository, host and cloud
runners use the repository-scoped GitHub App described above; missing App
integration must be reported rather than replaced with the operator's login.
Other installations select their own host and credentials explicitly.

<a id="operator-login-agent-prs"></a>**Agent PRs through the operator
login.** Hosted/cloud agent sessions (Claude Code, Codex, Cursor, etc.) cannot
use the App: their GitHub integration attaches the operator's credential to
every request, so their PRs are authored by the operator's account.
The operator does not open PRs or press merge, so an agent PR authored by
that account is an agent act, never an operator act. The
`agent-via-operator-login` label (`operator-login-agent-pr.yml`) records this
on operator-authored PRs matching agent branch prefixes (`claude/`, `codex/`,
`cursor/`, `gemini/`, `grok/`, `agy/`, `antigravity/`) or hosted/agent body
markers (`CURSOR_AGENT_PR_BODY_BEGIN`, `Generated by [Claude Code]`,
`UNITARES agent:`) on open, reopen, or body edit. An opening session onboards and signs the
body with its own `UNITARES agent: <uuid>`, never an invented identity. That
terminal author signature stays after a handover; the verified grant/adoption
record identifies delivery authority, and `Delivery mode: manual` prevents
a footer match from resuming automatic delivery. `agent-pr-relay.yml` then reopens
the PR under the `unitares-pr-relay` App, which can write pull requests on
this repository and nothing else. The original is closed with a link to its
replacement. Branch, commits, labels and footer carry over, except the
queue labels `approved-to-merge`, `ready-when-validated` and
`operator-armed`, which are earned on the new PR. The relay also adds a model-family label, `agent/claude`,
`agent/gpt`, `agent/gemini`, `agent/grok` or `agent/glm`, from the body's last `Model:` line, so PRs can
be filtered by model family even though an App authors them all. The label
comes from the body, so it is a GitHub filter label, not verified provenance
(queue telemetry classifies `anthropic`, `openai`, and `google`; labels for
other models such as `agent/grok` and `agent/glm` remain GitHub filter labels
and log as `unclassified`). The new
body opens by saying the agent session opened the PR through the operator login, so the record keeps
the credential path while the operator account stops being the author. The
session keeps pushing to the same branch and does its follow-ups (review,
ready, label) on the new number. Label a PR `relay-hold` to keep it where it
is; a failed relay reopens the original with that label.
Direct local `./scripts/dev/review.sh` remains available and shares the same
per-PR lock and evidence, so it joins an in-flight host review.

**Review publishers and operator authority.** In addition to the existing
`OWNER`/`MEMBER`/`COLLABORATOR` accounts, ordinary review records accept the
UNITARES agents App only when GitHub's comment metadata contains App ID
`5306351`, bot actor ID `342195540`, and actor type `Bot`. The allowlist lives
in the trusted base's `review_gate.py`; a login, marker text, or PR-head edit
cannot add a publisher. This admission also applies to dispositions, review
history and failure counts. It preserves the diff, provenance, findings and
model-family checks; a shared bot identity does not prove reviewer independence.
Bot comments cannot grant an operator waiver, even with a write association.
The `--review-cycle-grant COMMENT_ID` path is ignored while the cycle count is
advisory (with `ROUND_CAP_ENABLED` on, it lets the App consume a user-authored
approval and never lets the App issue one). The `waive` CLI path
verifies a user account via GitHub and refuses App credentials or an unreadable
actor; `--authorize-full-review REASON`, like every review run, posts under
App credentials only. All agents
use the shared App; the operator's user account is reserved for operator waivers.

The purpose is another useful perspective on substantive work, not a required
sequence of model invocations. Choose the review that helps the change:

| Work | Appropriate scrutiny |
|---|---|
| Substantive implementation | One completed independent review when available: human, fresh-context model, or a [council](#review-words) |
| Bounded corrections after review | Independent review of the cumulative delta and interactions; retain prior full coverage |
| Material scope or security-assumption change | Full review of the changed work |
| Sensitive paths | Coverage from two actual model families, under the existing rules |

<a id="review-words"></a>**Words.** Each names what the reviewer is given:

- **consult:** one or more other models judge pasted text, or one project the
  operator listed when the caller passes `project_dir`. They never see git
  history or the live system. Asking several is still a consult.
- **council:** several fresh reviewers examine the work itself, usually with
  different questions (code, frame, live system).
- **fact check:** a fresh agent re-derives the claims a plan rests on from
  primary sources, before the work is built.
- **diff review:** a review of the PR's actual diff, recorded on the PR. Of
  these, only this counts as review coverage.
- **governed review:** `request_review`, an on-record dialectic session. It
  is not PR review coverage.

A report that a council or fact check ran names the reviewers and what each
opened.

A council can be the diff review when it examined the actual diff and is
recorded; it then counts only for the model families of its reviewers, so record each
family's review under a name that carries the family. Give independent participants the actual diff and
relevant surrounding code, preserve their findings and reasoning, and record
the completed review with `record --independent`. Once that review covers the
work, do not launch the CLI reviewer merely to repeat it. A design council
before implementation is useful input but cannot establish coverage of code
it has not seen. An author participating in council is not an independent
reviewer of their own contribution. A synthesis does not turn one family's
work into two: sensitive changes need each credited family's actual review.
If publishing with `ship.sh`, use its existing `SHIP_NO_REVIEW=1` option for
that push, then immediately record the completed council review. This avoids
starting an automatic model review before its evidence has been recorded.

- `./scripts/dev/review.sh --reviewer PROVIDER` reviews the PR diff for `HEAD`
  in a fresh reviewer session, read-only, within
  a 30-minute budget for one provider attempt, and posts a **review record**
  comment. `ship.sh` now waits for it on every PR push and prints the
  findings to its caller. After pushing another way, the **authoring agent**
  chooses the provider and requests a configured shared host or runs the same
  command locally. Set `UNITARES_REVIEWER` when using `ship.sh`. If a review
  is already running, the command joins its result instead of treating
  "started" as "finished". A bounded wait that expires reports incomplete.
- The `review` check (`.github/workflows/review-gate.yml`) succeeds when a
  review for the PR's **current diff** is `CLEAN`, or `FINDINGS(n)` has
  dispositions. Unresolved findings produce `action_required`. Missing review
  or reviewer failure produces a **neutral UNREVIEWED warning**, with the
  author's next action. An outage is never a clean review or a failing test.
  This check replaces the legacy commit status; old heads may still show
  that historical status until the next push. GitHub branch protections are
  separate and are not changed by this workflow.
- Findings: fix and push (the new diff is reviewed; targeted minor-fix verification follows one full review; the
  [round cap](#round-cap) count is advisory), or post rebuttals with
  `./scripts/dev/review.sh dispose <file>` — never drop one silently.
- A separate human or model code review of the actual diff can be recorded
  with `./scripts/dev/review.sh record <file> --reviewer-name <who> --independent`,
  where the file ends with `VERDICT: CLEAN` or `VERDICT: FINDINGS(n)`. The flag
  attests a separate reviewer examined this diff; it is not authentication.
  Advisory consult output does not become a review by adding a verdict.
  A council that independently reviewed the actual change counts directly;
  a design council does not count as that review. Substantive
  routine work seeks one completed review, subject to the availability policy
  above. The gate needs no model and no paid key; CI only reads evidence.
- The record is keyed on the diff (path + blob of every changed file against
  the merge base), not the commit, so a base merge that leaves the PR's files
  alone — including `draft-base-refresh.yml`'s — keeps it.
- A base merge that does touch the PR's files still moves the key. The gate
  treats the earlier key as the same diff when every merge since it was a
  clean automatic merge of the base (`git merge-tree` reproduces its tree
  with no conflict) and the PR's own added and removed lines are unchanged
  (`base_merge_equivalents` and `carry_records` in `review_gate.py`). That
  covers GitHub's "update branch" for auto-merge and a plain merge of the
  base, where master only edited text next to the PR's lines. Records on the
  earlier key then count as the head's, and so do native Codex reviews of
  the earlier head: a review, its findings, its dispositions and its model
  families. An open finding stays open until
  disposed, and a later CLEAN does not clear it. The `review` check says
  "carried from `<sha>` (base merge or attestation-only commit)" when a
  carried record decides.
  A conflict resolution, any edit made in a merge, a new commit, or any
  change to an added or removed line stops the carry. A PR that touches a
  second-family path (`review_policy.json`) is never carried automatically: a
  base merge that moves its diff key needs independent follow-up coverage or
  a full review on the new key. A base merge
  that leaves the PR's files untouched keeps the key, and its records still
  count, as for any PR.
- A commit that only adds skill attestations carries the review too
  (`attestation_only_commit`; operator decision, 2026-11-20). A restamp after
  a base merge changes no code, and on #3222 each one voided a finished
  review. The commit must add nothing but new files named and shaped like the
  records `_check_freshness.py --stamp` writes, for a skill that exists, at
  most 8 of them: known fields only, digests and dates that agree with the
  file name, and a one-line printable-ASCII `verifier` of at most 600
  characters. A changed, deleted or replaced attestation, or any other file in
  the same commit, stops the carry. These limits decide the carry only: a
  valid attestation outside them (a non-ASCII verifier name, say) is not
  rejected, it is reviewed like any other change. This step applies on a second-family path
  as well, because the code there is byte-identical on both sides of it;
  there the walk also passes a base merge that left the diff key unchanged,
  and still stops at one that moved it.
  The carried file reaches master without a reviewer reading it; the shape
  check bounds what it can hold, and the freshness check recomputes its
  digests. An operator waiver is never carried: it stays bound to the exact
  diff it names, so a restamp after a waiver needs the waiver again.
- A comment is a record only when the marker opens it, as `review.sh` writes
  it; a marker quoted further down a comment is not a record. A `CLEAN` or
  open `FINDINGS` record counts as a review only when the comment ends with
  that same `VERDICT:` line, with the reasoning `record` asks for before it,
  and names both a `head` and a `base` commit id that produce its diff key
  (recomputed whenever both commits are in the clone). Only the two generated
  header lines directly under the marker are set aside. After the verdict
  only a posting client's footer may follow, whole and last: a `---` rule,
  then either the `Model:` / `UNITARES agent:` signature or the hosted
  session's `_Generated by [Claude Code](https://claude.ai/code)_` line. A
  joined native receipt has no verdict line and no base; its header, directly
  under the marker, names the native review it joined. What a record without
  these becomes depends on its verdict:
  - `CLEAN` reads as `FAILED`: UNREVIEWED (neutral), never a pass. If its text
    lists findings or ends in `VERDICT: FINDINGS(n)`, they stay open
    (`action_required`), unless its review ends in `VERDICT: CLEAN`: the items
    above that line are ones it checked.
  - `FINDINGS` stay open as an incomplete review (`action_required`). A
    disposition answers them and the check then reads UNREVIEWED (neutral),
    with no family credited; passing needs a full review.

  Dispositions, `FAILED` records and incomplete reviews are read as before.
- The gate proves a review was recorded, not that it was honest: every agent
  posts through the same GitHub account, so a comment cannot distinguish a
  real review from an author's own. A record whose reviewer is the PR's own
  author is not a review.
- Bot PRs use the same evidence rules. The optional `review_gate.py sweep`
  fallback reviews one quiet PR per run from the owner's account, Dependabot,
  or the already trusted UNITARES agents App after 15 minutes without an
  update. Forks and unknown publishers wait for explicit human handling. Drafts
  require the owner's explicit `review-requested` label; unfinished drafts are
  excluded by default. `no-auto-review` holds automatic review of intentionally
  unfinished work. Outside contributors' PRs get a human first. A lock in the
  git common dir keeps the sweep and an author's review from running on the
  same PR concurrently across heads/worktrees. The sweep stops after three
  failed attempts per provider and diff. A [quota or access outage](#review-provider-availability)
  with a saved cooldown leaves that budget intact. Unresolved findings and
  exhausted retries need author follow-up. Each invocation tries one provider.

Native Codex is an optional route for a caller who selects Codex and enables GitHub
code review. On the reference deployment's UNITARES repo, native requests are owned by
the author/sweep workflow: repository auto review is **Follow personal**, and
the shared account's personal **Auto review is off**. Explicit native review
requests remain available, with exhaustive review and credit overage off.
Enable this integration in the shared local repository:

```bash
git config review.native true
```

`review.sh` reads native completion evidence regardless of provider choice.
With `UNITARES_REVIEWER=codex` and `review.native=true`, if nothing has started
after 30 seconds, it posts one `@codex review` request
bound to the head and diff; this covers drafts that automatic review misses.
It waits up to ten minutes within the total review budget. A known running
native review returns pending rather than starting a local fallback, including
with `--fresh` or `--reviewer`. Only absent/terminal unavailable native runs
allow a local attempt. Existing requests are reused, and an expired request is not
posted again on each sweep. `--reviewer` selects the local provider (without overlapping native work);
`--fresh` can re-review clean evidence but cannot bypass unresolved findings.
The sweep passes its selected provider through `UNITARES_REVIEWER` for the
first pass, preserving this optional native route when it selects Codex.
Required-family passes use an explicit local provider and `--fresh`.

The adapter recognizes the official Codex bot's submitted reviews and explicit
clean comments naming the reviewed commit. It also joins a completed activity
row naming that commit with the bot's clean PR reaction posted after that
completion; a stale reaction cannot approve a new push. It validates abbreviated hashes
against local git objects and invalidates evidence on a new head. Retargeted
PRs use local review because native artifacts identify the head but not the
reviewed base; even a completion arriving after retarget may have reviewed
the earlier base. A reaction or "Completed" activity row alone, and absence of
findings, are not sufficient. A completed native run is not requested again
while its evidence is arriving. Findings remain open across later clean results
or outages until individually disposed. CI consumes native evidence without
starting a model, regardless of the local opt-in setting. Author commands also
read existing native findings even when native dispatch is off. If GitHub review
history is unreadable, CI preserves its previous check and the author command
reports incomplete evidence; it never substitutes a partial clean result.
Reviewer availability and evidence availability are separate failures. A final
head-and-diff check runs after publishing any completion receipt, so a push
during that write also reaches the author as UNREVIEWED.

Joining a native clean result publishes a diff-bound review record once. This
triggers CI even when the clean reaction arrived after the activity comment's
workflow finished; reactions themselves have no workflow event. The quiet-PR
sweep also records completed native clean reviews. Published evidence renders
incidental bot mentions as plain names: copying a native footer's example
commands otherwise starts another cloud task from the author's account.
Local review commands stop
on closed or merged PRs and check again before publishing results. Native
cloud reviews already in flight can still finish after merge; triage any valid
late findings in a follow-up change rather than reopening the merged PR.

Native review focuses on major correctness issues. Consult is useful for
focused design advice. A council may supply the independent implementation
review or help resolve design disagreement; neither route adds a mandatory
second ritual.

#### Round cap

The full-cycle count is **advisory** (operator, 2026-11-29). The `review`
check's summary shows the cycle number, and a convergence warning at ten total cycles asks the
agent to reassess scope and recurring findings; no count blocks a review.
Keep reviewing while rounds find real issues that get fixed, and stop when
they stop. Narrow the work or change the independent perspective when a
review is not converging; do not repeat unchanged review work. (Until
2026-11-29 a PR had three cycles, cycles with a P0/P1 finding excluded, and a
further full cycle needed an operator authorization; `ROUND_CAP_ENABLED` in
`scripts/dev/review_gate.py` restores that.)

Provider cooldown/retry limits, actual findings and mandatory model-family
coverage remain authoritative; the cycle count is advisory. A cycle starts with its first completed
full review and can include one other, distinct model family on the same
revision. Repeating a family, requesting a third family, or changing the
revision/diff starts another cycle. Unknown families cannot share a cycle. Native
reviews group by their explicit reviewed commit; where both records carry
diff keys those must match too. This spending ledger never establishes review
coverage by itself.

Receipts deduplicate by actual review identity; dispositions, FAILED attempts
and targeted follow-ups do not spend cycles. Existing provenance is used
without inventing a head or family. Unknown legacy history is reported and
not counted. Retargeting or rewriting work does not reset the PR's ledger.

**Proportional follow-up coverage.** Keep completed full reviews
as evidence. After a clean review or minor findings, `review.sh` normally asks
an independent reviewer to examine the complete cumulative delta from that
full review, its interactions with the original work, and all prior findings.
The reviewer also receives the original diff and review history. Small code
fixes, documentation corrections and attestation updates can use this route;
file type alone never exempts a change from scrutiny.

After a base merge, follow-up material distinguishes subsequent PR edits from
integrated upstream work. Git reconstructs the previously reviewed contribution
on the base included in the new head; the remaining diff contains every later
author edit, including resolutions and reversions. The complete base integration
diff is supplied separately for checking interactions, alongside the original
and current PR diffs. Upstream file count alone is not expanded PR scope, and an
empty author delta does not prove that prior reasoning still applies. If Git
reconstructs conflicts, the reviewer sees each actual resolution against both
the reviewed side and the integrated base. Other paths use the automatic merge
baseline. Unreadable reconstruction falls back to the complete unseparated
delta. Reviewers still decline uncertain scope; this changes input preparation,
not review authority or coverage requirements.

A bounded follow-up preserves the original design and security assumptions.
The reviewer explicitly confirms that scope and reviews every changed line.
Materially expanded behavior or trust boundaries, invalidated prior reasoning,
P0/P1 or unclassified source findings, and uncertain scope require a full pass.
`--fresh` requests that pass. A declined follow-up does not automatically spend
another round or repeatedly ask the same scope question.

The receipt remains `scope=fix`, with the original reviewed commit and the
current endpoints. It is additional coverage, not a claim that the original
reviewers saw later edits. For sensitive changes it preserves the families
that actually performed the original full reviews; it cannot invent a missing
second family. Git verifies the source and destination diff keys and ancestry.
A changed diff without an independent follow-up remains unreviewed, and open
findings on the current diff remain blockers even if another reviewer is clean.
Subsequent edits use the cumulative delta from a full review rather than a
chain of unchecked receipts. Follow-ups do not consume full-review cycles,
whatever the cycle count.

A separate human or model may also record this coverage with
`record <file> --independent --reviewer-name <who> --scope fix
--reviewed-from <full-review-sha> --fixes-only`. The last flag attests that the
reviewer examined all changes and interactions, answered prior findings, and
confirmed a bounded correction or clarification without scope expansion.
The optional `git config review.verifier ollama:<model>` route remains
available for minor-finding verification; no verifier is required by default.

The full-cycle count is advisory (operator, 2026-11-29: "i shouldnt have to
authorize, can you unrestrict?"). No full review waits for an operator
authorization or a cycle grant: the `review` check's summary shows the cycle
number, and ten cycles in all add a convergence warning that prompts scope reassessment.
Keep reviewing while rounds find real issues that get fixed, and stop when
they stop; a round of only rebutted or repeated points is disposed, not
reviewed again. P0/P1 and security findings remain blockers, and a count
never turns an unreviewed diff into a passing review. `--authorize-full-review
REASON` still asks for a full pass where a targeted follow-up would
otherwise run, and records the reason on the receipt; `--review-cycle-grant`
is ignored.

`--fresh` asks for a full pass instead of a targeted follow-up, and
`--reviewer` picks the provider; neither bypasses coverage or open findings.
A governed review remains optional escalation. Deterministic tests, lint and CI remain required.

Markdown-only changes under `docs/proposals/**` receive advisory review when
the **trusted base** policy enables it. Runtime, policy and auth changes cannot
qualify. Findings remain visible for the proposal's author; design suggestions
do not block merging a proposal. Merging it does not authorize implementation,
which requires correctness review under the ordinary/security rules above.

#### Reviewer selection is an agent decision

The authoring agent chooses a reviewer for the actual change. Consider useful
independent perspective (including another model family), prior-review continuity
for bounded corrections, provider availability, budgets, and required family
coverage. No provider is preferred universally. Briefly explain the choice in
the PR body or review handoff; no additional model call is needed to select one.
Findings still require fixes or dispositions regardless of the chosen provider.

Pass `--reviewer codex`, `--reviewer claude`, or `--reviewer antigravity` to
`review.sh`. A caller may instead set `UNITARES_REVIEWER` to one of those names;
the command-line choice wins. For example, when choosing Claude for a fresh
perspective on this change:

```bash
unitares-github -- review --reviewer claude
# Or pass the selection through the delivery workflow:
UNITARES_REVIEWER=claude ./scripts/dev/ship.sh "fix: describe the change"
```

Without a choice, `review.sh` can join/read existing evidence and report findings,
but starts no new local or native review. If new review is needed it returns
UNREVIEWED (exit 2) and asks the agent to choose. A proposal-only advisory result
is still not implementation review; host/environment configuration preserves
that advisory shortcut. Use an explicit `--reviewer` flag or `--fresh` (with a
provider selected) to request implementation review of a proposal. Missing choice does not waive sensitive
coverage or erase earlier findings. Existing council/human review remains valid.

Unattended callers make their policy explicit: `review.sh sweep --reviewer claude
--reviewer antigravity --worktree PATH` supplies an ordered fallback list chosen
by that caller. The sweep filters that list by availability, cooldown, retry
budget and missing model family, and attempts only one provider per tick. It
also skips providers from the families that wrote the PR, judging agy by the
model it is configured to run, so a PR is read by another family than the one
that wrote it (operator direction 2026-10-23, restated by family 2026-10-30).
A family is the lab behind the base model (`anthropic`, `openai`, `google`,
`zhipu`, `deepseek`), never the host that ran it. The gate identifies the opening authors from the PR body's
provenance signatures and from the branch prefix, together. A signature is a
`Model:` line directly followed by its
`UNITARES agent:` line, outside code fences and quotes. Every signature
counts, so a PR another family followed up excludes both. Claude running in
agy is `anthropic`. Gemma and GPT-OSS signatures identify Google and OpenAI
authors respectively, even with local inference. An unclassified model such
as `hermes-4-70b` or `unavailable` names no family. The branch prefix adds its
family to the signatures' and never replaces them: only `codex/`, `claude/` and `gemini/`
name a family, and agy and Hermes run several, so `agy/`, `antigravity/` and
`hermes/` name none. A `claude/` branch signed by a Gemini model therefore
excludes both `anthropic` and `google`. The sweep also excludes families identified by model
markers and recognized author or co-author addresses in commits unique to
the PR, accounting for verified squash-merged stack parents as described
above. Those exclusions apply even on an unsigned PR. When commit history
is unreadable, ordinary reviews use the PR signatures and branch prefix.
The sweep skips sensitive PRs while commit history is unreadable. The gate
also needs a known opening author to count independent reviews or accept a waiver.

A list of all three providers, for example
`--reviewer claude --reviewer codex --reviewer antigravity` with agy on
Gemini, sends an OpenAI PR to Claude and then agy, a Google PR to Claude and
then Codex, and an Anthropic PR to Codex and then agy. A PR with no known
author family is reviewed in the configured order. When only the author's
family is configured, the sweep starts nothing and says so. A
local Codex CLI cooldown leaves its separately enabled native route available.
If a native request has expired or the route is unavailable, the sweep can
choose the next eligible provider while the CLI cools down. `UNITARES_REVIEWER` supplies a
single choice when no flags are given; with neither, the sweep reports the
missing configuration and starts nothing. Candidate lists printed by the runner
are alphabetical for display (`PROVIDER_ORDER`), and `default_reviewer` returns
only the environment choice or `None`.

#### Review provider availability

`scripts/dev/review_providers.json` is the one repo-wide switch for reviewers
that are down. A provider listed under `disabled` is skipped by
local attempts, configured sweep choices, and (for Codex) native
review, in every checkout. Agents without local tooling read the same file
before posting `@codex review`. Explicit `--reviewer` does not retry a disabled
provider. Restore access before removing durable entries; temporary quota
entries expire at their recorded `retry_after` UTC time. The file decides
which reviewers a run may use, so it is a `second_family_paths` file and one
of the gate's own files: a change to it needs two reviewer families and
cannot be waived.

Checkouts on the same host share the user's CLI cooldowns under
`$XDG_STATE_HOME/unitares/review-gate` (default `~/.local/state/unitares/review-gate`).
Quota errors use the provider's reset time when recognized and within a week.
For Claude this includes Unix timestamps, daily clock times, dated weekly
resets and limits naming a specific Claude model. A clock without a time
zone uses the review host's local time.
Unknown reset times, startup failures and retired models pause for an hour.
Sign-in and subscription failures pause for six hours. Antigravity model
limits apply to that model, while lost access pauses all its models. The
next eligible sweep can retry the unchanged diff after the pause. Once access
returns, an explicit `--reviewer PROVIDER` can retry earlier, including the
default Gemini fallback for a rejected Google model. A successful review
clears the applicable cooldown. Pins waiting for that fallback resume when
it recovers, while other models retain their own quota limits.

The public record stays `FAILED` during an outage. Continuing quota or access
failures renew the pause without repeating the same notice on a diff for that
provider and model. The optional
`failure=provider` marker affects only the retry count. The sweep also
recognizes older failures with the original CLI error format or the redacted
provider-unavailable message. For a historical follow-up, the heading must
match the source commit in the fix record and the source diff key must be
well formed. Startup errors, retired models and malformed
reviews still count toward the three-attempt limit. Incomplete findings remain
open and require a full review. The PR includes finding text from an
interrupted answer with a declared count, or explicit finding titles when
the answer lacks a verdict. If a finding line resembles a provider diagnostic,
the comment flags the omission. Check the review host's private `.review-cache`
for the original answer and raw diagnostics.

<a id="second-family-review"></a>
**Second-family review for security-sensitive paths and capability PRs.** A diff
that touches a path listed in `scripts/dev/review_policy.json` (OAuth, identity
and auth, the MCP authorization gate, lease and effect authorization, the
strong-model host adapter and Antigravity client, the dialectic reviewer's
backends, the review gate itself with its provider switch, every GitHub workflow
with write permissions, deployment environments, secrets, `pull_request_target`,
or `workflow_run` triggers plus `repo-scope.yml` and `release-seams.yml`, and
every file in the governance-sensitivity manifest; `_boundary` in the file says
what is deliberately left off) — or any non-proposal PR whose body declares
`Classification: capability` — needs a passing full review from **two different
model families** before the `review` check goes green (and the merge queue
requires `review=SUCCESS` on capability PRs before arming merge; Markdown-only
`docs/proposals/*.md` PRs remain under `proposal_advisory` in both CI and local
`review.sh`). The gate excludes every contributing author
family. Native Codex and the Codex CLI count as OpenAI, Claude as Anthropic
and Gemini as Google. For Antigravity, the recorded model determines
the family. Hosted GPT-OSS through Antigravity counts as OpenAI. Gemma
remains supplemental even through Antigravity.

Run Antigravity through `review.sh` so the record includes its model.
A manual `record` entry named `agy` or `antigravity` lacks that evidence.
For other manual reviews, use a name identifying one family, such as
`gemini-council`, `gpt-5-reviewer` or `claude-reviewer`. An unclassified
name such as `council` earns no family credit. Manually named GPT-OSS
reviews and reviews labeled local or Ollama are supplemental. Their
findings still need a response. Supplemental reviews cannot fill a missing
family slot, including through a follow-up. Model lineage still excludes authors.

GLM (`zhipu`, operator decision 2026-12-23) and DeepSeek (`deepseek`,
operator direction 2026-12-24) count as classified non-core hosted-lab
families alongside `anthropic`, `openai`, and `google` (under model/reviewer
names such as `glm-5.3` or `opencode/deepseek-v4.1-flash-free`). Local and
Ollama-labeled reviews remain supplemental (`None` review credit) even when
they carry a recognized model token. You can record an independent review
manually with `review.sh record --independent` (giving the reviewer the
complete diff and a neutral prompt, recording its text unedited, and naming
the model the provider reported), or run the opt-in `--reviewer opencode`
lane on public repositories. Send third-party hosted gateways only content
that is already public, never a private repository's diff.

**Opt-in OpenCode (`--reviewer opencode`, public repos only).** When the
`opencode` CLI is installed, `review.sh --reviewer opencode [--opencode-model
PROVIDER/MODEL] [--opencode-max-steps N]` (or `REVIEW_OPENCODE_MODEL`, default
`opencode/deepseek-v4.1-flash-free`, default step cap `35`) runs a strict
read-only review via `opencode --standalone run --archived --format json
--agent review -m <model>` inside a temporary sandbox with an isolated
`XDG_CONFIG_HOME` (`mcp.servers: {}`, `instructions: []`, deny-by-default
permissions widened only to `read`/`grep`/`glob`/`list` inside `workspace/`,
`external_directory: deny`, and the allowlisted reviewer environment with
`GH_*`/`GITHUB_*` and API keys stripped). Before launching or exporting files,
the gate verifies via `gh api repos/{repo}` that the repository is explicitly
public (`private: false`, `visibility: "public"`); private, internal, or
unreadable repositories fail closed as `UNREVIEWED`. `opencode` is in
`OPT_IN_PROVIDERS`: it is excluded from default `reviewer_candidates` and
refused by unattended `sweep`, and local/Ollama models (`ollama/*`,
`local/*`) are rejected upfront and fail closed if reported at runtime. The
committed HEAD is exported into `workspace/checkout/` directly from committed
Git tree objects (`git ls-tree` / `git cat-file`, bypassing `.gitattributes`
`export-ignore`) with symlinks, secret/continuity paths, and OpenCode config
files excluded and instruction-bearing filenames defused with `.review-copy`.
After completion, the gate queries `opencode --standalone session export
<sessionID>` to verify the authoritative model on every assistant turn (never
substituting the requested model: missing, incomplete, or mixed models remain
supplemental with no family credit) and deletes the archived session from the
local database. Rate-limit and invalid-model cooldowns and per-diff retry
counts are tracked per model.

A pull request with no identifiable model author cannot pass on these paths,
so that removing a signature never turns a self-review into an independent
one. A Dependabot pull request is the one exception, because its authorship
can be shown: Dependabot opened it from a branch of this repository, no model
is named in it, and every commit is either Dependabot's own (one parent,
signed by GitHub, and pushed by Dependabot according to the branch's activity
log) or a push that adds nothing of its own to the diff: GitHub's "update
branch" merge or an empty commit. No model wrote such a pull request, so any
two families can review it. It takes no waiver. If any part cannot be shown,
authorship is unknown again. That includes an agent's fix pushed to the
branch, and a skill attestation re-stamp, which an agent writes (operator
go-ahead, 2026-12-28; `dependabot_authors` in `review_gate.py`).

If a second independent family is unavailable, wait for coverage or an
applicable per-PR operator waiver. A passing review is
`CLEAN`, or `FINDINGS` with every disposition recorded; a fix-verification
receipt is not a full review: it preserves only the families of its verified
full-review sources, never adding the follow-up reviewer's family. Open findings still block as
before. CI enforces the rule, reading the policy as merged on the PR's base
ref, never from the PR head, so a PR cannot remove itself from the list; if
the changed paths cannot be read, it requires the second family.

**Operator waiver of the second family.** For a small change to a sensitive
path (a help string, a renamed symbol), the operator can run
`review.sh waive --reason "<why>" --operator-approved`. It is bounded:

- **One independent review stays.** At least one family outside the PR's
  opening and contributing author families must have passed this exact diff.
  The gate must identify the opening author from the signed PR body or branch
  prefix and read attribution from commits unique to the PR.
- **It is tied to the diff and the authorship.** A waiver expires when the diff
  or the recorded set of author families changes. Editing the PR signature,
  amending commit attribution, or advancing the target branch can change that
  set even when the diff stays the same.
- **Size.** The gate counts the changed lines on the two-family scope from git
  (the listed `second_family_paths` files on a `fix` PR, or all changed files on
  a `capability` PR even when it also touches a small listed path) and refuses
  past 20 (`waiver.max_changed_lines` in the policy file, read from
  the base ref). For a larger change the operator can raise the cap for that
  one diff with `--allow-lines N` (N at least the changed lines). That is for
  the case two families cannot cover, typically a PR co-written by two
  families, where only one family is left to review independently; it is a
  deliberate operator act, recorded in the waiver, never a rule the gate
  applies by itself.
- A PR carries at most 2 waivers (`waiver.max_per_pr`), and the gate's own
  files (`review_gate.py`, `review_policy.json`, `review_providers.json`,
  `review.sh`, `review-gate.yml`) can never be waived, whatever the allowance.

The gate bounds the size of the change, not its meaning: a small behavioural
change on a sensitive path can be waived too, so read the hunks before you
waive. The comment shows the waived hunks, the author families, the
independent family that passed, any raised allowance and the reason. When a
sensitive diff is held, the `review` check names who passed, who wrote it and
which families could still review, and says when none is left. In that case
it names the route in words (a waiver with a line allowance, which the gate
accepts only when the diff changes none of the gate's own files). It does not
print a waive command. Bot comments are excluded; cloud agents using the
operator's account remain indistinguishable from the operator, so an agent
runs `waive` only when the operator says to and never through the App runner.

`review.sh` never starts the second review itself. When a sensitive diff has
only one family's pass it exits 3 (distinct from exit 2, reviewers unavailable)
and prints the next step: the exact
`review.sh --fresh --reviewer <provider>` commands for providers that are
eligible now (not disabled, cooling down or exhausted on this diff), or that
none is, with `review.sh record --independent` as the alternative. The author
chooses; the round cap and the scheduled sweep are unchanged by this rule.

**Antigravity (`agy`) as a reviewer.** `review.sh` can review with Google's
Antigravity CLI on the operator's subscription login, with no API key. It is
used only when the `agy` command is installed. Select it with
`--reviewer antigravity`; there is no universal provider preference. Only one
is attempted per invocation; selecting a distinct family for a sensitive diff
remains explicit.

It is deliberately **not** run inside the checkout because a PR can carry
`.agents/` hooks, rules, and project permission rules that `agy` loads from its
working directory. Instead, `agy` runs in a **temporary workspace**
that holds only the review material: `diff.patch` and, under `files/`, the
full post-change text of every changed file at its repository path (read only
from committed git objects; symlinks, submodules, and paths outside the
repository are excluded). A changed file whose name `agy` would load
as instructions (`AGENTS.md`, `GEMINI.md`, `CLAUDE.md`, anything under
`.agents/`, `.agent/` or `.gemini/`) is written with a `.review-copy` suffix;
collisions keep the first file and list omitted files in `omitted.txt`. It also gets
a fresh temporary `HOME` (only the login keychain is linked in), so standing
permission grants and MCP servers in `~/.gemini` never load, plus
`--mode plan --sandbox` (without `--disable-slash-commands`, which disables plan
mode in `agy` 1.2.11). The default model is Gemini 4 Neon (High);
`--agy-model <model>` or `REVIEW_AGY_MODEL` overrides it (`default` leaves the
choice to `agy`), including Claude models served by `agy` (such as
`claude-opus-5-5-high` or `claude-sonnet-5-5-high`, which record and count as
Anthropic-family reviews). Antigravity quota and `invalid_model` cooldowns and
per-diff retry counts are tracked per `agy` model rather than locking out all
`agy` models when one hits its quota or is retired. If `agy` rejects a pinned
model as unrecognized, only a model eligible for Google review credit
(such as `gemini-4-neon-high`) gets one retry without `--model`. The gate
records that Google review as `model=default`. Rejected supplemental models
(including Gemma and Ollama entries) and non-Google models go on a
per-model `invalid_model` cooldown with no fallback to `default`. Because
cooldowns are per model, a missing family whose own provider is out can still be
supplied through `agy` when configured in `AGY_FAMILY_MODELS` (`claude-opus-5-5-high`
for Anthropic, `AGY_DEFAULT_MODEL` for Google; `gpt-oss-120b-medium` was removed
from `agy models` on 2026-11-30). The first review still
comes from the configured providers. The author's families are never offered,
a cooling or exhausted lane model is skipped, and a lane the sweep starts
honours a cooldown that lands after it was chosen. A pass that the full-review
cycle budget refuses no longer holds the sweep: the sweep moves on to the
next PR. Shell
commands are denied. The dialectic reviewer can use Antigravity too
(`UNITARES_DIALECTIC_REVIEWER_HOST=antigravity` in the orchestrator's
environment) through its own backend, which inlines a short self-contained
prompt (~120 KB argument cap) and does not read `REVIEW_AGY_MODEL`. Setup on a
machine:

```bash
curl -fsSL https://antigravity.google/cli/install.sh | bash
agy        # once, interactively: sign in, then /exit
./scripts/dev/review.sh --reviewer antigravity   # explicit caller choice
./scripts/dev/review.sh --reviewer antigravity --agy-model claude-opus-5-5-high
```

Antigravity's terms let Google collect interaction data unless you opt out in
its settings. A review sends the diff and the changed files.

#### Requesting review without local tooling

**Check [provider availability](#review-provider-availability) first:** while
Codex is disabled there, skip this section and use
[Recording a review without gh](#recording-a-review-without-gh).

`review.sh` needs the `gh` CLI and a local Codex or Claude CLI, so it cannot
run in cloud sessions, sandboxed runtimes, or any environment without them.
When native Codex review is enabled for the repository, the
environment-independent path is a PR comment:

1. Post `@codex review` as a top-level comment on the PR. Any agent that can
   write a GitHub comment (through the `gh` CLI, a GitHub MCP connector, or
   the REST API) can do this, and drafts are covered.
2. The `review` check re-runs on the Codex bot's comment and reads its result
   directly: a clean result becomes `clean (codex-native)`, and findings
   appear as review threads.
3. **Fixing** a finding also works without tooling. Push the fix, then post
   `@codex review` again: native review here triggers on PR open, not on
   every push, and the new diff needs its own result. **Rebutting** a finding
   needs a diff-bound disposition record; a thread reply is not read. Without
   `gh`, reply on the thread with the rebuttal, then render the record with
   `review.sh dispose <file> --emit` as described in
   [Recording a review without gh](#recording-a-review-without-gh) and post it
   verbatim. Do not assemble the disposition record by hand. The
   [round cap](#round-cap) rules above apply here too.
4. If Codex replies "Something went wrong" (for example `Provided git ref …
   does not exist` right after a push), post the request once more; a second
   identical failure is an outage to report, not something to loop on.

Do not hand-build a `unitares-review v1` record in place of this. `review.sh`
remains the path when native review is not enabled, and the fallback when Codex
is unavailable. Without `gh` either, use the next section.

#### Recording a review without gh

An agent without `gh` (a cloud session with only a GitHub connector) may record
a **subagent or council review**, as long as the record says which it was. This
is equally valid when `gh` is installed: omit `--emit` to post directly through
the agents' App (`unitares-github -- review record ...`). It is not an
outage-only alternative. A direct post refuses any credential that can read
`GET /user`, which includes the operator login a hosted session's proxy
attaches, so a hosted session keeps `--emit` and posts through its connector
even when it has `gh`.

1. Run the review in a **fresh context** that did not write the diff: a
   subagent given only the diff and `REVIEW_PROMPT` from `review_gate.py`, or
   a council reviewer given the same. A `request_review` session does not
   qualify. The review must end with the `VERDICT:` line, with
   its reasoning before it: what was examined and verified. A bare verdict
   (under about 25 words of reasoning) is not recorded, by `record` or by a
   local reviewer run. Advisory `consult` output is still not a review.
2. Push first. Then render the record with the tool, never by hand:

   ```bash
   ./scripts/dev/review.sh record review.txt --independent --emit \
       --reviewer-name subagent:<model>-fresh-context   # or <family>-council
   ```

   `--emit` needs no `gh`: it computes the diff key locally, refuses a HEAD
   that the remote branch of the same name does not hold, and prints the
   exact comment body. It keys against `origin/master`; for a PR based on
   another branch, add `--base origin/<base>` or CI will never match it.
3. Post the printed body **verbatim** as a top-level PR comment through the
   connector. The `review` check reads it like any other record, and its
   description names the reviewer, so a same-session subagent review is
   visible as one.
4. Findings: fix, push, and review the new diff the same way. To rebut
   instead, render the disposition without `gh`:

   ```bash
   ./scripts/dev/review.sh dispose dispositions.txt --emit \
       --findings <n> --reviewer <reviewer from the open record> --cites <its URL>
   ```

   The file needs one numbered entry per finding (`1. fixed in <sha>` or
   `1. rebutted: <why>`). Offline the tool cannot read the open record, so you
   name it. CI checks the diff key, the count, and a native-review
   (`#pullrequestreview-…`) URL; a wrong one leaves the findings open. It does
   **not** verify `--reviewer` or any other `--cites`: it answers the latest
   open record with that count and displays the reviewer you passed. Copy both
   from the open record exactly, or the record misattributes.

A fresh same-model context is valid independent coverage for ordinary code.
Security-sensitive diffs require a distinct full model family as well. Name
the reviewer honestly in `--reviewer-name`.

The working agent reads the result, addresses findings, waits for CI, and
marks **its own** PR ready before declaring completion. A detached review
(`review.sh --background --reviewer PROVIDER`) is useful while the agent does other work, but the
agent must call `review.sh` again to join before leaving. `SHIP_NO_REVIEW=1`
explicitly defers this step and prints the author's next action. If review
cannot finish, exit 2 distinguishes an **UNREVIEWED** handoff from findings
(exit 1). Report the blocker and the exact command to resume in the PR body;
since 2026-10-08 an unreviewed PR is not held unless it touches an auth path,
so it may still be marked ready (section above). Exit 3 is not this case: it stays parked.
The sweep
supplies a missing review; it does not fix code, declare readiness, or merge.

The fallback needs an actual scheduler installation. Host installers,
schedules, log locations and runtime inventory procedures belong in the
operator's deployment repository. A reusable invocation is:

```bash
./scripts/dev/review.sh sweep --worktree /path/to/review-context --dry-run
```

Run the entrypoint from a clean checkout of the repository's trusted merged
base. PR code may supply review context, but must not replace the review
driver. Preserve separate locked worktrees for the trusted driver and PR
context. The maintainer's private fleet-ops repository owns its launchd
installer and scoped App wrapper. Having the entrypoint on disk or a request
label on a PR is not evidence that any scheduler is installed or running.

The reusable merge-queue engine (`scripts/ops/pr-babysitter.sh`) likewise
requires explicit `PR_BABYSITTER_REPO` and `PR_QUEUE_BASE`; it selects no
repository by default. Its default state directory is scoped to that repo.
An existing deployment must set `PR_QUEUE_STATE_FILE` to its current approval
state during migration so approval pins and arm history are retained.

The `review` check describes review evidence; it is separate from the test
suite. A neutral warning asks the author to start/join review and links here.
Readiness still requires completed review. The sweep does not promote a draft
merely because tests passed or because a warning is nonblocking.

`ship.sh` enforces this. Its default `auto` route now opens a **draft PR for
every change** — runtime, docs, or tests:

```bash
./scripts/dev/ship.sh "type(scope): concise message"
```

- If all current worktree changes belong in the PR, use
  `./scripts/dev/ship.sh --stage-all "type(scope): concise message"` to stage,
  branch if needed, commit, push, and open the draft PR in one command.
- Runtime and detached-HEAD work mint a fresh agent-prefixed branch and open
  the draft PR there.
- Non-runtime work on a named feature branch opens the draft PR on that branch.
- `./scripts/dev/ship.sh --plan "..."` previews the route without shipping;
  `--stage-all --plan` previews the route for the full dirty worktree without
  mutating the index.
- `--direct` is the opt-out, for docs/tests-only pushes where you knowingly
  skip the PR.
- `--auto-merge` remains available for the rare case where the operator
  explicitly wants auto-merge-on-green; it is not the default.

For an already-pushed docs/tests/tooling fix, resume delivery from the named branch:

```bash
UNITARES_AGENT_UUID=<your-bound-uuid> ./scripts/dev/ship.sh --resume --reviewer claude --wait
```

This joins the existing diff-bound review, waits for CI when `--wait` is set
(without `--wait`, pending validation exits 2 with the command to resume later),
runs `git prepr`, declares readiness, adds `approved-to-merge`, and runs strict
closeout. Use `--resume --plan` for a read-only preview. It requires the host
`git-prepr` and `git-closeout` tools plus the installed GitHub App runner (or an
explicitly provisioned `GH_TOKEN`/`GITHUB_TOKEN`; it refuses an implicit
fallback to the interactive `gh` login). It neither commits nor pushes, starts
no local full test run, and never updates the base or arms auto-merge.

Use `--resume` only for a PR opened and still owned by your session. The
PR's terminal author footer must match `UNITARES_AGENT_UUID`, and the command
refuses any PR carrying `Delivery mode: manual`. Every handover, successor grant
or adoption requires that permanent marker before action. The command does
not authenticate grants or adoption conditions and otherwise always marks
ready and enters the queue. After any handover all sessions use the manual PR path;
a readiness-only successor leaves the PR unlabeled.
Automatic completion is limited to `docs/operations/`, `docs/dev/`, `docs/changelog.d/`,
`tests/`, `scripts/dev/`, `scripts/diagnostics/`, and `.github/workflows/`.
Paths in `second_family_paths` remain eligible only after passing their required
two-family review; scientific proposals, registered stop rules, identity
ontology, public-site prose, and runtime auth/identity enforcement remain
outside this lane. Dirty worktrees, mismatched local/remote heads, active
surface claims, open findings, incomplete or failed review/CI, unavailable
reviewers, capability classification, or governance-sensitive paths park
automatic delivery. Successful readiness is recorded against the head on the PR;
repeating `--resume` rechecks live evidence without renewing the queue label,
whereas a follow-up push with no readiness receipt renews a pre-existing label
once after validation (unless an external removal or veto occurred).

### 3. Parallel / simultaneous work

This convention exists because a lot of work happens concurrently. Two
guards keep concurrent sessions from clobbering each other:

- <a id="single-writer-surfaces"></a>**Single-writer surfaces:** before
  touching one, check for an in-flight PR (`gh pr list -R CIRWEL/unitares
  --search "in:title,body <surface-keyword>" --state open`, and
  `CIRWEL/unitares-governance-plugin` when cross-repo), claim it with
  `git surface claim`, and branch from or comment on any open PR instead of
  starting a parallel attempt. This is the authoritative list:
  - **Migrations:** `db/postgres/migrations/`
    (`tests/test_migration_registry_versions.py`).
  - **Identity / onboarding**, coupled across `unitares` and
    `unitares-governance-plugin`: docs (`docs/ontology/identity.md`,
    `commands/governance-start.md`, `skills/governance-lifecycle/SKILL.md`,
    and the shared contract's *Strict Identity, Simple Contract* section) and
    code (`src/mcp_handlers/identity/`,
    `src/mcp_handlers/middleware/identity_step.py`,
    `src/mcp_handlers/support/agent_auth.py`,
    `src/mcp_handlers/schemas/identity.py`).
  - **`docs/ontology/plan.md`:** a historical ledger locator
    (`plan-2026-06-14.md`); do not append rows. Use `docs/ROADMAP.md` and
    issues.
  - **Hot RFCs:** `docs/proposals/active/plexus-scope.md`,
    `docs/proposals/active/surface-lease-plane-v0.md`,
    `docs/proposals/active/surface-lease-plane-phase-a-plan.md`,
    `docs/proposals/active/beam-footprint-roadmap-v0.md`,
    `docs/ontology/beam-coordination-kernel.md`.
  - **Large test consolidations:** open a draft PR or issue before deleting
    more than ~200 lines of tests.
  - **Product prose:** `README.md`, `docs/PRODUCT_DEFINITION.md`,
    `docs/ROADMAP.md` (`check_doc_drift.py` and `check_doc_health.py` pin
    phrasing; do not open competing rewrites from shared audits).
  - **Plugin skill mirror** (`unitares-governance-plugin/skills/`): never
    hand-sync. `.github/workflows/plugin-skill-sync.yml` and
    `scripts/dev/open-plugin-skill-sync-pr.sh` own `auto/plugin-skill-sync`
    (`SKILLS_MANIFEST.sha256`); if a manual sync is unavoidable, title it
    `chore(skills): sync mirror …` so automation yields.
- **Correcting an architecture fact in prose**: the same PR greps
  reader-facing docs (README, `docs/` outside `proposals/`, `skills/`,
  `AGENTS.md`/`CLAUDE.md`) for the old claim and updates every copy, and adds
  a row + deny-pattern to the Contested Claims Registry in
  `docs/dev/CANONICAL_SOURCES.md` so `check_doc_health.py` blocks the stale
  wording from reappearing.
- **Changelog entries**: add a `docs/changelog.d/` fragment, never edit
  `docs/CHANGELOG.md` directly in an ordinary PR; the format is in
  [`docs/changelog.d/README.md`](../changelog.d/README.md).
- **Branch hygiene**: stale and superseded branches are swept per
  `docs/operations/branch-hygiene-runbook.md`. Branches with unique local work
  (`git cherry master <branch>` showing `+`) are held for review, never auto-
  deleted — so parking a draft PR is always safe.

### 4. Landing work — do not babysit the queue

`master` requires branches to be up to date before merging (`strict`), and
`enforce_admins` is on, so nobody can bypass it. With seven required checks and
a ~15-minute slowest job, **every merge invalidates every other open PR**.

**Queue it instead of watching.** When your PR is ready (CI green, known findings addressed, and required
sensitive-path review coverage passing) and you hold queue-entry authority, mark it ready and apply `approved-to-merge` in the same step. A readiness-only successor leaves it ready and unlabeled until a later verified grant and fresh validation.
`scripts/ops/pr-babysitter.sh` (launchd, every five minutes while the operator's
machine is awake) keeps exactly one PR armed at a time in the order the label
went on, avoiding the N² CI cascade of arming or updating multiple behind PRs at
once. Do not arm with `gh pr merge --auto` yourself, and **do not write or run
an update-branch babysitter that updates every behind PR** (`unitares-governance-plugin`
still uses manual `gh pr update-branch` because auto-merge is disallowed there).
Draft PRs cannot be queued, so mark ready first.

- **The label is the merge decision, made by the authorized delivery owner.**
  The opening owner and an agent that completed [stuck-queue adoption](#adoption)
  may apply it after validation. A specifically named operator-assigned
  successor may apply it only with explicit queue-entry authority, whose verified
  grant and acceptance have been recorded on the PR under the successor rule
  above. A direct instruction and a verified PR-comment instruction follow the
  same rule. Never label another agent's PR outside these routes. Apply it when
  marking ready only if queue-entry authority is already held. After a
  readiness-only handoff, apply it only following a later verified queue-entry
  grant and fresh validation of the current head (CI green, known findings
  addressed, required sensitive-path review coverage passing). The operator
  vetoes by removing it. A PR from a fork is the exception: the queue never
  arms it, and the operator merges it by hand. A governance-sensitive PR has
  its own rule (next bullet). When the queue first sees `approved-to-merge`
  (within 15 minutes of application), it pins the head and a diff fingerprint
  (`master...<SHA>` added/removed lines or blob SHA) and arms with
  `--match-head-commit`. A clean base update preserves the approval — either
  directly on a GitHub base update when the fingerprint matches (with
  `auth_path` still requiring a passing `review` on `second_family_paths`), or
  across a stacked-parent landing (for a PR already targeting `master` and
  pinned before its parent landed), overlapping merge, or agent-pushed clean
  base merge verified statelessly by `scripts/ops/verify_clean_base_merge.py`
  (two-parent merge commits onto `master` with zero manual edits, conflict
  resolutions, or mode tampering; the verifier also refuses distinct-content
  3-way overlaps on `second_family_paths`). Once an agent pushes a post-label
  clean merge, subsequent head moves under that same label continue requiring a
  clean-merge proof because the timeline contains a post-label non-updater
  commit. A PR retargeted from a stacked parent branch onto `master` more than
  15 minutes after labelling was never pinned on `master` and must be renewed;
  likewise a follow-up push, manual conflict resolution, or unpinned label
  older than 15 minutes is skipped until the label is removed and re-added.
  The pin catches honest follow-up pushes or branch mutations after approval,
  not hostile actors sharing the same credentials.
- **Governance-sensitive PRs land after two-family review (operator rulings,
  2026-11-16 and 2026-11-29).** A PR labelled `governance-sensitive`, or whose
  diff matches the manifest in `docs/dev/GOVERNANCE_SENSITIVITY.md`, used to
  wait for the operator to merge it by hand. The operator no longer merges
  ("agents can land", 2026-11-29), so the queue arms it once the diff touches
  a `review_policy.json` `second_family_paths` file and `review` has passed on
  the current head (two model families). The 2026-11-16 `Expected effect:`
  line and 24-hour veto window are off by default; `PR_QUEUE_REQUIRE_EFFECT=1`
  and `PR_QUEUE_VETO_WINDOW_MIN=<minutes>` restore them. Removing the label is
  a veto at any time before the merge. While a PR waits it is skipped, so it
  never holds the slot, and the queue posts one notice per head saying what
  is missing. A diff touching the manifest, its checker
  (`scripts/dev/check_governance_sensitivity.sh`) or its workflow
  (`.github/workflows/governance-sensitivity.yml`) is never armed: an agent
  lands it directly once CI is green and two model families outside its
  authors have reviewed the current head. The same goes for a 300+-file diff, a matched
  file with no patch, or an unreadable review policy or label time; transient
  base-manifest or compare read blips retry once in-tick and hold quietly
  (disarming an armed PR without letting another jump it) until the
  `PR_QUEUE_UNREADABLE_TICKS`-th consecutive failing tick (default 3), when a
  persistently unreadable manifest fails the tick and a persistently unreadable
  PR compare posts one notice (an agent lands it) and skips so later PRs keep landing.
  `PR_QUEUE_SENSITIVE_DELEGATED=0` restores the earlier never-arm rule. The
  label veto works because agents follow it, not because anything enforces
  it: agents can act under the operator's GitHub login.
- **Holds.** A queued PR labelled `automerge-hold` or `no-auto-merge` is not
  armed, and is disarmed if the queue had armed it. Its approval stands, so it
  returns in turn once the hold comes off: a hold pauses, removing
  `approved-to-merge` withdraws.
- **It honours declared order.** A "merge after #N" (or
  `owner/repo#N`) in the PR body holds the PR until N is merged or closed; an
  unreadable dependency holds it too.
- **It only queues PRs against `master`.** A stacked PR runs no CI (see
  section 3), so arming it would merge it into its parent unchecked.
- **Failed checks.** A queued PR whose checks failed on an up-to-date head
  gets its failed Actions jobs re-run once, marked by the `merge-retried`
  label (applied before the re-run, removed again if nothing started); after
  that it is skipped until someone removes `merge-retried`. Once checks pass on
  that head, or when the PR advances past a head where the queue applied or
  observed `merge-retried`, the queue clears the stale `merge-retried` marker
  automatically. A failure on a stale (`BEHIND`) head without an active retry on
  that head is simply updated onto `master` and re-run, whereas a PR carrying
  `merge-retried` whose checks are still failing stays skipped across
  subsequent base moves until fixed and unlabelled. Unassigned macOS runner
  starvation (`macos platform tests` cancelled with no runner, no steps, and a
  `"was not acquired by Runner"` check-run annotation while every other job
  passed or skipped, verified by `scripts/ops/classify_infra_failure.py`) is
  handled separately from `merge-retried`: `scripts/ci/rerun_unassigned_runner.py`
  does one immediate fast retry (`MAX_ATTEMPTS = 2`), and the queue performs up
  to `PR_QUEUE_INFRA_RETRY_MAX` (default 4; `0` disables) spaced exponential
  backoff retries (`PR_QUEUE_INFRA_RETRY_BACKOFF_MIN`, default 20m, doubling
  per attempt — 20m, 40m, 80m, 160m — measured from failure completion and
  keyed to the approval or declaration lineage) without applying
  `merge-retried`. Neither active infra retries nor backoff windows hold the
  queue slot, so unaffected PRs continue advancing; an unarmed PR in backoff or
  after exhaustion is also not re-updated onto `master` on base moves until its
  backoff elapses or its label is renewed (a PR already holding the armed slot
  still follows the normal armed-`BEHIND` disarm-and-update path). Declared drafts
  (`ready-when-validated`) get the same unassigned-runner backoff retry before
  promotion. The queue waits for action
  on checks that report `ACTION_REQUIRED`. Open the named check for review
  findings, missing reviewer coverage, or workflow approval instructions.
- **The slot, and who arms.** The queue owns arming. Any arm it did not
  make is disarmed on the next tick, with a notice on the PR, and its label
  stays, so the queue arms it in turn. The one exception is an arm on a PR
  labelled `operator-armed`, which is left alone and holds the slot. A PR
  the queue armed is disarmed when it turns `CONFLICTING`, when its checks
  fail on its current head, when a check reports `ACTION_REQUIRED`, when its
  content changes, or when its label is removed; its label stays except in
  the last case. An arm that remains opaquely `BLOCKED` with no visible
  failing, pending, or action-required check is also disarmed after a bounded
  grace (15 minutes for Dependabot, 90 minutes otherwise). The unchanged head
  is quarantined rather than re-armed in a loop, the slot moves on, and the
  run exits nonzero until GitHub's state becomes explainable or changes.
- **Notices on the PR.** When the queue skips a labelled PR for a reason
  that will not clear by itself (a conflict, an approval gone stale, a
  required check that concluded without passing, a check that reports
  `ACTION_REQUIRED`, failures that survived the one re-run), it posts one comment on
  the PR saying why and what fixes it (deduped per reason and head). Transient
  waits post nothing. An opaque block additionally writes a deduplicated
  `unitares.pr_queue_attention.v1` JSONL event next to the queue approval
  state (override with `PR_QUEUE_ATTENTION_FILE`). That event names the exact
  PR and head, stable `dependency-steward` role, blocker, next action, and a
  null terminal state; the process UUID that happened to observe it is not
  treated as the owner.
- **Updates: never armed across an unchecked head.** When the head of the
  queue is `BEHIND`, the script updates it unarmed using
  `PUT /pulls/<n>/update-branch` with `expected_head_sha` (so a concurrent push
  fails safely instead of being silently merged on top of) and holds its place; a
  later tick arms the updated head once its content still matches the
  approval and its required checks pass. If a PR the script armed falls `BEHIND`
  later, the script disarms it at once, updates it, and re-arms it by the same
  rule. A PR armed by hand (`operator-armed`) is only updated if GitHub has not
  done so within 3 minutes. Only the one head-of-queue or armed PR is ever
  updated.

**Declared drafts are promoted by the queue.** Each tick, before anything
else, the script looks at every PR against `master` that carries
`ready-when-validated` ([section 2](#declared-readiness)) and not yet
`approved-to-merge`:

- It pins the declared head and diff fingerprint, as it pins an approval, in
  its own state file. A commit dated after the label, or a diff that differs
  from the pinned one without a clean base-merge proof from
  `scripts/ops/verify_clean_base_merge.py`, lapses the declaration until
  the label is removed and re-added; so does a label the script first sees
  more than 15 minutes after it went on. A push that answers review findings
  therefore needs a fresh declaration.
- While the PR has no passing review, it adds `review-requested` if the PR
  has neither that nor `no-auto-review`, since the shared review host takes a
  draft only on request. When adding `review-requested` to a declared draft
  that does not already carry it, the queue defers the label until fast
  preflight checks (`smoke` when in `PR_QUEUE_REQUIRED_CHECKS`,
  `FLEET_QUEUE_REQUIRED_CHECKS`, or the PR's check rollup, or explicit
  whitespace-free check names in `PR_QUEUE_REVIEW_PREFLIGHT_CHECKS`) conclude
  `SUCCESS`, so initial draft reviews are not triggered while lint or
  freshness checks are still pending. This does not strip an already-present
  `review-requested` label across later pushes and does not gate ready/queued
  PRs (which `review_gate.py` sweeps without `review-requested`). A draft
  reviewed before it was declared needs none; one whose review is
  `action_required` for a missing model family gets the request too.
- It promotes the PR only when GitHub reports it `MERGEABLE`, its `review`
  check has passed, and its other checks have reported with none failing,
  pending or parked. `review` is required on this route whatever
  `PR_QUEUE_REQUIRED_CHECKS` says: nobody is watching, so an unreviewed draft
  must not slide through. A neutral or `action_required` review leaves it a
  draft.
- Promotion re-reads the head and the labels (a hold added mid-tick stops
  it), marks the PR ready, adds `approved-to-merge`, pins that approval to
  the head it validated, and only then removes `ready-when-validated`. From
  there it is an ordinary queued PR. It fails closed: an approval that cannot
  be pinned is withdrawn and the declaration stands for the next tick, and
  while both labels are on a PR the approvals step neither pins nor arms it.
  A promotion interrupted at any point is finished or withdrawn on a later
  tick.
- It never promotes a fork, a PR labelled `governance-sensitive`,
  `operator-armed`, `automerge-hold` or `no-auto-merge`, a diff on a
  governance-sensitive surface, a stacked PR, a PR whose body does not state a
  single classification (`Classification: fix` or `Classification: capability`),
  or a `Classification: capability` diff that is outside `second_family_paths`
  or passed `review` on a waiver.
  The veto-window route for a governance-sensitive PR starts from a PR its owner
  marked ready and labelled, never from a declaration.
- It works within a time budget, so approved PRs are always pinned and armed
  in the same tick. Once the tick has run `PR_QUEUE_DECLARED_DEADLINE_SEC`
  seconds (default 120) it starts no further declared draft and leaves the
  rest for the next tick, though it always works at least one. The draft it
  worked longest ago goes first. A newly declared draft, one on a new head, or
  one GitHub reports updated more than a minute after its last turn ended (a
  renewed label updates the PR; the queue's own writes fall inside the turn)
  counts as not yet worked, so it leads while its 15-minute pin window
  runs. Every draft worked goes to the back, so none can hold the turn. A declared draft can therefore
  take a few ticks to be promoted when many are waiting.

Lasting refusals post one notice on the PR; waiting on CI or review posts
nothing. Findings still need their author: the route removes the wait for a
clean result, not the work of answering a review.

**Drafts stay pinned.** Do not merge the base into idle drafts on a schedule:
`.github/workflows/draft-base-refresh.yml` is a manual recovery action for
exactly one positive PR number (preserving the 12-hour quiet-period,
same-repository, live-state, exact-OID lease, `no-base-refresh`,
dedicated-token, and post-push CI guards) and rejects an all-draft sweep. Leave
a draft on its evidence-bound head until ready; the serial queue updates it once
when it becomes the merge candidate.

**Do not stack more than two deep.** Each level must land in order, and every
merge below re-dirties everything above. If two changes touch the same file,
keep them in one PR.

**Land or close drafts quickly.** An open draft accrues cascade debt: it needs
a rebuild every time anything merges, whether or not anyone is working on it.

### Dependency stewardship receipts

`scripts/dev/dependabot_triage.py` remains report-only on GitHub: it never
labels, pushes, reruns, readies, arms, or merges a PR. A recurring deployment
can add `--receipt PATH --fail-on-actionable` to turn the report into a durable
reconciliation input for a federated worker:

```bash
unitares-automation-run --id launchd:dependency-steward \
  --name dependency-steward --source launchd --kind reconciler -- \
  python3 scripts/dev/dependabot_triage.py \
    --repos owner/repo \
    --receipt "$HOME/.local/state/unitares/dependency-steward.json" \
    --fail-on-actionable
```

The atomic `unitares.dependency_steward.v1` receipt records each PR's exact
head, classification, queue phase, stable owner role, first-seen and transition
times, next action, and terminal evidence. A PR disappearing from the open list
does not complete the task: the reconciler reads that PR directly and records
terminal completion only when GitHub returns `MERGED` or `CLOSED`. An unreadable
terminal lookup records a reconciliation failure and stays nonterminal without
replacing the last known workflow phase. Exit `2` means a
steward action is due; exit `1` means repository coverage failed; waiting CI,
approved, queued, and terminal phases remain observable without being reported
as failures. A tracked item outside the current `--repos` selection is retained
without driving that run, and an allowlisted unreachable repository retains its
last known state as partial-by-policy. If the list and direct PR read disagree,
the receipt preserves the last phase and records a reconciliation error instead
of inventing a transition.

The recurring host wrapper should run under repository-scoped App credentials
and through `unitares-automation-run`, so start/ok/fail lifecycle receipts reach
the automation census. Scheduler installation, repository selection, live
paths, and accountable principals belong in the operator's deployment
configuration, not this reusable repository. Granting `actions:write`, pushing
to `dependabot/*`, or dispatching an autonomous repair agent is a separate
authority expansion: add it only with an exact-head lease, path allowlist,
bounded retry budget, and no branch-protection bypass or human-token fallback.

### Merge queue — the real fix, and what blocks it today

A merge queue is the native answer: it tests each PR against the *projected*
result of the ones ahead and merges in order, so `strict` stays on and nobody
hand-updates anything.

**All seven required checks now report on `merge_group` events:** `tests.yml`
(`smoke` / `test (3.12)` / `dashboard`), `repo-scope.yml` (`scope`),
`documentation-validation.yml` (`validate`), and `.github/workflows/codeql.yml`
(`Analyze (actions)` / `Analyze (python)`). CodeQL default setup was disabled
in repository settings on `2026-12-25` and replaced by the advanced-setup
workflow in `#3712`, so CodeQL no longer blocks a native merge queue. Keep
CodeQL default setup off while `.github/workflows/codeql.yml` is active:
re-enabling default setup causes GitHub to reject advanced-setup SARIF uploads
and fail `Analyze (...)` (verify with
`gh api repos/cirwel/unitares/code-scanning/default-setup`, which requires
code-scanning admin scope).

**What still blocks native merge queue today:** GitHub's native merge queue is
unavailable on a user-owned repository (verified `2026-08-02`: the rulesets
API returns HTTP 422 on the `merge_queue` rule type). Until the repository
lives under a GitHub organization, `scripts/ops/pr-babysitter.sh` remains the
serial merge queue.

### Merge-loss guards — the detective layer

Until (and after) a queue exists, three repo-side workflows make the known
silent loss modes loud. They are detective, not preventive: each fails a run
and files/updates a deduped `ci-finding` issue at the moment a loss becomes
visible, instead of leaving it to be discovered weeks later. Server-side on
purpose — client-side harness hooks bind one agent; a workflow binds every
pusher.

| Workflow | Loss mode it surfaces | When it runs |
| --- | --- | --- |
| `orphan-push-guard.yml` | Commits pushed to a branch after its PR merged/closed (three confirmed incidents, 2026-08-12/19) — real-time counterpart of the weekly `stranded-work.yml` audit | Pushes to `claude/**` / `codex/**` on branches cut after the workflow landed (push workflows run the pushed ref's definition; older branches keep weekly-audit coverage) |
| `merge-content-check.yml` | A merge whose head lacks the branch's newest recorded push (the stale-head variant of PR #1610); a push that *postdates* the merge routes to the orphan-push finding instead — and since this runs from the base side, that covers old branches too | Every merged PR into master |
| `automerge-disarm.yml` | Auto-merge silently disarmed by a transient check failure, stranding an armed PR (PR #1476). Label a PR `automerge-hold` to mute a deliberate hold | Every 6h; one tracking issue updated in place |

All three share one rule (see `scripts/ci/merge_loss_common.py`): they fail
open on API errors so a broken guard never blocks delivery, but a degraded
run always says so — `::warning::` plus a step-summary line — because a
guard that fails toward "healthy" is this repo's named recurring failure
mode. Two honesty notes baked into the wording they emit: a clean
`merge-content-check` pass says "no contradiction found", not "verified"
(the events feed it reads lags 30s–6h and retains ~300 events, which can
hide a final push but cannot fabricate a false alarm); and the absence of
an `orphan-push-guard` run on an old branch is a coverage gap, not a
clean verdict.

If `orphan-push-guard` fails your push: stop pushing to that branch. The
work is not lost — follow the cherry-pick recipe in the issue it filed
(fresh branch off `origin/master`, new PR). A dead-branch push whose
commits are all already landed is classified PRUNABLE and passes without
an issue. If you are deliberately reusing a branch name for a new round
of work, the guard fires until the new PR opens — open it and close the
finding as a false positive (fresh `<author>/<topic>-<id>` names avoid
this entirely).

## Quick reference

| Situation | Do this |
| --- | --- |
| Ship any change (Codex or Claude CLI) | `./scripts/dev/ship.sh "msg"` — defaults to a draft PR |
| Ship the whole dirty worktree | `./scripts/dev/ship.sh --stage-all "msg"` |
| Operator asks to ship/finish/deliver/open PR | Branch, commit, push, and open the draft PR without an extra confirmation |
| Preview the route first | `./scripts/dev/ship.sh --plan "msg"` |
| Claude on the web harness | Already parks a draft PR on its `claude/...` branch — nothing extra needed |
| About to touch a single-writer surface | Check for an in-flight PR first; branch from its head if one exists |
| Draft is green but behind | Leave its evidence-bound head pinned; the queue updates it once after readiness |
| One long-lived draft needs an early base merge | Manually dispatch `draft-base-refresh.yml` with that PR number; never sweep all drafts |
| Operator explicitly wants auto-merge | `./scripts/dev/ship.sh --auto-merge "msg"` (not the default) |
| Operator wants one PR to land outside the queue | label it `operator-armed`, then `gh pr merge --auto <n>`; operator only (without that label the queue disarms any arm it did not make, #2561; the arm holds the queue's slot until it lands) |
| Your session will end before CI and review finish on a non-governance-sensitive draft you own that qualifies for [conditional readiness](#declared-readiness) | Apply `ready-when-validated`. The queue promotes the draft when the declared content passes validation. |
| You own a capability, auth, or identity-enforcement PR outside `second_family_paths` | Record both non-author review families in the PR body. Once both reviews and CI pass, mark it ready and apply `approved-to-merge`. |
| Your PR is READY and you hold queue-entry authority (CI green, `review` passing) | `gh pr ready <n>`, then `gh pr edit <n> --add-label approved-to-merge`; the queue lands it (section 4) |
| Your READY, labelled PR is governance-sensitive | Get `review` passing with two model families on the current head; the queue arms it (section 4). A diff touching the sensitivity manifest, its checker or its workflow is landed directly by an agent once CI is green and two families outside its authors have reviewed the current head |
| You have readiness-only authority | Mark an unlabeled draft ready, leave it unlabeled, and wait for a separate verified queue-entry grant before revalidation and labeling |
| You pushed again after labelling, retargeted a stacked PR from its parent branch to `master` >15m after labelling, or resolved a conflict / `second_family_paths` 3-way overlap | once validation passes again: `gh pr edit <n> --remove-label approved-to-merge`, then `gh pr edit <n> --add-label approved-to-merge` (a label already present records no new approval; clean base merges on PRs already pinned against `master` carry forward automatically) |
| Tempted to stack a third PR on a stack | Fold it into the one below instead |
| Tenth total cycle or later | Reassess scope and recurring findings; total count warns without blocking useful fix verification |
| Docs/tests-only, knowingly skipping the PR | `./scripts/dev/ship.sh --direct "msg"` (the opt-out) |

## Per-entrypoint mapping

- **Codex (CLI):** stage, then `ship.sh "msg"` — its default `auto` route opens
  a draft PR for every change. Report the delivery line at closeout
  (`/closeout`). Use `--direct` only for docs/tests-only pushes you knowingly
  want to skip the PR for.
- **Claude (CLI, plugin harness):** same as Codex — `ship.sh "msg"`.
- **Claude (web/cloud harness):** the harness already enforces the convention
  (fixed `claude/...` branch + draft PR). Keep work on that branch; let the
  draft PR be the delivery artifact.

Local Codex review uses invocation-local `--ignore-user-config --ephemeral`,
disables hooks/plugins, preserves authentication and execution rules, and uses
a read-only sandbox. Defaults are `gpt-6.1-sol`, medium effort, and a 30-minute
full-review budget; `--codex-model` and `--codex-effort` override only this call.
The installed CLI must support these flags; unsupported startup is UNREVIEWED,
never a silent return to global model/MCP/hooks configuration. No global user
configuration is changed. The CI review workflow reads evidence and calls no
paid model. A policy PR does not change the installed sweep until it is merged
and refreshed by the owning deployment command.
