# Can a new agent tell what you decided?

We left a key decision out of four of five handoffs. Fresh agents
recovered all four by searching UNITARES. What changed when the answers
were also in the conversation history?
{: .lead }

Internal case study by the UNITARES project · 27 December 2026
{: .meta }

<figure class="retrieval">
<figcaption>Decisions backed by evidence <span>Solid blocks mark supported answers, in the order listed below.</span></figcaption>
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
<p>With T3 search, agents supported <strong>1/5</strong> from the handoff or original messages. Counting a secondhand recap would give them <strong>2/5</strong>.</p>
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

Consider the one question we asked in both tests. The user had a tool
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

We ran the retrieval tests inside one project. Each comparison used fresh T3 Code
sessions with the same question, model and reasoning setting per pair.
We used Gemini 4 Neon High and Claude Opus 5.6. We told agents when to
search and allowed up to two searches and three reads. Each condition
ran once per question. Some sessions overlapped.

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
