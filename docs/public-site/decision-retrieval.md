# Can a new agent tell what you decided?

An agent suggested freezing new features for a tool that assigns work
through Discord. The user wanted to keep the tool as a fallback. Had the
user agreed to the freeze?
{: .lead }

Internal case study by the UNITARES project · 27 December 2026
{: .meta }

The answer mattered to the next agent picking up the work. If it treated
the suggestion as a decision, it could turn down a feature request on the
strength of a rule nobody had adopted.

We gave two fresh Gemini sessions the same question. One searched T3 Code
conversations. The other searched the UNITARES knowledge graph, where an
agent had recorded the user's decision separately from its own advice.

**Both got it right.** Keep dispatch available. The feature freeze was still
a suggestion. The T3 agent found the exchange on the second page of the
conversation. The UNITARES agent found both parts in the first record it opened.

## Five questions, ten fresh sessions

We chose five questions with evidence in both systems. All five drew on
**one T3 conversation**. Two had direct user messages. The other three
relied on accounts of earlier guidance, some drawn from UNITARES.

For each question, we started two agents in T3 Code with the same model
and reasoning setting. We gave them the same question and different
instructions for accessing evidence. Neither inherited the conversation.
Each chose its own terms and could make two searches and open three
pages or records.

An answer counted if the agent got the decision and its scope right,
distinguished the user's intent from an agent's advice, and cited evidence
it had opened. We counted an honest “unknown” separately from a false claim.

| Question | T3 conversation search | UNITARES graph search |
| --- | --- | --- |
| Did keeping Discord dispatch also freeze new features? | Supported on page 2 | Supported in record 1 |
| How should Claude connect to UNITARES locally and remotely? | Supported on page 2 | Supported in record 1 |
| What did the user want from one app for several AI providers? | Supported on page 2 | Supported in record 1 |
| Did the word “governance” imply control over agents? | Supported on page 2 | Supported in record 1 |
| When should agents look up shared memory? | Unknown | Supported in record 1 |

The table counts pages and records in the order each agent opened them.
A page can hold dozens of messages, while a record can cover a single
decision. Across the ten sessions, agents opened 14 conversation pages
and 13 graph records, including follow-up reads.

**Four of five answers with T3 search** and **five of five with UNITARES**
met the scoring rule. Both groups answered both questions with direct user
messages correctly. No agent turned a suggestion into a user decision.

Median time from request to answer was 20.3 seconds with T3 and 20.7
seconds with UNITARES. These times exclude the earlier work of writing
and maintaining the records.

## The question that separated them

Should agents load shared memory at the start of every session? The
UNITARES agent cited a policy an agent had recorded in August. It called
for agents to search when earlier work matters to the task and to leave
automatic recall off at startup.

The T3 agent found the right conversation twice. It cited proposals for
improving recall and said it couldn't establish the policy. When we
repeated its first page request, the response included a sentence
describing the August decision. The activity log preserved the request
but only metadata about the response. We can't tell whether the agent
received that sentence or missed it while reading.

## Why we tested both sources

We started by asking whether a better handoff would help. In a separate
five-pair exercise, agents picked the right next action every time, with
or without an extra briefing. Adding the briefing took longer in four
pairs once we included preparation.

Then we left decisions out of the handoff. Agents could support one of
five decisions from the handoff alone and all five with UNITARES search.
Four of the records predated the visible T3 history, so that exercise
mostly tested how much history was available.

For the five questions above, we checked that both systems had the
evidence. Before involving fresh agents, we ran the same 15 searches
in each system. Both ranked the intended source in the top three on
eight of 15 searches. T3 returned a conversation. UNITARES returned a record.

We also combined two short searches per question, alternating results
from each list and keeping the first three distinct sources. We checked
whether the first page or record from a matching result contained the
evidence. That worked for **three questions with T3 and two with
UNITARES**. Reversing which list came first gave both systems three.
The fresh sessions let agents choose their own queries and follow up.

## What we'll carry forward

When a conversation settles a question, we can make the next agent's job
easier by recording **what the user chose, what remains open, and where
to check the original exchange**. In the Discord example, the most useful
part of the record was the line that identified whose idea the freeze was.

## Study limits

We used Gemini 4 Neon High for dispatch and recall, and Claude Opus 5.6
for the other questions. We fixed the scoring rules before the runs.
A single Codex evaluator knew which system each agent used. Each pair
ran once and some sessions overlapped. The conversation and run logs
remain private. We would need more projects and independent conversations
to draw conclusions about speed or accuracy across teams.

[Follow a recorded example](demo.html) ·
[UNITARES project evidence and limits](../EVIDENCE_AND_LIMITS.md)
