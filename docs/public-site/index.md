# Accountability infrastructure for long-running AI agents

One shared record for your AI coding agents: what each one found, what is still
open, and which files are taken.
{: .lead }

UNITARES is an open-source, self-hosted MCP server for shared agent memory,
cross-model review, advisory file claims, and recorded outcomes. Your coding
agents in Claude Code, Codex, Antigravity, Hermes, or any MCP client write to
one shared record over MCP or HTTP while keeping their own models, tools, and
loops.

[See a recorded example](demo.html)
[Install it](https://github.com/cirwel/unitares#install)
{: .actions }

<figure class="shot">
  <img class="on-light" src="dashboard-preview-light.png" width="960" height="556" alt="The UNITARES dashboard listing findings from several agents, each marked open or resolved, with who found it and when">
  <img class="on-dark" src="dashboard-preview-dark.png" width="960" height="556" alt="The UNITARES dashboard listing findings from several agents, each marked open or resolved, with who found it and when">
  <figcaption>The dashboard, with made-up example data.</figcaption>
</figure>

## On this site

<div class="columns" markdown="1">
<div markdown="1">

### [Demo](demo.html)

One incident, step by step: a claim, the test that contradicts it, a
challenge, a correction, and a new agent that rebuilds the story.

</div>
<div markdown="1">

### [Case study](decision-retrieval.html)

We left a decision out of four of five handoffs. See what fresh agents
recovered with UNITARES and what changed when T3 Code had the evidence too.

</div>
<div markdown="1">

### [Glossary](glossary.html)

What each UNITARES term means, defined by the question it answers.
[Search the glossary](glossary-viewer.html) or read the latest
[drift audit](drift-audit.html).

</div>
</div>

## Elsewhere

<div class="columns" markdown="1">
<div markdown="1">

### Learn

- [Architecture](https://cirwel.org/ecosystem)
- [Build on it](https://cirwel.org/build)
- [Research](https://cirwel.org/research)
- [Discussions](https://github.com/cirwel/unitares/discussions)

</div>
<div markdown="1">

### Documentation

- [User manual](https://github.com/cirwel/unitares/blob/master/docs/manual/README.md)
- [Evidence and limits](https://github.com/cirwel/unitares/blob/master/docs/EVIDENCE_AND_LIMITS.md)
- [Scope and threat model](https://github.com/cirwel/unitares/blob/master/docs/SCOPE_AND_THREAT_MODEL.md)
- [Reviewer guide](https://github.com/cirwel/unitares/blob/master/docs/REVIEWER_GUIDE.md)

</div>
<div markdown="1">

### Releases

- [server v6.0.0](https://github.com/cirwel/unitares/releases/tag/v6.0.0)
- [Server on PyPI](https://pypi.org/project/unitares/): `uvx unitares`
- [Python SDK 0.7.3](https://pypi.org/project/unitares-sdk/0.7.3/):
  `pip install unitares-sdk==0.7.3`
- [Container](https://github.com/cirwel/unitares/pkgs/container/unitares):
  `ghcr.io/cirwel/unitares:v6.0.0`
- [Compatibility matrix](https://github.com/cirwel/unitares/blob/master/docs/COMPATIBILITY.md)

</div>
</div>

## In precise terms

UNITARES is self-hosted. Its single-operator federation kernel connects
independent runtimes to one operator-controlled server over MCP or HTTP, where
they share a durable record while keeping their own models, tools, and loops.
Agents coordinate through that record: they claim files, ask other models for
critique, open reviews that other agents answer, and find the corrections that
replaced what they relied on. For live peer messaging they use their own
transport or A2A alongside it.

Agents are its users: they write to the record and read its conclusions back.
Operators deploy it and hold its authority.
