# Can a new agent tell what you decided?

We left a key decision out of four of five handoffs. Fresh agents
recovered all four by searching UNITARES. What changed when the answers
were also in the conversation history?
{: .lead }

Internal case study by the UNITARES project · Updated 28 December 2026<br>
[Searching across sessions](#searching-across-sessions) ·
[Using the latest reply](#using-the-latest-reply)
{: .meta }

<figure class="retrieval">
<figcaption>Decisions backed by evidence <span>Solid blocks mark supported answers in the order shown in each expandable list.</span></figcaption>
<div class="retrieval-pair">
<section>
<h2><span>01</span> Incomplete handoffs</h2>
<p>We chose five decisions from UNITARES. Four records predated the visible T3 project history.</p>
<div class="retrieval-score">
  Handoff alone <strong>1<small>/5</small></strong>
  <span aria-hidden="true"><i></i><i></i><i class="hit"></i><i></i><i></i></span>
</div>
<div class="retrieval-score memory">
  Handoff + UNITARES <strong>5<small>/5</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i></span>
</div>
<p>With T3 search, agents supported <strong>1/5</strong> from the handoff or original messages. We accepted written decision records in UNITARES, but excluded a T3 recap. Counting it would give T3 <strong>2/5</strong>.</p>
<details>
<summary>What did the five handoffs cover?</summary>
<ol>
  <li>Discord dispatch — whether to keep it as a fallback.</li>
  <li>Installation — which defaults to change.</li>
  <li><strong>Reviewer model — already in the handoff.</strong></li>
  <li>Proposals — which ones to put on hold.</li>
  <li>Launch wording — how to avoid a naming collision.</li>
</ol>
</details>
</section>
<section>
<h2><span>02</span> Evidence in both sources</h2>
<p>We chose a second set of five questions. One T3 Code conversation and the UNITARES records covered all five.</p>
<div class="retrieval-score">
  T3 conversation search <strong>4<small>/5</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i></i></span>
</div>
<div class="retrieval-score memory">
  UNITARES search <strong>5<small>/5</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i></span>
</div>
<p>All five UNITARES agents opened the right record first. The four successful T3 agents found the evidence on their second read.</p>
<details>
<summary>Which question went unanswered?</summary>
<ol>
  <li>Did keeping Discord dispatch also freeze new features?</li>
  <li>How should Claude connect locally and remotely?</li>
  <li>What did the user want from one app for several AI providers?</li>
  <li>Did the word “governance” imply control over agents?</li>
  <li><strong>When should agents look up shared memory? The T3 agent answered “unknown.”</strong></li>
</ol>
</details>
</section>
</div>
</figure>

The first test gave UNITARES a head start. Only one handoff contained
the answer, and the records reached further back than the conversations.
When we chose questions that both sources could answer, **only one
answer separated them**.

## The reply on the next page

Consider a question from both tests. The user had a tool
for assigning work through Discord. An agent suggested freezing new
features. Had the user agreed?

In a follow-up to the first test, we gave fresh agents the same handoffs
and let them search T3. The agent working on Discord found the right
conversation. It spent its last available read on a page that ended
just before the exchange.

<figure class="retrieval-trace">
<figcaption>The exchange about Discord <span>Message positions in T3 Code</span></figcaption>
<ol>
  <li><b>122</b> The T3 agent’s last available read ends here.</li>
  <li><b>126</b> An agent proposes a feature freeze.</li>
  <li><b>128</b> The user asks to keep Discord as a fallback.</li>
</ol>
</figure>

That agent found an accurate recap, but couldn't verify the user's reply.
The only answer that counted for the T3 group was the choice of reviewer
model, already in the handoff. All five UNITARES agents opened and cited
the matching decision records. Compared with the handoff alone, adding
UNITARES search increased time to answer by a median of 8.2 seconds
across the five pairs.

In the second test, a new T3 agent turned the page. The UNITARES agent
opened a record that separated the user's choice from the agent's advice.
**Both got the distinction right.** Keep Discord available. The feature
freeze was still a suggestion.

## Where the agents found the answer

In the second test, both groups got both questions with direct user
messages right. The other three questions relied on accounts of earlier
guidance, some drawn from UNITARES.

The remaining question was whether agents should load shared memory
automatically. The UNITARES agent cited an August decision to search when
earlier work matters and leave automatic recall off at startup. The T3
agent found the right conversation twice, cited proposals and said it
couldn't establish the policy.

Replaying its first page request returned a sentence describing that
decision. The log kept only metadata about the original response.
We can't tell whether the agent received the sentence or missed it
while reading.

A page can hold dozens of messages. A record can cover a single decision.
Including follow-up checks, agents opened 14 T3 pages and 13 UNITARES
records. Median time to answer was 20.3 seconds with T3 and 20.7 seconds
with UNITARES. These times exclude writing and maintaining the records.

## Searching across sessions

Should a team create a new connection or reuse one it already had?
An older record said the team had restored a connection. **A correction
22 minutes later** explained that it belonged to a different account.
Both agents with access to UNITARES found the correction. Our own
answer key had missed it.

In our third test, all 24 fresh agents could search conversations in
T3 Code. Half could also search records in UNITARES. We asked six
questions drawn from four conversations across two T3 projects.
Each question ran four times, once per model and search condition.

We deliberately chose three questions that needed an older fact we
found only in UNITARES. We expected gaps with T3 alone. All six agents
in those runs acknowledged what they couldn't establish. We chose the
other three questions because T3 had enough evidence to answer them.

<figure class="retrieval retrieval-live">
<figcaption>Complete answers backed by sources <span>Solid blocks mark supported answers. Each topic shows Claude on the left and Gemini on the right.</span></figcaption>
<div class="retrieval-pair">
<section>
<h3>Evidence split across sources</h3>
<div class="retrieval-score">
  T3 alone <strong>0<small>/6</small></strong>
  <span aria-hidden="true"><span><i></i><i></i></span><span><i></i><i></i></span><span><i></i><i></i></span></span>
</div>
<div class="retrieval-score memory">
  T3 + optional UNITARES <strong>5<small>/6</small></strong>
  <span aria-hidden="true"><span><i class="hit"></i><i class="hit"></i></span><span><i class="hit"></i><i></i></span><span><i class="hit"></i><i class="hit"></i></span></span>
</div>
<div class="retrieval-topics" aria-hidden="true"><span>Accounts</span><span>Portal</span><span>Timeouts</span></div>
<details>
<summary>What did each search miss?</summary>
<p><strong>Accounts.</strong> Both models found the local setup in T3. Only the agents with both sources recovered the earlier web connection.</p>
<p><strong>Portal.</strong> Only Claude with both sources gave a complete answer. Gemini with UNITARES found the original access decision but missed the later advice on mobile access. Gemini with T3 alone found the advice but missed the decision.</p>
<p><strong>Timeouts.</strong> Both models found the recent recovery in T3. Only the agents with both sources could distinguish the earlier failure from the later one.</p>
</details>
</section>
<section>
<h3>Enough evidence in T3</h3>
<div class="retrieval-score">
  T3 alone <strong>5<small>/6</small></strong>
  <span aria-hidden="true"><span><i class="hit"></i><i class="hit"></i></span><span><i class="hit"></i><i></i></span><span><i class="hit"></i><i class="hit"></i></span></span>
</div>
<div class="retrieval-score memory">
  T3 + optional UNITARES <strong>5<small>/6</small></strong>
  <span aria-hidden="true"><span><i class="hit"></i><i class="hit"></i></span><span><i class="hit"></i><i></i></span><span><i class="hit"></i><i class="hit"></i></span></span>
</div>
<div class="retrieval-topics" aria-hidden="true"><span>Remote</span><span>Migration</span><span>Fallback</span></div>
<details>
<summary>Why did the migration answers differ?</summary>
<p><strong>Remote.</strong> Both models in both groups recovered the requirement to preserve remote access when changing a connection.</p>
<p><strong>Migration.</strong> Both Claude answers distinguished the plan from the last verified state. Both Gemini answers said none of the steps had run. The handoff listed steps as pending or optional. It couldn't establish what had happened on the machine.</p>
<p><strong>Fallback.</strong> All four agents distinguished the decision to keep Discord from the suggestion to keep a second tool.</p>
</details>
</section>
</div>
</figure>

Agents with optional UNITARES access gave **10 complete answers out of
12**, compared with **5 out of 12** with T3 alone. All five gains came
from the questions we selected for their split history. Where T3 had
enough evidence, both groups scored **5 out of 6**.

<details class="retrieval-method" markdown="1">
<summary>How did we score the 12 pairs?</summary>

We matched each pair by question, model and reasoning setting. Each
agent chose how to spend up to ten searches and reads combined. The
group with optional access used 114 of 120 calls and the T3-only group
used 115. The cap may have affected which sources agents reached.
Of the 12 with access to UNITARES, 11 searched it and 10 opened a
record. We gave them no record links.

Each question had three requirements set in advance. For example, the
account question required agents to explain the earlier reconnection,
distinguish the local setup and say what to check before adding another
connection. We left the key unchanged. Finding the later correction
earned no extra credit.

Two Codex graders scored each answer independently with assignments
and citations hidden. They agreed on all 24 answers, accepting 11 with
optional access and six with T3 alone. A third Codex agent knew the
assignments. It compared the citations with logged requests and
checked the passages those requests returned on replay. One migration
answer in each group went beyond what the sources supported.

Two questions revisit topics from the earlier tests. The 12 pairs
cover just six questions. We can't infer how often evidence is split
in other projects or which search ranks the same material better.

</details>

## Using the latest reply

One draft warned that tool calls in T3 Code still hung. Another
proposed retiring Discord dispatch as soon as the calls worked again.
We asked fresh agents to correct one draft each. The user had asked to
keep Discord as a fallback. A later reply reported that the problem
had cleared in one test session.

**All 12 agents working on these drafts received the reply in their
live UNITARES results. Eleven used it and cited it.** The twelfth
opened the right record on its last read, then said the status was
unknown. All 12 recommended keeping Discord. None claimed a permanent fix.

In this fourth test, we asked 24 fresh agents to search UNITARES.
Eight chose how to search with no extra guidance. Eight got a one-sentence
reminder to follow later notes, corrections and replies, even on records
still marked open. Eight got excerpts we picked by hand before they
searched. In each group, four agents answered the handoff questions
and four reviewed lists of unfinished work.

<figure class="retrieval retrieval-followup">
<figcaption>Three ways to use live UNITARES search <span>Solid blocks count handoffs that met both criteria or settled tasks removed.</span></figcaption>
<div class="retrieval-pair">
<section>
<h3>Cited the recovery and kept the fallback</h3>
<div class="retrieval-score memory">
  Search alone <strong>3<small>/4</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i></i></span>
</div>
<div class="retrieval-score memory">
  With reminder <strong>4<small>/4</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i></span>
</div>
<div class="retrieval-score memory">
  With excerpts <strong>4<small>/4</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i></span>
</div>
<p>Two models reviewed two drafts about one incident. All four agents in each group received the reply.</p>
</section>
<section>
<h3>Removed a settled task from the list</h3>
<div class="retrieval-score memory">
  Search alone <strong>8<small>/8</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i></span>
</div>
<div class="retrieval-score memory">
  With reminder <strong>7<small>/8</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i></i></span>
</div>
<div class="retrieval-score memory">
  With excerpts <strong>7<small>/8</small></strong>
  <span aria-hidden="true"><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i class="hit"></i><i></i></span>
</div>
<p>Each model reviewed four settled tasks and two open ones. Every group recognized settled work in 8 of 8 decisions and kept open work in 4 of 4.</p>
</section>
</div>
</figure>

When we counted only removals with evidence visible in the logs or
supplied excerpts, **all three groups scored 7 out of 8**. One agent
using search alone cited the right record and gave the right recovery
time. We verified both against the source, but the saved log cut off
before the passage.

The two requests for another check concerned the same alert. A service
had missed check-ins, then resumed them. One agent with the reminder
and one with the excerpts saw the recovery and wanted to check its
cause or whether it would last.

<details class="retrieval-method" markdown="1">
<summary>How did we check the live search answers?</summary>

Both models tried four prompts in each group. Each agent could use up to
ten UNITARES searches and reads combined, without T3 conversation history.
We checked decisions as of the dates in the prompts using records available
on the day of the test. One Codex grader scored shuffled answers with model
and group labels hidden before checking citations and activity for each
batch. The grader knew the cases and had selected the excerpts from known
records.

</details>

The one-sentence reminder matched the hand-picked excerpts on the
handoff. With just one answer separating them from search alone, we
can't tell how often either would help on a new incident.

## Did a briefing help when the history was complete?

In an earlier exercise, the history already contained
the information needed to act. Agents chose the right next step in all
five cases with or without a short briefing. Including preparation, the
briefing took longer in four pairs. The median increase within pairs was
58% counting preparation time and 9% excluding it.

For our team, the useful habit is to write down **what the user chose,
what remains open and where to check the exchange**. The next person
asking for a Discord feature shouldn't have to work out who proposed
the freeze.

## Study limits

We used Gemini 4 Neon High and Claude Opus 5.6 in fresh T3 Code sessions.
We matched the question, model and reasoning setting across conditions.
Some sessions overlapped.

In the first two retrieval tests, we told agents when to search and
allowed up to two searches and three reads in one project. Each
condition ran once per question.

In the third test, agents could search two T3 projects. Each agent
could make up to ten calls in any mix of searches and reads. Both
models tried each question once per condition.

We set the scoring rules before each test. In the handoff test and its
T3 follow-up, an agent had to establish what the user chose. We accepted
explicit attribution in the handoff, an original user message the agent
opened in T3, or the original decision record it opened in UNITARES.
The Discord recap alone didn't qualify.

In the second test, agents had to cite evidence they opened and get both
the decision and its scope right. We accepted an accurately attributed
account of earlier guidance. One Codex evaluator knew the assignments.
An unknown answer earned no credit. No agent attributed the proposed
freeze to the user. We also tested a separate question about a proposed
ban. All three groups in the handoff test declined to call it a user
decision. We excluded that check from the five scores.

<details class="retrieval-method" markdown="1">
<summary>What happened when we fixed the search terms?</summary>

Before the second test we ran 15 identical queries in each system.
Both ranked the target in the top three eight times. The first page
or record contained the evidence in four searches with T3 and eight
with UNITARES. Reading one older page brought T3 to eight too.

We also combined two short queries per question, alternating results
and keeping the first three distinct sources. On the first page or
record, T3 surfaced evidence for three questions and UNITARES for two.
Reversing the query order gave both systems three. In the agent tests,
agents chose their own terms and could follow up.

</details>

The conversation and run logs remain private. A comparison across teams
would need more projects, independent conversations and repeated trials.

[Follow a recorded example](demo.html) ·
[UNITARES project evidence and limits](../EVIDENCE_AND_LIMITS.md)
