# GitHub Workflow Conventions

One delivery contract for every agent pushing to this repo — Codex, Claude
(CLI), and Claude (web/cloud harness) — so concurrent sessions do not collide
and the operator can predict whether work *lands* or *waits*.

This is the canonical reference. `AGENTS.md` and `CLAUDE.md` summarize it in
their shared-contract block and link here for detail.

## Why this exists

All entrypoints — `./scripts/dev/ship.sh`, CLI agents, and web/cloud harnesses
— share one branch pattern (`<author>/<topic>-<short-id>`), one default
delivery artifact (draft PR; opt-outs `--direct` for docs/tests-only and
`--auto-merge` when operator-requested), and one serial merge queue
(`approved-to-merge`).

## The convention

### 1. Branch naming — one pattern, author-prefixed

```
<author>/<topic>-<short-id>
```

- `<author>`: agent prefix (`claude`, `codex`, …) or contributor handle, kept
  first for at-a-glance identification across parallel sessions.
- `<topic>`: short kebab-case slug.
- `<short-id>`: timestamp or short hash.

For a new automatic branch, `ship.sh` uses
`<client>/auto/<timestamp>-<slug>`. It recognizes the client through
intervening shells and the autopilot closeout wrapper. The bundled Grok
runtime is recognizable even when generic Node launchers are opaque. A
visible T3 host accepts an explicit registered writer when no nearer client
is visible. If the launcher is hidden or unknown, name the writing
client explicitly, for example `UNITARES_SHIP_AGENT=muse`. A conflicting
override stops delivery. Inherited session variables such as `CLAUDECODE`
cannot select a client. Keep an existing PR's branch intact.

The [client prefixes](../../scripts/dev/agent_branch_prefixes.txt) also
select branches for the PR owner audit. When adding a client, update the
static filters in `orphan-push-guard.yml`, `operator-login-agent-pr.yml` and
`agent-pr-relay.yml` in the same change. Tests check that they match.
Model attribution and review eligibility have separate rules.
Never push to `main` or `master` — create a feature branch first.

### 2. Delivery — draft PR for everything

Every session lands runtime, docs, or test work as a **draft PR** ("visible,
not claiming merged — still working, hands off"). **Marking ready** belongs to
the authorized delivery owner after validation passes (CI green, review run
where available with findings fixed or disposed via `review.sh dispose`, no
branch collision). **Merging** belongs to the serial merge queue (section 4)
via `approved-to-merge`; the operator vetoes by removing the label and owns
manual auto-merge arming.

- **Implicit delivery authorization:** When asked to ship, finish, deliver, or
  open a PR, run branch -> commit -> push -> draft PR without a second
  confirmation. Never direct-push to a shared branch or enable auto-merge by
  default.
- **Classification & two-family gate:** Declare one classification before
  readiness: `Classification: fix` or `Classification: capability`.
  - `fix` (bug fixes, friction reduction, tooling, tests, docs) proceeds after
    validation; a disagreeing reviewer comments rather than holding a fix.
  - Neither auth/identity-enforcement diffs nor `capability` PRs (including
    adding a tool, alias, action, instrument, or model channel against
    `docs/integration/INTENT_MAP.md`) are parked as drafts for the operator
    (the operator does not review, merge, or author PRs). Both gate on **two
    non-author model families** (or, for non-auth/identity `capability` PRs
    outside `second_family_paths` when every other non-author family is
    unavailable, the attested distinct-major fallback below); the owner marks
    ready and adds `approved-to-merge` after required reviews and CI pass.
  - The `review` check enforces two families on `scripts/dev/review_policy.json`
    `second_family_paths` and on every non-proposal `Classification: capability`
    PR ([Second-family review](#second-family-review)).
  - **Unlisted auth/identity-enforcement diffs:** `review_policy.json`'s
    `_boundary` intentionally leaves some access-decision files (e.g.
    `src/mcp_handlers/decorators.py`) off `second_family_paths`, so `review`
    passes on one family (or on a distinct-major fallback for `capability`).
    For any auth or identity-enforcement change in such a file, explicitly get
    a second non-author family's review (do not use the distinct-major
    fallback), name both families in the PR body, then mark ready and add
    `approved-to-merge` after both reviews and CI pass.
  - Without a second family available, wait for one, use the non-sensitive
    capability distinct-major fallback where permitted, or ask for an operator
    [waiver](#second-family-review). Scientific and governance-sensitive gates
    still apply.
- **Unreviewed PRs & `review` check authority:** `review` is not a GitHub
  required check; the merge queue does not wait for it on ordinary paths
  (`PR_QUEUE_REQUIRED_CHECKS=review` in `scripts/ops/pr-babysitter.sh` restores
  waiting).
  - **Neutral `review`** (no review or unavailable reviewer): does not hold an
    ordinary labelled PR; note the unavailable reviewer in the PR body and
    proceed.
  - **`action_required`:** always parks the PR in the queue (undisposed
    findings, or a sensitive diff with 1/2 families — `review.sh` exit `3` —
    until a second eligible family passes or the operator grants a
    [waiver](#second-family-review)).
  - **Mandatory `review=SUCCESS` exception:** The queue never arms a PR
    touching `second_family_paths` or declaring `Classification: capability`
    (non-proposal) until `review` passes, regardless of
    `PR_QUEUE_REQUIRED_CHECKS`. Policy is read from the base branch and fails
    closed if policy or diff is unreadable.
- **Issue propagation:** A PR recording an operator decision or
  priority-shifting advisory must list in its body every open issue it parks,
  supersedes, or unblocks (or state that it touches none), and comment on each
  linking the PR, stating its new status, and noting what would reopen it.
- **Provenance signature & squash commits:** End every agent-authored PR body
  with:

  ```
  Model: <actual model identifier>
  UNITARES agent: <uuid>
  ```

  Outside `cirwel` repos (external upstream issues, PRs, comments, reviews),
  insert `Provenance: UNITARES (https://github.com/cirwel/unitares)` between
  those lines
  ([Contributions to other projects](../PRODUCT_DEFINITION.md#contributions-to-other-projects)).
  - For a compact final `Model:`, the queue inserts `[model:<identifier>]`
    before `(#N)` in the squash subject (visible in `git log`, keeping the
    conventional prefix and PR number).
  - For signed PRs, the queue rebuilds the squash body (commit list +
    co-author trailers) with the final `Model:` and `UNITARES agent:` lines
    directly above the co-author trailers. Unsigned PRs keep GitHub's default
    body.
  - If PR title or either signature line changes while armed, the queue
    disarms and re-arms on the next tick with the updated message without
    losing position.
  - Like `agent/*` labels, self-reported attribution/filter aid, not verified
    provenance.
- <a id="detection-record"></a>**Detection record (fix PRs):** Every PR whose
  only declared classification is `fix` must place this block directly above
  its provenance signature:

  ```
  Defect-in: <the change that introduced it: #N, a commit, an era id> | unknown
  Detected-by: operator | agent:<uuid> | check:<name> | external:<who> | unknown
  Detection-trigger: unprompted | prompted | automated | unknown
  Detected-at: <YYYY-MM-DD or ISO time> | unknown
  Detection-record: <shared-memory discovery id> | none
  ```

  - `Detection-trigger: prompted` also requires
    `Prompted-by: operator | agent:<uuid> | unknown`.
  - No backticks or angle brackets in values (omitted from merged commits);
    `unknown` is accepted in every field.
  - If you noticed the defect yourself, log it at the time via `store_finding`
    (`discovery_type: bug_found`, tag `detection`) and cite its id in
    `Detection-record:`; on conflict, the finding is authoritative.
  - Enforced by `detection-record` (`scripts/dev/check_detection_record.py`,
    from base; ignores code fences and block quotes). Queue copies each field's
    last line into the squash body above `Model:` / `UNITARES agent:`
    (self-reported, not verified provenance).
- <a id="finding-lines"></a>**Finding lines (any PR):** Any PR may cite
  shared-memory findings (discovery id = stored ISO timestamp; one id cannot
  appear under both):

  ```
  Resolves-finding: <discovery id>     this PR fully fixes every item in the finding
  Addresses-finding: <discovery id>    this PR fixes part of it
  ```

  - Validated on every PR by `detection-record` (re-runs on body edits; ignores
    code fences and block quotes).
  - Never closes a finding: deployment tooling links merged PR bodies once
    live, and closing as `fix_verified` still requires an observed effect
    recorded by the observer. Post-merge body edits are ignored — finalize
    lines before merge.
- <a id="branch-ownership"></a>**Branch ownership, handovers, and successor
  grants:**
  - **Ownership vs. authorship:** The opening session is the initial delivery
    owner; a verified handover, operator grant, or completed adoption transfers
    delivery responsibility within its recorded scope without altering original
    authorship. Keep the opening author's `Model:` / `UNITARES agent:` pair
    **last** in the PR body (queue copies only this terminal pair into the
    squash signature; other committing authors stay credited in the PR body and
    commit/co-author trailers). Committing successors add their paired
    signature above the terminal pair; delivery-only actors identify themselves
    in the grant/adoption comment. The terminal pair is attribution only, never
    an owner pointer or proof of authority.
  - **Permanent `Delivery mode: manual` marker:** Add a standalone
    `Delivery mode: manual` line above PR signatures before exercising any
    handover, grant, or adoption, and keep it for the PR's life (even after
    partial grants end). `ship.sh --resume` refuses any marked PR or PR with
    multiple agent signatures (including for the opening author); all delivery
    uses the manual path. Cooperative marker, not authentication; omitting or
    removing it violates the contract and restores no authority.
  - **No ungranted pushes:** Never push to another session's branch outside a
    verified grant or completed adoption (prefixes and commit authors do not
    identify sessions). Without a grant, comment on the PR or branch from its
    head (`<author>/<topic>-on-<N>`), open a draft PR, and add
    `merge after #N`. If your own push is rejected due to unexpected remote
    commits, save work to a local `backup/*` branch, build on remote head, ask
    who pushed, and never force-push over it.
  - **Grant verification & scopes:** An owner's handover request transfers no
    authority. The operator must confirm or grant via either a direct
    instruction in the successor's operator session or an independently
    established operator-only channel — GitHub login, author association, UUID
    footer, and acceptance comments do **not** prove operator origin (shared
    credentials). Leave the PR unchanged if origin or scope is ambiguous.
    - <a id="standing-grant"></a>**Standing grant** (operator decision
      2026-12-04, KG `2026-12-04T07:57:27.124026+00:00`): an agent-authored PR
      with no live owner (its session confirmed ended, never from a failed
      lookup, or its owner quiet `>=48h`) and no operator veto carries a
      verified grant of branch writing, readiness and queue entry, without a
      per-PR instruction, once it is conflicting or failing a required check,
      its owner has been quiet `>=48h`, or it reached review (a review record,
      or the PR opened as non-draft or marked ready for review, dated no later
      than the owner session's last activity, and the PR not now back in draft,
      whoever moved it there) before that session ended. A PR carrying
      `approved-to-merge` passes only under [12h adoption](#adoption); a
      `ready-when-validated` draft passes only once it is conflicting, failing
      a required check, or its owner has been quiet `>=48h`. A veto is a
      `no-adopt` label, a hold label (`operator-armed`, `automerge-hold`,
      `no-auto-merge`), an operator reservation in the title or body, or
      `approved-to-merge` removed with no content push just before it and not
      re-added (the operator's veto, #2551); when unsure, leave the PR. It
      never grants a
      waiver or deployment. Claim the PR surface, re-verify eligibility, then
      follow **Before acting**, citing this grant as the source.
    - Grants name the successor by UNITARES agent UUID and specify
      **separately** whether branch writing, readiness, and queue entry are
      authorized; one scope never implies another. A restart that declares its
      predecessor carries forward that session's recorded grant only once the
      predecessor has confirmed ended and only for the same task; waivers,
      deploys and other tasks' grants never carry.
    - **Combined phrase:** A direct operator instruction to `handle`, `land`,
      `finish`, or `take over` a named PR grants branch writing, readiness, and
      queue entry for that PR, but **never** grants an operator waiver or
      deployment (ask and record separately). Narrower instructions ("mark #N
      ready", "fix CI on #N") grant only what they name.
    - Direct operator readiness overrides require a PR comment recording source
      and scope and do not authorize queue entry.
    - **Before acting:** Comment on the PR recording grant wording, source, and
      scope (plus any owner request), successor acceptance, and attribution;
      add `Delivery mode: manual` above PR body signatures; preserve original
      authorship; verify current head, CI, review coverage, open findings,
      collisions, and ordering (`merge after #N`).
    - A **readiness-only** successor marks an unlabeled draft ready and leaves
      it unlabeled (if a queue label is already present, ask the operator
      first). Applying `approved-to-merge` requires a later verified
      queue-entry grant recorded on the PR plus fresh validation of current
      head.
  - **One author family on `second_family_paths`:** Every committer on a PR
    touching `second_family_paths` must come from one model family (a second
    author family leaves only one of the three local-provider families, forcing
    a recorded GLM `zhipu` review or [operator waiver](#second-family-review)).
    A cross-family successor takes delivery only (readiness, queue label,
    dispositions, PR text — no commits, which would also void its own review)
    and writes no code. If it holds branch writing (its own grant,
    [12h adoption](#adoption) or the [standing grant](#standing-grant)), it
    may dispatch, without asking the
    operator, one fresh agent with a verified model from the PR's author
    family, given the findings but never a patch, to write, commit and push the
    fixes on that PR only under that grant. The dispatcher reviews no head it
    dispatched; another session of its family, or another eligible family,
    does. (The operator approved this dispatch on 2026-12-31;
    agent-advisory, KG `2026-12-31T06:58:58.603949+00:00`.)
    If a cross-family commit is unavoidable, warn on the PR first so the waiver
    is requested once and early.
  - **Author-set computation & stacks:** Keep every contributor's signature in
    the PR body. The gate combines PR signatures, classified branch prefixes,
    and model markers / recognized agent addresses (including Git co-author
    trailers) in commits unique to the PR. On a stack, keep `merge after #N` in
    the child PR after its parent lands: the gate verifies the merged parent in
    the same repo on target and excludes inherited first-parent commits when
    merging that shared prefix into current target leaves its tree unchanged;
    if reverted or unverifiable, those contributors stay in the author set.
- <a id="adoption"></a>**Stuck queued PR adoption:** Applies only to PRs
  already carrying `approved-to-merge` stuck for **12 hours** (conflicting,
  failing/unreviewed required check, or stale approval) with **zero activity**
  (no commit, comment, review, or label change from anyone) and no
  [veto](#standing-grant). Requires no separate operator assignment:
  1. Post a handover comment stating why you are adopting it and add
     `Delivery mode: manual` above the PR body signatures (transfers delivery
     ownership including label renewal; preserve original author provenance).
  2. Fix on the same branch with **fast-forward pushes only** (merge base in;
     never rebase or force-push).
  3. Run review and renew `approved-to-merge` (remove, then add) once validated.

  If the owner replies on the PR, stop and hand it back.
- <a id="declared-readiness"></a>**Agent-declared & conditional readiness
  (`ready-when-validated`):** Readiness is agent-declared, never
  operator-inferred (ask silent owners via the project channel). Green checks
  never transfer ownership. Without a per-PR operator grant, a quiet or ended
  owner's PR passes to a successor only under the
  [standing grant](#standing-grant) (which includes 48h of owner silence, by
  the operator's 2026-12-04 choice) or [12h adoption](#adoption).
  - When ending a session before CI/review finish, the delivery owner (opening
    owner, completed adopter, or named successor holding both readiness and
    queue-entry authority) may label a draft outside
    [governance-sensitive surfaces](../dev/GOVERNANCE_SENSITIVITY.md):
    `gh pr edit <n> --add-label ready-when-validated`. Removing it withdraws
    the declaration.
  - Body must state one classification (`Classification: fix` or
    `Classification: capability`). The queue (section 4) promotes `capability`
    drafts only when touching `second_family_paths` with `review=SUCCESS` and
    no waiver; unlisted `capability` PRs still require `review=SUCCESS` (two
    non-author families, or attested distinct-major fallback when unavailable
    on non-auth/identity diffs) and manual ready + `approved-to-merge` by the
    owner. Markdown-only `docs/proposals/*.md` stay `proposal_advisory`;
    unlisted auth/identity diffs need the owner to get two non-author families
    before marking ready.

### Review workflow

**One request path for local and cloud authors.** Label an open PR
`review-requested` via GitHub, REST API, or connector (no local CLI or
`review.sh` needed). Keep unfinished work draft — the label neither marks ready
nor authorizes merge. `no-auto-review` suppresses automatic review even with
`review-requested`.

- **Shared host sweep:** Reviews quiet PRs and posts diff-bound records (one
  provider attempt per tick). On explicitly requested sensitive diffs, a later
  tick picks an eligible missing family from configured choices (subject to
  cooldowns/retries). Open findings require author action before starting
  another family; requests never grant waivers.
- **Trusted driver isolation:** Scheduled hosts run `scripts/dev/review.sh sweep`
  from a clean checkout of trusted merged code, using a separate locked
  worktree only as PR context (PR code never replaces the driver). Reusable
  dry-run:

  ```bash
  ./scripts/dev/review.sh sweep --worktree /path/to/review-context --dry-run
  ```

  Host/cloud runners use the repo-scoped GitHub App (report missing App
  integration instead of falling back to operator login); deployment repos own
  installers, schedules, paths, logs, and worktrees. A label or script on disk
  does not prove a scheduler is running. Local `./scripts/dev/review.sh` shares
  the git common dir per-PR lock and evidence, joining in-flight host reviews.

| `review` check / `review.sh` exit | Meaning & next step |
| --- | --- |
| `success` / exit `0` | `CLEAN` or all `FINDINGS(n)` disposed for current diff (and 2 families if sensitive/capability, or attested distinct-major fallback on non-sensitive capability). |
| `action_required` / exit `1` | Open findings: fix & push, or rebut via `./scripts/dev/review.sh dispose <file>` (never drop silently). |
| `UNREVIEWED` (neutral) / exit `2` | Missing review or provider/infra failure (outage is never clean or failing test). Ordinary PRs may mark ready with blocker + resume command in body. |
| `action_required` / exit `3` | Sensitive/capability diff with 1/2 families passing; stays parked until a 2nd family passes, attested distinct-major fallback satisfies a non-sensitive capability diff, or operator waives. |

<a id="operator-login-agent-prs"></a>**Agent PRs through the operator login.**
Hosted/cloud sessions (Claude Code, Codex, Cursor, etc.) attach the operator's
GitHub credential, so PRs appear operator-authored; since the operator neither
opens PRs nor presses merge, these are agent acts.

- `operator-login-agent-pr.yml` adds `agent-via-operator-login` on open,
  reopen, or body edit for operator-authored PRs matching the
  [registered client prefixes](../../scripts/dev/agent_branch_prefixes.txt)
  or body markers (`CURSOR_AGENT_PR_BODY_BEGIN`, `Generated by [Claude Code]`,
  `UNITARES agent:`). Opening sessions must onboard and sign with their own
  `UNITARES agent: <uuid>`.
- `agent-pr-relay.yml` reopens the PR under `unitares-pr-relay` (PR write scope
  on this repo only) and closes the original with a link. Branch, commits,
  labels, and footer carry over **except** `approved-to-merge`,
  `ready-when-validated`, and `operator-armed` (must be earned on the new PR).
- The relay derives a GitHub filter label such as `agent/muse` from the last
  `Model:` line. The label alone cannot verify authorship.
  Queue telemetry classifies every counted author
  family from the Model signature, then from the matching agent label.
  `grok/` names no family.
- The relayed body notes the operator-login origin; keep pushing to the same
  branch and do follow-ups on the new PR number. `relay-hold` keeps a PR in
  place; a failed relay reopens the original with `relay-hold`.

**Review publishers & operator authority.** Ordinary records, dispositions,
history, and failure counts accept `OWNER`/`MEMBER`/`COLLABORATOR` accounts
plus the UNITARES agents App **only** when comment metadata matches App ID
`5306351`, bot actor ID `342195540`, and actor type `Bot` (allowlist lives in
trusted base `review_gate.py`; logins, marker text, and PR-head edits cannot
add publishers; shared bot identity never proves independence). Bot comments
never grant operator waivers (even with write association).
`--review-cycle-grant COMMENT_ID` is ignored while advisory (with
`ROUND_CAP_ENABLED`, lets App consume a user-authored approval, never issue
one). `waive` verifies a user account via GitHub and refuses App credentials or
unreadable actors; `--authorize-full-review REASON` and all review runs post
under App credentials only. The operator's account is reserved for waivers.

**Scrutiny & terminology:**

| Work | Appropriate scrutiny |
| --- | --- |
| Substantive implementation | One completed independent review when available: human, fresh-context model, or a [council](#review-words) |
| Bounded corrections after review | Independent review of cumulative delta and interactions; retain prior full coverage |
| Material scope or security-assumption change | Full review of the changed work |
| Sensitive paths | Coverage from two actual model families, under the existing rules |

<a id="review-words"></a>**Words** (named by what the reviewer receives):
- **consult:** other model(s) judge pasted text, or one operator-listed project
  via `project_dir`, without git history or live system access.
- **council:** several fresh reviewers examine the work from distinct angles
  (code, frame, live system).
- **fact check:** a fresh agent re-derives a plan's claims from primary sources
  before implementation.
- **diff review:** review of the PR's actual diff, recorded on the PR (**only
  this counts as PR review coverage**).
- **governed review:** `request_review`, an on-record dialectic session (not PR
  coverage).

Reports that a council or fact check ran must name the reviewers and what each
opened. A council counts as diff review when independent reviewers examined the
actual diff and surrounding code, findings/reasoning are preserved, and each
credited family is recorded via `record --independent` under a
family-identifying name (skip redundant CLI review; pass `SHIP_NO_REVIEW=1` to
`ship.sh`, then immediately record). Design councils before code do not cover
unseen diffs; an author in council is not independent; synthesis never turns
one family into two.

**Execution, records, diff keys, and carry rules:**
- **Local CLI & CI:** `./scripts/dev/review.sh --reviewer PROVIDER` runs a
  fresh read-only session (30-min budget per attempt) and posts a record.
  `ship.sh` waits and prints findings (`UNITARES_REVIEWER` sets provider);
  `review.sh --background --reviewer PROVIDER` detaches (call `review.sh` again
  to join before leaving); `SHIP_NO_REVIEW=1` defers and prints the next
  command. Re-invoking `review.sh` joins an in-flight review; expired bounded
  waits report incomplete. `.github/workflows/review-gate.yml` reads recorded
  evidence only (no model/API key), replaces legacy commit statuses, and does
  not alter GitHub branch protections. Record external reviews with
  `./scripts/dev/review.sh record <file> --reviewer-name <who> --independent`
  (ending `VERDICT: CLEAN` or `VERDICT: FINDINGS(n)`; `--independent` attests
  separation, not auth; consult output does not qualify).
- **Diff key & base-merge carry:** Records key on diff (path + blob of changed
  files vs. merge base), so base merges leaving PR files untouched (including
  `draft-base-refresh.yml`) keep the key. When a base merge moves the key,
  `base_merge_equivalents` / `carry_records` in `review_gate.py` carries
  earlier records and native Codex reviews (findings, dispositions, families)
  if every intervening merge is a clean automatic merge (`git merge-tree`
  reproduces the tree conflict-free) and PR added/removed lines are unchanged.
  Open findings stay open (a later `CLEAN` never clears them); check notes
  `"carried from <sha> (base merge or attestation-only commit)"`. Conflict
  resolutions, merge edits, new commits, or line changes stop carry.
  **Key-moving base merges never auto-carry on `second_family_paths`**
  (unchanged-key merges keep records).
- **Attestation-only commit carry (`attestation_only_commit`):** Carries across
  commits adding only new files matching `_check_freshness.py --stamp` output
  for existing skills: `<= 8` files, known fields only, digests/dates matching
  filename, one-line printable-ASCII `verifier` `<= 600` chars. Any modified,
  deleted, or replaced attestation or other file stops carry (valid
  attestations outside bounds just need normal review). Applies on
  `second_family_paths` too (passing unchanged-key base merges, still stopping
  on key-moving base merges). **Operator waivers never carry** — restamping
  after a waiver requires re-waiving.
- **Record integrity:** Comments count only when opening with the `review.sh`
  marker (quoted markers ignored). `CLEAN` or open `FINDINGS` records must end
  with the matching `VERDICT:` line preceded by ~25+ words of reasoning and
  name `head` and `base` commit IDs matching the diff key (recomputed when in
  clone); only the 2 generated header lines under the marker are excluded.
  After the verdict, only a whole terminal client footer is allowed (`---` +
  `Model:`/`UNITARES agent:` or `_Generated by [Claude Code](https://claude.ai/code)_`).
  Joined native receipts omit verdict/base and name the joined native review
  under the marker.
  - Malformed `CLEAN` -> `FAILED` (`UNREVIEWED` neutral); if body lists
    findings or ends `VERDICT: FINDINGS(n)`, they stay open (`action_required`)
    unless ending `VERDICT: CLEAN`.
  - Malformed `FINDINGS` -> stays open as incomplete review (`action_required`);
    disposing yields `UNREVIEWED` (neutral, no family credit; full review
    needed to pass).
  - Gate verifies recorded evidence, not honesty on a shared account; a record
    whose reviewer is the PR's author is not a review.
- **Bot PRs & `review_gate.py sweep`:** Same evidence rules; reviews one quiet
  PR per run (15 min quiet) from owner account, Dependabot, or trusted UNITARES
  agents App (forks, unknown publishers, outside contributors wait for humans).
  Drafts need `review-requested`; `no-auto-review` holds auto-review. Git
  common dir lock serializes sweep and author runs across worktrees. Stops
  after **3 failed attempts** per provider and diff (saved quota/access
  cooldowns do not spend budget). One provider attempt per run; sweep never
  fixes code, declares readiness, or merges.

**Native Codex integration.** Optional route when selecting Codex with GitHub
code review enabled (`git config review.native true`). Reference deployment:
repo auto review **Follow personal**, shared account personal **Auto review is
off**, exhaustive review and credit overage off.

- `review.sh` always reads native completion evidence and existing findings
  regardless of provider or local opt-in.
- With `UNITARES_REVIEWER=codex` and `review.native=true`: waits 30s, then
  posts one `@codex review` bound to head+diff (covers drafts) and waits up to
  10 min within the 30-min budget. In-flight native reviews return pending
  (even with `--fresh`/`--reviewer`); local fallback runs only when native is
  absent or terminally unavailable. Existing requests are reused; expired
  requests are not reposted each sweep. `--reviewer` selects local provider
  without overlapping native; `--fresh` re-reviews clean evidence, never
  bypasses open findings. Sweep uses `UNITARES_REVIEWER` on pass 1 (preserving
  native when Codex) and explicit local provider + `--fresh` for required
  second-family passes.
- Recognizes official Codex bot submitted reviews, explicit clean comments
  naming the commit, or a completed activity row naming that commit joined with
  a post-completion clean PR reaction (stale reactions rejected; abbreviated
  hashes verified against git; invalidated on new head). Retargeted PRs require
  local review (native omits reviewed base). Reactions alone, "Completed" rows
  alone, or absence of findings never pass. Open findings persist across later
  clean results or outages until individually disposed.
- CI consumes native evidence without a model. Unreadable review history
  preserves CI's prior check and reports incomplete evidence locally (never
  partial clean). A final head+diff check after publishing catches concurrent
  pushes as `UNREVIEWED`. Joining a native clean result publishes a diff-bound
  record once (triggering CI even on late reactions; sweep records these too)
  and neutralizes incidental bot mentions to plain names so copied footers do
  not trigger cloud tasks. Local commands stop on closed/merged PRs (re-checked
  before publish); triage late post-merge findings in follow-up PRs.

#### Round cap

Full-cycle count is **advisory** — no count blocks a review
(`ROUND_CAP_ENABLED` in `scripts/dev/review_gate.py` restores the legacy
3-cycle cap). After **3 full cycles**, the delivery owner checks whether
recurring findings point to a design problem. At **5**, record the decision
to simplify, split, or continue and why in the PR summary. Replace stale
progress notes and link review records for history. At **10**, the convergence
warning repeats the scope check. These reminders need no operator approval.

Batch fixes for regressions and violations of the intended behavior. For
unrelated pre-existing minor defects, verify the same failure on the base,
track it separately and cite that evidence in a reasoned disposition. A
change that exposes or worsens a defect still needs attention here. Rebut
invalid or repeated findings with evidence. Open P0/P1 or security findings,
provider limits, required family coverage and CI remain authoritative.

- **Cycle accounting:** Starts on the first completed full review and includes
  up to one other distinct model family on the same revision. Repeating a
  family, adding a third family, or changing revision/diff starts a new cycle.
  Unknown families cannot share a cycle. Native reviews group by explicit
  reviewed commit (plus diff key when present). Receipts dedupe by identity;
  dispositions, `FAILED` attempts, and targeted follow-ups spend zero cycles.
  Legacy unknown history is reported uncounted; retargeting/rewriting never
  resets the ledger, and the ledger never establishes coverage by itself.
- **Proportional follow-up coverage (`scope=fix`):** After a clean review or
  minor findings, `review.sh` asks an independent reviewer to inspect the
  cumulative delta from the full review, interactions with original work, and
  prior findings (with original diff + history). Applies to small fixes, doc
  edits, and attestations (file type alone never exempts scrutiny).
  - **Base-merge reconstruction:** After a base merge, git reconstructs the
    previously reviewed contribution on the new base to separate subsequent
    author edits (including conflict resolutions and reversions) from the
    integrated upstream diff (supplied separately for interaction checks).
    Conflict resolutions show both reviewed side and integrated base; other
    paths use the automatic merge baseline; unreadable reconstruction falls
    back to the unseparated delta. Upstream file count is not expanded PR scope,
    and an empty author delta does not prove prior reasoning holds; reviewers
    may decline uncertain scope.
  - **Severity evidence:** Each declared finding needs a title starting with
    `[P2]` or `[P3]` or the matching badge for a bounded follow-up. Each
    native inline comment needs its own title. Missing, extra or conflicting
    titles require full review. Labels in prose cannot supply a missing title.
    The gate recognizes two literal examples in explanations, the full
    `[P0]/[P1]/[P2]/[P3]` scale and negative observations such as “no line
    starts with a `[P0]` label”. Other P0/P1 mentions require full review.
  - **Scope & receipts:** Bounded follow-ups must preserve original design and
    security assumptions (reviewer confirms scope and inspects every changed
    line). Material behavior/trust-boundary changes, invalidated reasoning,
    P0/P1 or unclassified source findings, or uncertain scope require a full
    pass (`--fresh`). Declined follow-ups do not auto-spend rounds or repeat
    the same scope prompt. `scope=fix` carries original reviewed commit +
    current endpoints (git-verified for diff keys and ancestry), preserves only
    original full-review families (never adding the follow-up family), and
    always diffs cumulatively from a full review (no chain of unchecked
    receipts). Open findings on current diff still block.
  - **Manual record & verifier:** External follow-ups use
    `record <file> --independent --reviewer-name <who> --scope fix --reviewed-from <full-review-sha> --fixes-only`
    (`--fixes-only` attests checking all changes/interactions, answering prior
    findings, and bounded scope). Optional
    `git config review.verifier ollama:<model>` remains available (none
    required by default).
- **Flags & proposals:** `--authorize-full-review REASON` forces a full pass
  where a follow-up would run and records the reason; `--fresh` forces a full
  pass; `--reviewer` picks provider (neither bypasses coverage or open
  findings); `--review-cycle-grant` is ignored while advisory. Governed review
  (`request_review`) is optional escalation. Markdown-only `docs/proposals/**`
  changes get advisory review when trusted-base policy enables it (runtime,
  policy, and auth changes never qualify); findings are non-blocking and
  merging a proposal does not authorize implementation.

#### Reviewer selection is an agent decision

The authoring agent selects the reviewer based on independent perspective
(another family), continuity for bounded fixes, availability, budgets, and
required family coverage — no universal default. Briefly explain the choice in
the PR body or handoff (no extra model call needed); findings require fixes or
dispositions regardless of provider.

Pass `--reviewer codex`, `--reviewer claude`, or `--reviewer antigravity` to
`review.sh`, or set `UNITARES_REVIEWER` (CLI wins):

```bash
unitares-github -- review --reviewer claude
# Or pass the selection through the delivery workflow:
UNITARES_REVIEWER=claude ./scripts/dev/ship.sh "fix: describe the change"
```

- **No provider specified:** `review.sh` reads/joins existing evidence and
  reports findings, starts no new local/native review, and exits `2`
  (`UNREVIEWED`) if new review is needed. Explicit `--reviewer` or `--fresh`
  (with provider) requests implementation review of a proposal instead of its
  advisory shortcut. Missing choice never waives sensitive coverage or clears
  findings; council/human reviews remain valid.
- **Unattended sweep & author-family exclusion:**
  `review.sh sweep --reviewer claude --reviewer antigravity --worktree PATH`
  (or all three: `--reviewer claude --reviewer codex --reviewer antigravity`)
  gives an ordered fallback list filtered by availability, cooldown, retry
  budget, missing family, and author-family exclusion (1 attempt/tick).
  - **Family.** Use the lab that produced the base model. Claude in `agy`
    counts as `anthropic`, Gemma as `google`, GPT-OSS as `openai` (even local),
    GLM as `zhipu`, Grok as `xai` and DeepSeek as `deepseek`. Muse and Llama
    identify `meta` authors even on sensitive changes. Unclassified models
    (`hermes-4-70b`, `unavailable`) identify no family.
  - **Author-set sources (combined):** (1) every PR body provenance signature
    (`Model:` directly followed by `UNITARES agent:`, outside fences/quotes);
    (2) branch prefix (adds, never replaces: only `codex/`, `claude/`,
    `gemini/` name a family; `agy/`, `antigravity/`, `hermes/` name none — e.g.
    `claude/` signed by Gemini excludes both `anthropic` and `google`); (3)
    unique PR commit model markers and recognized author/co-author addresses
    (accounting for verified squash-merged stack parents per
    [branch ownership](#branch-ownership); applies even on unsigned PRs). If
    commit history is unreadable, ordinary reviews fall back to signatures +
    prefix, the sweep skips sensitive PRs, and the gate requires a known
    opening author before counting independent reviews or accepting waivers.
  - **Routing:** Three providers (with `agy` on Gemini) route each family to
    the other two; unknown authors use configured order; if only author
    families are configured, sweep starts nothing. Local Codex CLI cooldown
    leaves its enabled native route available; expired/unavailable native lets
    sweep pick the next provider. `UNITARES_REVIEWER` supplies a single
    fallback when no flags are given (neither -> starts nothing). Printed
    candidates are alphabetical (`PROVIDER_ORDER`); `default_reviewer` returns
    only the env choice or `None`.

#### Review provider availability

`scripts/dev/review_providers.json` is the repo-wide switch for downed
reviewers. Entries under `disabled` are skipped by local runs, sweeps, and (for
Codex) native review in every checkout; check it before posting `@codex review`.
Explicit `--reviewer` never retries a disabled provider. Remove durable entries
only after restoration; temporary entries expire at `retry_after` UTC. This
file is in `second_family_paths` and gate-owned (two families required; never
waivable).

- **Host-shared CLI cooldowns** (`$XDG_STATE_HOME/unitares/review-gate`,
  default `~/.local/state/unitares/review-gate`):
  - Quota errors pause until the provider's reset time when recognized and
    within 1 week (Claude: Unix timestamps, daily clock times in host local TZ
    when unspecified, dated weekly resets, model-specific limits).
  - Unknown reset times, startup failures, and retired models pause **1h**;
    sign-in/subscription failures pause **6h**.
  - Antigravity limits apply per model; lost access pauses all its models.
  - Next eligible sweep retries unchanged diffs post-cooldown; explicit
    `--reviewer PROVIDER` can retry earlier once access returns. A passing pinned
    review clears its cooldown and any account-wide access hold. Other models
    keep their own limits.
- **Outage records & retries:** Public records stay `FAILED`; continuing
  quota/access failures renew the pause without repeating notices per
  diff/provider/model. Optional `failure=provider` affects retry count only
  (sweep also recognizes legacy CLI errors and redacted provider-unavailable
  messages; historical follow-ups require heading matching fix-record source
  commit + well-formed source diff key). Startup errors, retired models, and
  malformed reviews count toward the **3-attempt limit**. Incomplete findings
  stay open and need a full review: PR includes finding text from interrupted
  answers with a declared count (or explicit titles without verdict), flagging
  omissions resembling provider diagnostics (raw output is in host private
  `.review-cache`).

<a id="second-family-review"></a>
**Second-family review for security-sensitive paths and capability PRs.** Any
diff touching `scripts/dev/review_policy.json`'s `second_family_paths` (OAuth,
identity/auth, MCP authorization gate, lease/effect authorization, strong-model
host adapter and Antigravity client, dialectic reviewer backends, the review
gate and provider switch, GitHub workflows with write permissions, deployment
environments, secrets, `pull_request_target`, or `workflow_run` triggers plus
`repo-scope.yml` and `release-seams.yml`, and governance-sensitivity manifest
files; `_boundary` notes deliberate exclusions) — or any non-proposal PR
declaring `Classification: capability` — needs a passing full review (`CLEAN`,
or `FINDINGS` with all dispositions recorded) from **two different model
families** outside all contributing author families before `review` passes (and
before the queue arms merge). Markdown-only `docs/proposals/*.md` remain
`proposal_advisory` in CI and local `review.sh`.

- **Trust & follow-ups:** CI reads `review_policy.json` from the PR's base ref
  (never PR head); unreadable changed paths fail closed to two families.
  `scope=fix` preserves only verified full-review families and never adds the
  follow-up reviewer's family.
- **Family credit & supplemental reviewers:**
  - Native Codex / Codex CLI = `openai`; Claude = `anthropic`; Gemini =
    `google`; Antigravity = the family of the eligible model pin kept by a
    completed run (hosted GPT-OSS = `openai`). Run Antigravity via `review.sh`
    to record the pin. Direct reviews and first-pass sweeps skip pins that
    cannot earn credit, including Gemma and `default`. Manual `record` named
    `agy`/`antigravity` earns no credit.
  - Except for hosted Muse, manual review names must identify one family (`gemini-council`,
    `gpt-5-reviewer`, `claude-reviewer`); `council` gets no credit. Manually
    named GPT-OSS and local reviews are supplemental by default. Findings
    still need responses and author exclusions still apply.
  - **Hosted Muse (`meta`)** counts once across hosts. Give a fresh reviewer
    only the complete public, cloud-permitted diff and a neutral prompt. Check
    the completed turn's provider and exact served ID. A model selection,
    subscription or usage summary alone is insufficient. Record the unedited
    result with `review.sh record FILE --independent --reviewer-name hosted:cli
    --served-model muse-wonder-1.0` (use `hosted:t3` for T3 and replace the
    example ID with the actual one). Use the GitHub App wrapper where required.
    This is a trusted recorder's attestation. The gate checks the marker
    against `_HOSTED_MUSE` and does not query the provider. Keep the exact ID.
    The only supported suffixed ID is `muse-wonder-1.0-contributor`.
    Leave other variants and ambiguous executions uncredited. A follow-up
    can preserve existing coverage only. It cannot add a family. Local
    Glimmer follows the separate policy below. A Muse author excludes Meta.
  - Only capability PRs with known paths entirely outside the sensitive list
    and the gate itself can pair an independent hosted pass with a verified
    [local Muse Glimmer 1.5 30B review](local-pr-review.md#review-with-muse-glimmer).
    Local Meta credit requires a full pass on the current head and diff using the
    digest pinned by the target branch. Manual records, follow-ups and
    waivers cannot supply that credit.
  - **Distinct non-author major-model fallback (capability-only):** When
    `capability_distinct_major_fallback: true` is set in the target branch's
    `review_policy.json`, a non-proposal `Classification: capability` PR whose
    changed paths stay completely outside `second_family_paths`, `WAIVER_NEVER`,
    and `waiver.never_waive` (with known authorship) may satisfy its second
    review when **both** reviews are independent full reviews on the same diff
    key (not carried from an earlier diff and not `scope=fix` follow-ups) from
    two **distinct major model generations** of the same non-author family with
    verified concrete model IDs (for example `grok-4.7` + `grok-5-beta`,
    `gpt-5.6-sol` + `gpt-6.1-sol`, or `claude-opus-4-8` + `claude-opus-5-5`) —
    **only** when every remaining non-author family is unavailable and attested
    on at least one full record via
    `review.sh record FILE --independent --reviewer-name <verified-model-id> --unavailable-family FAMILY:REASON`
    (`quota`, `outage`, `auth`, or `absent`; pass the bare concrete model ID or
    a recognized provider prefix in `--reviewer-name`, not `subagent:...`). Bare
    lane labels without a concrete model ID (such as `codex`),
    same-generation variants/tiers (`grok-4.7` + `grok-4-fast-reasoning`,
    `claude-opus-5-5` + `claude-sonnet-5-5`, `gpt-6.1-sol` + `gpt-6.3-astra`),
    non-mainline/placeholder IDs (`grok-code-*`, `gpt-oss-*`, `deepseek-r1`,
    `default`), carried records, and `scope=fix` follow-ups never anchor or
    earn fallback credit. Clean base merges that leave `diff_key` unchanged
    preserve the pair (matching the non-head-binding rule for second-family
    evidence); any diff-changing edit requires fresh reviews.
    `second_family_paths` and gate files still require two distinct non-author
    families unconditionally.
  - **GLM (`zhipu`), Grok (`xai`), DeepSeek (`deepseek`):** Count as classified
    non-core hosted-lab families when recorded with a concrete eligible model
    ID (e.g. `glm-5.3`, `grok-4.7`, `x-ai/grok-4.7`, `deepseek-v3.2`).
    Eligibility validation is separate from execution attestation: the review
    gate validates marker shape, concrete Grok model-ID eligibility, and stamp
    consistency. Antigravity pins do not earn `xai` credit. For `xai`, bare
    hosts, family labels,
    CLI/build tags (`grok-build`, `grok-cli/0.4.2`, `grok-family`,
    `xai-reviewer`), dotted or hyphenated placeholder/default/unverified
    suffixes, requested/default choices, and branch prefixes never earn credit
    on their own; invalid, absent, or conflicting
    `reviewer`/`model`/`executedModel` stamps fail closed (bare `grok-4.7` and
    explicit `x-ai/grok-4.7` / `xai/grok-4.7` are normalized as equivalent). A
    non-concrete host or label such as `grok-build` never earns `xai` credit
    alone, whereas an independent verified concrete `model=` stamp (for example
    `reviewer=grok-build model=grok-4.7`) supplies the `xai` model evidence
    regardless of host, and any invalid or conflicting `model=` fails closed
    (including on `scope=fix` receipts). Author exclusion stays conservative across
    signatures and commit markers so historical or non-concrete `grok`/`xai`
    labels still exclude `xai` authorship without becoming eligible reviews.
    `review.sh` stays harness-agnostic and adds no hardcoded adapters for
    external CLIs or gateways: record reviews via
    `review.sh record --independent` with the full diff, a neutral prompt (no
    defect/verdict hints), unedited output, and the exact attested executed
    model ID (e.g. `grok-4.7` or `cursor:grok-4.7`). Local/Ollama-labeled runs
    remain supplemental. **Public content only for third-party gateways — never
    a private repo's diff.**
- **Identifiable author & Dependabot exception:** PRs without an identifiable
  model author cannot pass on these paths. Sole exception: Dependabot
  (`dependabot_authors` in `review_gate.py`) — opened from a branch of this
  repo, no model named, every commit either Dependabot's own (single parent,
  GitHub-signed, pushed by Dependabot per branch activity log) or no-diff
  (GitHub "update branch" merge or empty commit). Any two families may then
  review without a waiver; any unverified part (including an agent fix or skill
  attestation re-stamp) reverts authorship to unknown.
- **Exit 3:** `review.sh` never auto-starts the second review; with 1/2
  families passing it exits `3` and prints eligible
  `review.sh --fresh --reviewer <provider>` commands (or
  `review.sh record --independent`).
- **Operator waiver (`review.sh waive --reason "<why>" --operator-approved`):**
  - Requires >=1 non-author family passing this exact diff, with identifiable
    opening author and unique-commit attribution.
  - Tied to exact diff and author-family set (expires on diff, signature,
    commit-attribution, or target-branch author-set change; never carries
    across attestation-only commits).
  - **Size & count:** Counts changed lines on the two-family scope
    (`second_family_paths` files on `fix`; **all** changed files on
    `capability`), capping at **20 lines** (`waiver.max_changed_lines` from
    base) unless the operator passes `--allow-lines N` (`N >= changed lines`)
    for that diff (e.g., co-authored PR leaving one family). Max **2 waivers
    per PR** (`waiver.max_per_pr`).
  - **Never waivable** (even with `--allow-lines`): `review_gate.py`,
    `review_local.py`, `review_policy.json`, `review_providers.json`,
    `review.sh`, `review-gate.yml`.
  - Gate bounds size, not semantics — inspect hunks first. Waiver comments show
    waived hunks, author families, passing family, allowance, and reason. Held
    `review` checks list passing, author, and remaining eligible families
    (noting the waiver+allowance route in words when none remain, without
    printing a waive command). Bot comments are excluded; agents run `waive`
    only when explicitly instructed by the operator and never via the App.

**Reviewer identity.** The Claude runner requires a completed JSON result
with one first-party model in `modelUsage`, matching canonical ID and positive
output tokens. Antigravity reports no served model. A completed Antigravity
review earns credit for the `--model` pin its final run kept. The record
stores the accepted pin as `model`, and the family follows the pin. A Gemini
pin credits Google, and `claude-opus-5-5-high` credits Anthropic. A run without
a pin, a failed run, or an incomplete answer earns no coverage. Concrete
partial findings still require resolution.

**Antigravity (`agy`) as a reviewer.** Uses operator subscription login
when installed. Select it with `--reviewer antigravity` or configure it for
sweeps.

- **Isolation:** Never runs inside the checkout (prevents loading PR `.agents/`
  hooks/rules/permissions). Runs in a temporary workspace holding only
  `diff.patch` and `files/<repo-path>` from committed git objects (no symlinks,
  submodules, or out-of-repo paths). Instruction files (`AGENTS.md`,
  `GEMINI.md`, `CLAUDE.md`, `.agents/`, `.agent/`, `.gemini/`) get a
  `.review-copy` suffix (collisions keep first and list omitted in
  `omitted.txt`). Fresh temp `HOME` (login keychain linked only, blocking
  `~/.gemini` grants/MCPs), `--mode plan --sandbox` (omitting
  `--disable-slash-commands`, which disables plan mode in `agy` 1.2.11); shell
  commands denied.
- **Models & per-model tracking:** Default is Gemini 4 Neon (High); override
  via `--agy-model <model>` or `REVIEW_AGY_MODEL`. Built-in reviews require
  a pin. A failed attempt may record it as `requested_model`. Any rejected
  pin receives a per-model `invalid_model` cooldown. Second-family suggestions
  and configured sweeps can use `AGY_FAMILY_MODELS` for missing eligible families.
  Anthropic uses `claude-opus-5-5-high` and Google uses `AGY_DEFAULT_MODEL`.
  Author families are excluded and cooling or exhausted lanes are skipped.
- **Dialectic backend & privacy:** `UNITARES_DIALECTIC_REVIEWER_HOST=antigravity`
  uses its own backend (~120 KB inline prompt cap; ignores `REVIEW_AGY_MODEL`).
  Google may collect interaction data unless opted out; reviews send the diff
  and changed files.

```bash
curl -fsSL https://antigravity.google/cli/install.sh | bash
agy        # once, interactively: sign in, then /exit
./scripts/dev/review.sh --reviewer antigravity
./scripts/dev/review.sh --reviewer antigravity --agy-model claude-opus-5-5-high
```

#### Requesting review without local tooling

**Check [provider availability](#review-provider-availability) first:** while
Codex is disabled, use
[Recording a review without gh](#recording-a-review-without-gh).

When native Codex review is enabled and local CLIs (`gh`/Codex/Claude) are
absent:

1. Post `@codex review` as a top-level PR comment (`gh`, GitHub MCP connector,
   or REST API; drafts included).
2. `review` re-runs on the Codex bot's comment (`clean (codex-native)` or
   review threads).
3. **Fix:** push, then post `@codex review` again (native triggers on PR open,
   not every push). **Rebut:** reply on the thread, render a disposition via
   `review.sh dispose <file> --emit` (below), and post verbatim (thread replies
   alone are not read). [Round cap](#round-cap) rules apply.
4. On "Something went wrong" (e.g. `Provided git ref … does not exist`), retry
   once; a second identical failure is an outage to report, not loop on.

Never hand-build a `unitares-review v1` record.

#### Recording a review without gh

Agents without `gh` — or hosted sessions whose proxy attaches the operator
login (direct posting refuses any credential able to read `GET /user`) — record
a **subagent or council review** using `--emit`. With `gh` and the agents App,
omit `--emit` (`unitares-github -- review record ...`); valid anytime, not only
during outages.

1. Run the review in a **fresh context** that did not write the diff (subagent
   or council given only diff + `REVIEW_PROMPT` from `review_gate.py`;
   `request_review` and `consult` do not qualify). End with `VERDICT:` preceded
   by ~25+ words of reasoning (what was examined/verified); bare verdicts fail.
2. Push first, then render via the tool (never by hand):

   ```bash
   ./scripts/dev/review.sh record review.txt --independent --emit \
       --reviewer-name subagent:<model>-fresh-context   # or <family>-council
   ```

   `--emit` needs no `gh`, refuses an unpushed HEAD, and keys against
   `origin/master` (pass `--base origin/<base>` for other bases).
3. Post the printed body **verbatim** as a top-level PR comment.
4. To fix, push and re-review; to rebut without `gh`:

   ```bash
   ./scripts/dev/review.sh dispose dispositions.txt --emit \
       --findings <n> --reviewer <reviewer from the open record> --cites <its URL>
   ```

   One numbered line per finding (`1. fixed in <sha>` or `1. rebutted: <why>`).
   Copy `--reviewer` and `--cites` verbatim from the open record. CI checks the
   diff key and count, plus the `#pullrequestreview-…` URL for native reviews.
   For hosted Muse, use the original `hosted:cli` or `hosted:t3` reviewer.
   On every PR, closing a local Glimmer finding requires the exact `muse-local@<digest>`
   reviewer and the original review comment URL, even when the review
   cannot earn [Meta credit](local-pr-review.md#review-with-muse-glimmer).

Fresh same-model contexts count for ordinary code; sensitive diffs also need a
distinct model family. Name the reviewer honestly in `--reviewer-name`.

**Delivery via `ship.sh` and `--resume`.** `ship.sh`'s default `auto` route
opens a draft PR for every change:

```bash
./scripts/dev/ship.sh "type(scope): concise message"
```

- `./scripts/dev/ship.sh --stage-all "type(scope): concise message"`: stages
  all worktree changes, branches if needed, commits, pushes, and opens a draft
  PR (runtime and detached-HEAD mint fresh branches; non-runtime on a named
  branch reuses it).
- `./scripts/dev/ship.sh --plan "..."` / `--stage-all --plan`: preview the route
  and any new branch prefix without mutating the index. The whole-worktree
  preview stages into a temporary index and object directory. Moving a file
  out of a runtime directory counts as a runtime change. If the prefix is
  unresolved, set `UNITARES_SHIP_AGENT` before shipping.
- `--direct`: docs/tests-only opt-out knowingly skipping a PR. `--auto-merge`:
  opt-in only when explicitly operator-requested.
- **Resume pushed docs/tests/tooling fix:**

  ```bash
  UNITARES_AGENT_UUID=<your-bound-uuid> ./scripts/dev/ship.sh --resume --reviewer claude --wait
  ```

  Joins review, waits for CI (`--wait`; without it, pending validation exits
  `2`), runs `git prepr`, marks ready, adds `approved-to-merge`, and runs
  strict closeout (`--resume --plan` previews read-only). Needs host
  `git-prepr`, `git-closeout`, and GitHub App runner (or explicit
  `GH_TOKEN`/`GITHUB_TOKEN`; refuses interactive `gh` fallback). Never commits,
  pushes, runs local full tests, updates base, or arms auto-merge.
  - **Guards:** Opening owner only (terminal footer matches
    `UNITARES_AGENT_UUID`; refuses `Delivery mode: manual` or multiple agent
    signatures). Path allowlist: `docs/operations/`, `docs/dev/`,
    `docs/changelog.d/`, `tests/`, `scripts/dev/`, `scripts/diagnostics/`,
    `.github/workflows/` (`second_family_paths` only after two-family pass;
    excludes scientific proposals, registered stop rules, identity ontology,
    public-site prose, runtime auth/identity). Parks on dirty worktree, head
    mismatch, active surface claims, open findings, incomplete/failed review or
    CI, unavailable reviewers, `capability`, or governance-sensitive paths.
    Records a per-head readiness receipt: repeat `--resume` rechecks without
    renewing `approved-to-merge`; a follow-up push without a receipt renews a
    pre-existing label once after validation unless externally removed/vetoed.

### 3. Parallel / simultaneous work

- <a id="single-writer-surfaces"></a>**Single-writer surfaces:** Check open PRs
  (`gh pr list -R CIRWEL/unitares --search "in:title,body <surface-keyword>" --state open`,
  plus `CIRWEL/unitares-governance-plugin` when cross-repo), run
  `git surface claim`, and branch from or comment on any open PR instead of
  starting a parallel attempt:
  - **Migrations:** `db/postgres/migrations/`
    (`tests/test_migration_registry_versions.py`).
  - **Identity / onboarding** (coupled across `unitares` and
    `unitares-governance-plugin`): `docs/ontology/identity.md`,
    `commands/governance-start.md`, `skills/governance-lifecycle/SKILL.md`,
    shared contract *Strict Identity, Simple Contract*;
    `src/mcp_handlers/identity/`,
    `src/mcp_handlers/middleware/identity_step.py`,
    `src/mcp_handlers/support/agent_auth.py`,
    `src/mcp_handlers/schemas/identity.py`.
  - **`docs/ontology/plan.md`:** historical ledger locator
    (`plan-2026-06-14.md`); never append — use `docs/ROADMAP.md` and issues.
  - **Hot RFCs:** `docs/proposals/active/plexus-scope.md`,
    `docs/proposals/active/surface-lease-plane-v0.md`,
    `docs/proposals/active/surface-lease-plane-phase-a-plan.md`,
    `docs/proposals/active/beam-footprint-roadmap-v0.md`,
    `docs/ontology/beam-coordination-kernel.md`.
  - **Large test consolidations:** open a draft PR or issue before deleting
    >~200 lines of tests.
  - **Product prose:** `README.md`, `docs/PRODUCT_DEFINITION.md`,
    `docs/ROADMAP.md` (`check_doc_drift.py` and `check_doc_health.py` pin
    phrasing; no competing rewrites from shared audits).
  - **Plugin skill mirror** (`unitares-governance-plugin/skills/`): never
    hand-sync. `.github/workflows/plugin-skill-sync.yml` and
    `scripts/dev/open-plugin-skill-sync-pr.sh` own `auto/plugin-skill-sync`
    (`SKILLS_MANIFEST.sha256`); unavoidable manual syncs must be titled
    `chore(skills): sync mirror …`.
- **Correcting an architecture fact in prose:** Grep and update all
  reader-facing docs (`README.md`, `docs/` outside `proposals/`, `skills/`,
  `AGENTS.md`/`CLAUDE.md`) in the same PR, and add a row + deny-pattern to the
  Contested Claims Registry in `docs/dev/CANONICAL_SOURCES.md` for
  `check_doc_health.py`.
- **Changelog entries:** Add a fragment in `docs/changelog.d/`
  ([`docs/changelog.d/README.md`](../changelog.d/README.md)); never edit
  `docs/CHANGELOG.md` directly in ordinary PRs.
- **Branch hygiene:** Per `docs/operations/branch-hygiene-runbook.md`. Branches
  with unique local work (`git cherry master <branch>` showing `+`) are held
  for review, never auto-deleted.

### 4. Landing work — do not babysit the queue

`master` enforces `strict` and `enforce_admins` across 7 required checks (~15m
slowest job), so every merge invalidates all other open PRs.

**Queue instead of polling.** Once validated and holding queue-entry authority,
mark ready and add `approved-to-merge` together (drafts cannot be queued;
readiness-only successors leave PRs ready and unlabeled).
`scripts/ops/pr-babysitter.sh` (launchd every 5m while awake; requires explicit
`PR_BABYSITTER_REPO` and `PR_QUEUE_BASE`, repo-scoped state dir, and
`PR_QUEUE_STATE_FILE` on migration to retain pins/history) arms **one PR at a
time** in FIFO label order. Never run `gh pr merge --auto` or a multi-PR
update-branch loop (`unitares-governance-plugin` uses manual
`gh pr update-branch` since auto-merge is disallowed there).

- **Approval pinning & label renewal:** Applied by the authorized delivery
  owner; operator vetoes by removing it; forks are never armed (manual
  operator merge).
  - Within **15 minutes**, the queue pins head + diff fingerprint
    (`master...<SHA>` added/removed lines or blob SHA) and arms with
    `--match-head-commit`.
  - Clean base updates preserve approval: directly on GitHub base update when
    fingerprint matches (`auth_path` still requires passing `review` on
    `second_family_paths`), or across a stacked-parent landing (already
    targeting `master` and pinned beforehand), overlapping merge, or
    agent-pushed clean base merge verified statelessly by
    `scripts/ops/verify_clean_base_merge.py` (2-parent merges onto `master`,
    zero manual edits/conflict resolutions/mode tampering; refuses
    distinct-content 3-way overlaps on `second_family_paths`). After an
    agent-pushed clean merge, later head moves under that label keep requiring
    clean-merge proof.
  - Renew `approved-to-merge` (remove, then add) after: retargeting a stacked
    PR onto `master` >15m after labelling, any follow-up push, manual conflict
    resolution, or an unpinned label >15m old. Pinning catches honest
    mutations, not hostile shared-credential actors.
- **Governance-sensitive PRs:** PRs labelled `governance-sensitive` or matching
  `docs/dev/GOVERNANCE_SENSITIVITY.md` are armed once their diff touches
  `second_family_paths` and `review` passes on current head (two families).
  - Optional gates (off by default): `PR_QUEUE_REQUIRE_EFFECT=1`
    (`Expected effect:` line), `PR_QUEUE_VETO_WINDOW_MIN=<minutes>` (24h veto
    window), `PR_QUEUE_SENSITIVE_DELEGATED=0` (never-arm). Label removal vetoes
    anytime (cooperative: shared login). Waiting PRs are skipped (one notice
    per head) without holding the slot.
  - **Never armed (agent lands directly once CI green + two non-author families
    pass current head):** diffs touching the sensitivity manifest,
    `scripts/dev/check_governance_sensitivity.sh`, or
    `.github/workflows/governance-sensitivity.yml`; 300+-file diffs; matched
    files without patch; unreadable policy or label time.
  - Transient base-manifest/compare read errors retry once in-tick and hold
    quietly (disarming an armed PR without letting another jump) until
    `PR_QUEUE_UNREADABLE_TICKS` consecutive failing ticks (default `3`), when a
    persistently unreadable manifest fails the tick and a persistently
    unreadable compare posts one notice (agent lands) and skips.
- **Holds, order, target:** `automerge-hold` / `no-auto-merge` disarm and pause
  without withdrawing `approved-to-merge`. `merge after #N` (or `owner/repo#N`)
  holds until `#N` merges/closes (unreadable dependencies hold). Only PRs
  targeting `master` are queued.
- **Waiting for required checks.** An unarmed PR keeps its turn for five
  observations of missing or pending required checks. On the sixth, the
  queue records `required-wait` (and posts one `required-missing` notice when a
  required check such as `review` is `MISSING`) and considers later PRs. The
  original PR keeps its priority and still needs every required check. A new
  head, renewed approval or a completed evaluation resets the wait.
- **Repeated arm failures.** If `gh pr merge` fails across
  `PR_QUEUE_ARM_FAILURE_TICKS` (default `12`, matching pre-arm refusals) failed
  arm attempts on the same head while the PR stays unarmed (for example, an
  unresolved review thread in a repository with auto-merge disabled), the queue
  posts one `arm-failed` notice naming GitHub's error, records
  `automation_broken`/`arm-failed`, and considers later PRs while retrying the
  head each tick. Wrapper pre-arm read/race errors (exit `2`) and
  wrapper-triggered base updates (exit `3`) are not counted as arm failures.
- **Failed checks & infra retries:**
  - Up-to-date head failures re-run failed Actions jobs once with
    `merge-retried` (applied before re-run, removed if nothing started), then
    skip until fixed and unlabelled. Stale `merge-retried` auto-clears when
    checks pass or head advances past the retried head. Behind-base failures
    without an active retry on that head — whether GitHub reports `BEHIND` or,
    on repositories without strict branch protection, `UNSTABLE` while compare
    shows the head lacks `master` — update onto `master` and re-run;
    still-failing `merge-retried` PRs stay skipped across base moves.
  - **Failures `master` shares (or still pending on `master`):** when every
    failing check on a PR is also failing on the `master` commit the tick
    judges against (the newest finished, non-skipped run of each name, read
    with `filter=all`; a failing status context is matched against the base's
    commit statuses), the PR waits for `master` (first for its other checks to
    finish, and ahead of the macOS infra lane): no re-run, no update, no
    `merge-retried`. One it already carries comes off, at most once per
    approval, so a flaky `master` cannot cycle it. It is recorded
    `automation_broken`/`base-red`, never adoptable, with one notice per head;
    `ready-when-validated` drafts get the same. When `master` has just advanced
    and one or more of those failing check names are still queued or in
    progress on `master` with no completed verdict yet, the PR likewise waits
    (`automation_broken`/`base-pending`, no notice, no retry spent, no update)
    until `master` settles. A PR whose own checks pass (such as the fix) still
    arms. Matching is by check name, so a PR's own failure inside a check
    `master` also fails shows only once `master` is green. An unreadable
    `master` falls back to the rule above.
  - **Unassigned macOS runner starvation** (`macos platform tests` cancelled
    with no runner, no steps, `"was not acquired by Runner"` annotation, all
    other jobs passed/skipped; verified by
    `scripts/ops/classify_infra_failure.py`) is separate from `merge-retried`:
    `scripts/ci/rerun_unassigned_runner.py` does 1 immediate retry
    (`MAX_ATTEMPTS = 2`); the queue runs up to `PR_QUEUE_INFRA_RETRY_MAX`
    (default `4`; `0` disables) exponential backoff retries
    (`PR_QUEUE_INFRA_RETRY_BACKOFF_MIN`, default `20m` -> 20m, 40m, 80m, 160m
    from failure completion, keyed to approval/declaration lineage) without
    `merge-retried`. Never holds the slot; unarmed PRs in backoff/exhausted are
    not re-updated on base moves until backoff elapses or label renewed (armed
    PRs still follow armed-`BEHIND` disarm+update). Applies to
    `ready-when-validated` drafts too.
  - `ACTION_REQUIRED` checks hold the PR; inspect the named check.
- **Slot ownership, disarming, and notices:**
  - External arms are disarmed on the next tick (with notice; label stays)
    except `operator-armed` (kept, holds slot).
  - Queue arms disarm on `CONFLICTING`, failing checks on current head,
    `ACTION_REQUIRED`, content change, or label removal (label stays except on
    removal).
  - Opaquely `BLOCKED` arms (no visible failing/pending/action-required check)
    disarm after grace (**15m** Dependabot, **90m** otherwise), quarantine the
    head, advance the slot, and exit nonzero until explainable/changed.
  - Non-transient skips post one deduped comment per reason+head (transient
    waits post nothing). Opaque blocks also write a deduped
    `unitares.pr_queue_attention.v1` JSONL event beside approval state
    (override: `PR_QUEUE_ATTENTION_FILE`) naming PR, head, stable
    `dependency-steward` role, blocker, next action, and null terminal state
    (observing process UUID != owner).
- **Base updates (unarmed only):** Only the 1 head-of-queue or armed PR is ever
  updated. `BEHIND` head-of-queue updates unarmed via
  `PUT /pulls/<n>/update-branch` with `expected_head_sha`, keeping its slot
  until checks pass and content matches. Armed PRs turning `BEHIND` disarm,
  update, and re-arm by the same rule. `operator-armed` updates only if GitHub
  has not within **3m**.

**Declared drafts (`ready-when-validated`) run first each tick** (targeting
`master`, without `approved-to-merge`):

- **Pinning:** Pins head + diff fingerprint in its own state file; post-label
  commits, unverified diff changes (without
  `scripts/ops/verify_clean_base_merge.py` proof), or labels first seen
  unpinned more than 15 minutes after application lapse until renewed (once
  pinned, a declaration remains eligible across long CI or review waits; pushes
  fixing findings need a fresh declaration).
- **Preflight & `review-requested`:** Adds `review-requested` when no passing
  review exists (including `action_required` for a missing family) and neither
  `review-requested` nor `no-auto-review` is set — deferred until preflight
  checks (`smoke` when in `PR_QUEUE_REQUIRED_CHECKS`,
  `FLEET_QUEUE_REQUIRED_CHECKS`, or rollup, or whitespace-free names in
  `PR_QUEUE_REVIEW_PREFLIGHT_CHECKS`) pass `SUCCESS`. Never strips existing
  `review-requested` or gates ready/queued PRs.
- **Promotion gate & atomicity:** Promotes only when `MERGEABLE`,
  `review=SUCCESS` (always required here regardless of
  `PR_QUEUE_REQUIRED_CHECKS`), and all other checks reported with none failing,
  pending, or parked. Re-reads head+labels (mid-tick hold aborts) -> marks
  ready -> adds `approved-to-merge` -> pins approval -> removes
  `ready-when-validated`. Fails closed (unpinnable approval withdrawn, keeping
  declaration; while both labels exist, approvals step neither pins nor arms;
  interrupted promotions resolve on a later tick).
- **Exclusions:** Never promotes forks, `governance-sensitive` /
  `operator-armed` / `automerge-hold` / `no-auto-merge`, governance-sensitive
  diffs, stacked PRs, missing/ambiguous `Classification:`, or
  `Classification: capability` outside `second_family_paths` or passed via
  waiver.
- **Budget & fairness:** Stops starting new drafts after
  `PR_QUEUE_DECLARED_DEADLINE_SEC` seconds (default `120`), always running >=1.
  Least-recently-worked first, except newly declared drafts, new heads, or PRs
  updated >1m after last turn end lead (protecting the 15m pin window); worked
  drafts rotate to back. Lasting refusals post one notice; waits post nothing.

**Draft hygiene & stacking:**
- **Drafts stay pinned:** Never sweep-merge base into idle drafts.
  `.github/workflows/draft-base-refresh.yml` is manual-only for one positive PR
  number (12h quiet, same-repo, live-state, exact-OID lease, `no-base-refresh`,
  dedicated-token, and post-push CI guards; rejects all-draft sweeps).
- **Max stack depth 2:** Fold overlapping work into one PR. Land or close
  drafts quickly to avoid cascade debt.

### Dependency stewardship receipts

`scripts/dev/dependabot_triage.py` is report-only on GitHub (never labels,
pushes, reruns, readies, arms, or merges). Add
`--receipt PATH --fail-on-actionable` under `unitares-automation-run`:

```bash
unitares-automation-run --id launchd:dependency-steward \
  --name dependency-steward --source launchd --kind reconciler -- \
  python3 scripts/dev/dependabot_triage.py \
    --repos owner/repo \
    --receipt "$HOME/.local/state/unitares/dependency-steward.json" \
    --fail-on-actionable
```

- **Receipt (`unitares.dependency_steward.v1`, atomic):** Records exact head,
  classification, queue phase, stable owner role, first-seen/transition times,
  next action, and terminal evidence.
- **Reconciliation:** Disappearing from the open list is not terminal — queries
  the PR directly and marks terminal only on GitHub `MERGED`/`CLOSED`.
  Unreadable lookups or list-vs-direct mismatches record a reconciliation error
  and stay nonterminal without overwriting last phase. Out-of-selection
  `--repos` items are retained passively; allowlisted unreachable repos remain
  partial-by-policy.
- **Exit codes:** `2` steward action due; `1` repo coverage failed; waiting,
  approved, queued, and terminal phases are observable non-failures.
- **Deployment boundary:** Run under repo-scoped App credentials via
  `unitares-automation-run` (deployment config owns scheduler, repos, paths,
  principals). Expanding to `actions:write`, pushing to `dependabot/*`, or
  autonomous repair requires a separate authority grant with exact-head lease,
  path allowlist, bounded retry budget, and no branch-protection bypass or
  human-token fallback.

### Merge queue — the real fix, and what blocks it today

All 7 required checks report on `merge_group`: `tests.yml` (`smoke`,
`test (3.12)`, `dashboard`), `repo-scope.yml` (`scope`),
`documentation-validation.yml` (`validate`), and `.github/workflows/codeql.yml`
(`Analyze (actions)`, `Analyze (python)`). Keep CodeQL default setup **off**
while `.github/workflows/codeql.yml` (advanced setup) is active — re-enabling
causes GitHub to reject SARIF uploads and fail `Analyze (...)` (verify:
`gh api repos/cirwel/unitares/code-scanning/default-setup`, requires
code-scanning admin scope).

**Current blocker:** GitHub's native merge queue is unavailable on user-owned
repos (rulesets API returns HTTP 422 on `merge_queue`). Until moved to a GitHub
organization, `scripts/ops/pr-babysitter.sh` remains the serial queue.

### Merge-loss guards — the detective layer

Three server-side workflows detect silent loss and file/update a deduped
`ci-finding` issue:

| Workflow | Loss mode surfaced | When it runs |
| --- | --- | --- |
| `orphan-push-guard.yml` | Commits pushed to a branch after its PR merged/closed (real-time counterpart to weekly `stranded-work.yml`) | Registered client branches with the matching workflow on the pushed ref (older branches use weekly audit) |
| `merge-content-check.yml` | Merged PR whose head lacks the branch's newest recorded push (post-merge pushes route to orphan-push; base-side, covers old branches) | Every merged PR into `master` |
| `automerge-disarm.yml` | Auto-merge silently disarmed by a transient check failure (`automerge-hold` mutes intentional holds) | Every 6h; one tracking issue updated in place |

- **Fail-open with visible degradation (`scripts/ci/merge_loss_common.py`):**
  API errors never block delivery, but degraded runs emit `::warning::` plus a
  step summary.
- **Honesty limits:** Clean `merge-content-check` reports "no contradiction
  found", not "verified" (events API lags 30s–6h and retains ~300 events);
  missing `orphan-push-guard` on old branches is a coverage gap, not a clean
  verdict.
- **On `orphan-push-guard` failure:** Stop pushing to that branch; cherry-pick
  onto a fresh branch off `origin/master` in a new PR. Already-landed
  dead-branch pushes are `PRUNABLE` (pass, no issue). Deliberate branch reuse
  fires until the new PR opens — open it and close the finding as a false
  positive (fresh `<author>/<topic>-<id>` names avoid this).

## Quick reference

| Situation | Do this |
| --- | --- |
| Ship any change | `./scripts/dev/ship.sh "msg"` (draft PR default) |
| Ship whole dirty worktree | `./scripts/dev/ship.sh --stage-all "msg"` |
| Operator asks to ship/finish/deliver/open PR | Branch, commit, push, open draft PR without extra confirmation |
| Preview route | `./scripts/dev/ship.sh --plan "msg"` |
| Claude web harness | Already parks a draft PR on `claude/...` |
| Single-writer surface | Check open PRs + `git surface claim`; branch from or comment on any open PR |
| Green draft behind base | Leave pinned; serial queue updates once after readiness |
| Long-lived draft needs early base merge | Manually dispatch `draft-base-refresh.yml` with that PR number |
| Operator wants auto-merge | `./scripts/dev/ship.sh --auto-merge "msg"` (opt-in only) |
| Operator lands PR outside queue | Operator adds `operator-armed`, then `gh pr merge --auto <n>` (holds slot; unlabelled arms are disarmed) |
| Session ends before CI/review on qualifying draft | Add `ready-when-validated` ([conditional readiness](#declared-readiness)) |
| Unlisted capability, auth, or identity PR outside `second_family_paths` | Name both non-author review families (or attested distinct-major pair on non-auth/identity capability PRs when other non-author families are unavailable) in PR body; mark ready + `approved-to-merge` after required reviews pass + CI green |
| Ready PR with queue-entry authority | `gh pr ready <n>`, then `gh pr edit <n> --add-label approved-to-merge` (section 4) |
| Ready, labelled governance-sensitive PR | Pass 2-family `review` on current head; queue arms it (manifest/checker/workflow diffs landed directly by agent after CI + 2 non-author families) |
| Readiness-only authority | Mark unlabeled draft ready, leave unlabeled; await separate verified queue-entry grant + revalidation |
| Post-label push, >15m late retarget, conflict resolution, or `second_family_paths` 3-way overlap | Revalidate, then `gh pr edit <n> --remove-label approved-to-merge` and `gh pr edit <n> --add-label approved-to-merge` (clean base merges on already-pinned `master` PRs carry automatically) |
| Tempted to stack a 3rd PR | Fold into the one below |
| 3rd, 5th and 10th+ full review cycles | Follow the [scope reminders](#round-cap) for reassessment and the PR decision (advisory, non-blocking) |
| Docs/tests-only, skipping PR | `./scripts/dev/ship.sh --direct "msg"` |

## Per-entrypoint mapping

- **Codex (CLI):** Stage, then `ship.sh "msg"` (draft PR default); report
  delivery line at `/closeout`. `--direct` only to knowingly skip a PR on
  docs/tests-only work.
- **Claude (CLI, plugin harness):** Same — `ship.sh "msg"`.
- **Claude (web/cloud harness):** Enforces `claude/...` branch + draft PR
  automatically; keep work on that branch.

**Local Codex review isolation:** Invocation-local
`--ignore-user-config --ephemeral`, hooks/plugins disabled, auth and execution
rules preserved, read-only sandbox. Defaults: `gpt-6.1-sol`, medium effort,
30-minute full-review budget (`--codex-model` and `--codex-effort` override per
call). Unsupported CLI flags fail as `UNREVIEWED` (never silent fallback to
global config); global config is untouched. CI reads evidence with no paid
model; policy PRs affect the installed sweep only after merge and deployment
refresh.
