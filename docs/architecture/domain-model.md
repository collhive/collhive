# Domain model: users, security profiles, MCP servers, skills, personas, automations

This page is the as-built domain model, decided on 2026-09-23. Start with the diagram; every
section after it walks one part of the diagram and says which links are
enforced by the schema, which govern routing and access at runtime, and
which are display-only.

## The diagram

```mermaid
flowchart TB
    subgraph identity [Identity and access]
        U[User<br/>role: admin or user]
        SP[Security profile<br/>server + tool allow / deny lists + chat policy]
        U -- "has at most one" --> SP
    end

    subgraph tools [Tools]
        M[MCP server]
        MT[MCP tool<br/>one entry of a server's manifest]
        T[Per-user credential<br/>OAuth token or per-user key<br/>at most one per user per server]
        S[Skill<br/>instructions, invoked by the employee<br/>+ optional model override]
        M -- "publishes" --> MT
        S -- "declares zero or more" --> MT
        U -- "owns" --> T
        T -- "authenticates to" --> M
    end

    subgraph personas [Personas]
        P[Persona<br/>model, prompt, name, icon, enabled]
        U -- "is connected to (0..N)" --> P
        U -. "may own (personal skill)" .-> S
        S -. "personal: lives on (home persona)" .-> P
        P -- "offers" --> S
        P -- "attaches: all tools or a subset" --> M
    end

    subgraph automations [Automations]
        B[Block<br/>kinds: trigger, action, delivery, condition, for_each]
        A[Automation blueprint]
        I[Instance<br/>one per blueprint per user]
        RUN[Run]
        B -- "ai_step may pin a" --> S
        A -- "steps use" --> B
        P -- "offers (admin blueprints)" --> A
        U -- "may own (private blueprint)" --> A
        I -- "enables" --> A
        U -- "owns and runs as" --> I
        I -- "executes" --> RUN
    end

    subgraph conversations [Conversations]
        C[Conversation]
        U -- "owns" --> C
        C -. "selects, in order" .-> P
        I -- "traces into (monitoring)" --> C
        RUN -- "delivers into" --> C
    end

    SP -- "allows / denies" --> M
    SP -- "allows / denies (by name)" --> MT
```

How to read it:

- A **solid arrow** is a link the backend relies on to grant or to run: a
  foreign key that access, routing or dispatch reads, or a runtime rule.
- A **dotted arrow** narrows, selects, or marks an owner. It may be a
  foreign key, but it never opens access on its own. (Owning a private
  blueprint is drawn solid: for a private blueprint, ownership is the
  access path.)
- "Persona attaches MCP server" (dispatched on) is the main tool path: a turn goes to a persona, whose run works
  with the tools it attaches.
- There are no skill groups and no grant tables. What a user can reach is
  the tools their personas attach, the skills and admin blueprints their
  personas offer, plus the private blueprints they own. The two arrows out
  of **Security profile** narrow the servers and tools those calls reach;
  there is no arrow to Skill or Persona — a profile never denies either as
  such.

Two arrows carry more weight than they look:

- "User is connected to Persona" is the access model. A user with no
  persona has nothing to talk to. A persona that attaches nothing and
  offers no skills still talks: its own run answers in one call with no
  tools.
- "Skill declares MCP tool" binds a skill to the tools it brings when
  invoked. A skill has no other link to a server, no group, and no
  reference back to a persona.

## Identity and access: User, Security profile

A **user** is one row per person, identified by email, created either by
OpenID Connect sign-in or as a local, password-based account. Every user has
a **role**, and the role is a fixed enum with two values:

| Role | Reaches |
| --- | --- |
| `admin` | the admin portal and its APIs, plus everything a `user` reaches |
| `user` | the employee chat surfaces only |

The role decides which surfaces open. It grants no skills, no personas, and
no tools. There is no roles table, no per-role grant, and no persona grant.
An admin can be given a profile like anyone else: it narrows the admin's
own chat, tool calls and automations, never the admin portal.

What a user can *use* comes from two things:

1. The **personas** the user is connected to (next sections). Their
   attached tools, skills and automations are the user's reachable set.
2. The user's **security profile**, at most one per user. A profile holds
   allow and deny lists over two kinds of target, plus a chat policy:
   - MCP servers, by server;
   - MCP tools, by (server, tool name).

   A profile has no skill list (decided 2026-09-24, after an earlier
   version had shipped one): what a user reaches at the skill level is exactly what
   their personas offer, and the profile narrows only the tools their
   calls reach. A deny always wins. An allow list turns its kind into a
   whitelist: anything not listed is denied. For servers the whitelist mode
   is an explicit switch on the profile ("allow only listed"): adding the
   first server allow entry turns it on, it cannot be turned off while
   allow entries remain, and a list emptied because its last allowed server
   was deleted denies every server instead of lifting the restriction. Tool
   allow lists apply per server. A profile
   only ever narrows. A user with no profile is not narrowed at all: every
   tool their personas attach, and every tool an invoked skill declares,
   is available to them. There is no
   workspace default profile.

   The chat policy: when the workspace chat policy is switched on, a
   profile may override it for its users (its own whitelist, blacklist and
   refusal message, or an exemption). With the workspace switch off, no
   chat policy applies to anyone. The per-role chat policy this superseded
   was removed with the roles.

   Lists name tools by server and tool name, and manifests move. An allow
   list is strict: a tool that is new or renamed after a refresh is denied
   until an admin adds it, and the profile page flags an allow entry whose
   tool is no longer in the manifest (it allows nothing). A deny entry
   whose tool was removed or renamed is still applied by name, so a tool
   that comes back is denied again; it is flagged as a warning on the
   profile page and on the users list, since the profile may now be weaker
   than intended. Denying a whole server is the rename-safe choice, and a
   profile may combine allow lists for some servers with deny entries
   elsewhere.

The runtime check is one access gate, applied before every tool call: the persona whose run makes the call must be one of the user's
connected, enabled personas; that persona must attach the tool, or the
employee must have invoked a skill that persona offers, enabled, that
declares the tool; and the tool must be on a server and a tool the profile
does not deny. A tool the profile denies, or that the user's own
credential cannot see on a per-user server, is never offered to the model.
A call that is refused anyway at the per-call check never reaches the
server and is never returned to the model as text: it ends the turn with
an error to the user. A skill some of whose tools are denied stays listed
and invocable, marked restricted, and runs with the rest. If none of its
tools can be offered this turn (each is denied by the profile or sits on a
disabled server) it still stays listed and invocable, and runs tool-less,
like a skill that declares none (see Tools): one model call with no tools,
told that the task's usual tools are unavailable and to say so, rather than
answer from memory, if the request needs them.

Each call is checked in this order: the turn's tool budget (five calls per
turn, shared with a consulted persona's run), then the access gate, then, in
automations, the read-only ceiling, then — for a skill's own tool — that the
tool is still one the skill declares and, for a personal skill, that a
shared skill the user reaches still declares it. The server must also still be enabled. Every
check re-reads its state on that call.

The **users list** in the admin portal shows a warning on any user whose
profile carries a deny entry that no longer resolves, or an "allow only
listed" server list that has emptied, so an admin sees the problem where
it is created rather than when the call fails.

Users and their persona connections and profile are edited under **Users**;
profiles under **Security profiles**.

## Tools: MCP server, MCP tool, Skill, Credential

An **MCP server** is an external, local, or API-wrapper tool provider. A
native server's capability manifest is refreshed by CollHive in the
background; a local server's manifest is declared by the admin; an API
wrapper's manifest is its imported operations. Each entry of the manifest
is an **MCP tool**, the smallest thing a security profile can name.

A **skill** is a procedure the employee invokes (the chat composer's `/`
picker, for one turn) or an automation pins; it is never routed to. It has:

- **instructions**: free text telling the agent what to do when the skill is
  invoked. Task-only: tone, self-introduction and house rules belong to the
  persona's prompt, not here;
- a **description**: what the employee reads in the `/` picker, and what
  the model reads as its tools' description;
- **zero or more MCP tools**, possibly on different servers — tools of its
  own, which may be ones the persona does not attach: invoked, it runs with
  the persona's tools plus these; a skill with no tools is a
  pure-instruction skill that only talks: invoked, it answers from its
  instructions in one model call with no tools;
- an `enabled` flag and an optional model override, else the persona's
  model is used.

A shared skill has no group, no owner, and no reference to a persona. The
same skill can be offered by many personas. An employee's self-serve
**personal skill**, created from the chat app's Workforce panel, is the
exception. It has an owner and exactly one **home persona**, the persona it
was taught on, and it is never one of that persona's (shared) offers (next
section).

The **credential** arrows are identity proxying. For an OAuth
server each user holds their own token per server; for a static-key MCP
server the key is shared (stored on the server) or per user (each user
enters their own, and is asked for it on first use); a local server carries
no credential. No link grants a server to a user: a server is reached only
through the declared tools of a skill one of the user's personas offers. On
each call, what gates it is that persona offer, the profile's server and
tool lists, and the user's own credential where the server needs one.

Deleting a server is refused while any shared skill still uses one of its
tools. Personal skills never block it: a personal skill loses its tools on
that server and survives, tool-less if that server was its only source of
tools, still on its home persona.

Skills are edited under **Automations → Skills**; servers under **MCP
Servers**.

## Personas: Persona, and what it offers

A **persona** is the thing a user talks to. It has a name (unique across
all personas, ignoring case and surrounding whitespace — see below), a
description, an icon, a required model, an optional backup model, an
`enabled` flag, and a short **prompt**: tone, how it introduces itself,
house rules. The prompt frames the persona's own run — every turn's answer —
and an invoked skill's instructions follow it, never repeat it.
There is no group behind a persona any more.

A persona has its own `enabled` flag: a disabled persona drops out of
every picker, selection and access check until re-enabled.

Every persona is authored by an admin and connected to users. (Private "My skills" personas, one per employee, for their
self-serve skills, existed once and were retired on 2026-10-19.) Persona names are
unique across all personas.

A **personal skill** belongs to one employee and lives on the persona it
was taught on, its home persona. It is listed under that persona and offered
in the `/` picker whenever that persona is in the conversation's selection,
marked "🔒 only you". Only its owner reaches it, and only while they reach
the home persona. If they are disconnected from it, or it is disabled, the
skill goes dormant: it is kept, but neither listed nor invocable, and it
returns unchanged when they reach the persona again. Privacy comes from the
owner term in the access predicate, and from the personal skill never being
one of the persona's shared offers. Other users connected to the same
persona never see it, and admins see nothing of it: no listing, no count,
no read-only view.

A personal skill may declare only tools its home persona attaches, minus
any tool the employee's profile denies. This
is checked when the skill is saved and again on every call, so a personal
skill never widens what its owner can do. A personal skill has no
instructions field: what the employee wrote as "what it should do" is its
description. Like any skill's description it is what the `/` picker shows
and, when the skill has tools, their tool description; it never enters the system prompt of the skill's
own run. When such a skill runs without tools, that text is placed in the
user turn as a delimited note and, when a chat policy applies to the user,
screened together with the message before any model call; a blocked note
ends the turn with the policy's refusal. The description (and the name) is
also screened by the employee's chat policy when the skill is saved, and a
blocked save is refused with the policy's message; wherever a model reads
it (its tool descriptions) it is framed as employee-written, not an
instruction. An
employee can steer their own skill but never author the run's system
prompt.

Deleting the owner deletes their personal skills. A user can be deleted
only if they have no audit history, no admin actions and no stored
credential; otherwise the admin deactivates them, which keeps their
personal skills. Deleting a persona also deletes the personal skills taught
on it. The owner's own automation may pin a personal skill; that step runs
as the home persona and is refused, naming the persona, while the skill is
dormant. No product path lets an employee pin one yet, and admin blueprints
never can.

Two solid arrows define what it offers:

- **offers Skill**: the skills an employee may invoke in a conversation
  with this persona. Many-to-many; a skill can be offered by several
  personas.
- **offers Automation**: the admin blueprints its connected users may see
  and enable. A user can see and enable a published blueprint only when a
  persona they are connected to, and that is enabled, offers it. An instance they already hold stays listed after
  that persona is gone, marked "none of your personas offers this
  automation", and stops at its next run until the owner, connected again,
  resumes it.
  This link also picks the persona each of the blueprint's AI steps runs
  as (every blueprint) — the first, in the
  owner's picker order, that offers the blueprint — so every persona
  offering it must offer each of its steps' skills.

Both links govern. Connecting a user to a persona is what gives that user
the persona's skills and automations, subject to the security profile.

A third link governs the persona's own tools (decided
2026-10-02): **attaches MCP server**. A persona attaches a server either whole — every tool the
server's manifest publishes, now and later, so a tool the server adds is
attached without admin action — or as a chosen list of tools, which is
strict: a name that leaves the manifest is simply not offered. An empty
list is never stored; the admin detaches instead. A disabled server may
stay attached and reaches nothing until it is enabled again. When this shipped, every existing persona was given,
per server, exactly the tools its offered skills declared, as explicit
lists.

The access rule reads: a user may call a tool in a turn when the
connected, enabled persona running the turn attaches it, or when the
employee invoked a skill that persona offers and that enabled skill
declares it, and their profile denies neither the server nor the tool. A
per-user server attached whole expands through the shared manifest; the
user's own view of the server narrows it.

Personas are edited under **Personas**, including the attach-skills,
servers-and-tools and attach-automations panels; users are connected to personas from the user's
own page.

## Conversations: the "selects, in order" link

Every conversation belongs to one user, and every access decision inside
it is made as that user. When an employee starts a conversation they select
one or more of *their* personas; the selection is written on the first
frame and read back on every later turn. Each turn goes to ONE of them
:

| Selected | What happens |
| --- | --- |
| one persona | That persona answers. No Supervisor call is made. |
| several | The Supervisor picks one by their descriptions, or asks which. |
| a skill invoked | The first selected persona offering it answers with the skill, for that turn. No Supervisor call is made. |

The persona's own run writes the answer, under the persona's model (an
invoked skill's override when it has one) and framed by its prompt; the
Supervisor's model only picks.

There is no "automatic" mode across all personas: a user who has one
persona simply always talks to it. In chat, a run with tools may consult
one other persona of the conversation's selection once per turn (a
tool-less run cannot consult, though a tool-less persona can be consulted).
The consulted persona's own run answers, as the same user, through the same
per-call checks, and shares the turn's tool budget. Automations never
consult.

If a selected persona is later disconnected from the user or disabled, it
drops out of the set. A conversation whose every persona is gone, or a
chat-delivery thread that never had one (none of the owner's connected
personas offers the automation), cannot take a new message until the user
picks a new selection for it among their connected personas, by the same
rule as starting a conversation, or starts a new conversation. The new selection replaces the old one; earlier turns
keep the persona and skill they ran under. While any selected persona is
still usable the selection stays fixed.

## Automations: Block, Blueprint, Instance, Run

An **automation block** is a reusable step type with a
closed kind and subtype set. An `ai_step` either pins a **source skill**
(that link is restricting: the skill cannot be deleted while a block points
at it) or is a free prompt (a run of the step's persona, or — with the
persona switch off, below — one model call on the Supervisor model with no
tools at all). An **automation blueprint** is a graph of steps; it either
has no owner (admin-authored, published or draft) or is private to one
user. Admin blueprints are what personas offer, and the offer governs, the
same way "offers Skill" does: a user's blueprint list holds the published
blueprints a persona they are connected to offers, plus any blueprint they
already hold an instance of, even one no persona offers them any more or
that was unpublished; private blueprints need no persona.

A user *enables* a blueprint a connected persona offers, which creates an
**instance** unique per blueprint and user, with per-step overlays and,
per instance, its webhook secrets. Enabling, re-enabling and resuming all
check the same two things up front: that a connected persona offers the
blueprint, and that every pinned skill is reachable by the owner through
one of their personas. The first refusal says only that none of the user's
personas offers the automation; the second never names the skill, and
names the shared persona that offers it when there is one. The profile does not
block enabling: it applies to each tool call inside a run. When the owner
loses the offering persona, the next run is refused and the instance goes
into an error state with a message saying why; reconnecting and resuming
makes it run again.

Each execution is a **run** on the instance. Runs are dispatched **as the
owner**: no service-account path, so an automation never reaches a
capability its owner could not reach in chat, and it may reach less. A
pinned skill step checks that the skill is enabled and reachable, then runs
as a persona invoking that one skill — the persona's attached tools plus
the skill's — under a read-only ceiling. The ceiling reads
each tool's mutating override, or infers it live from the server; anything
not read-only is blocked. A pinned skill with no tools runs as one
tools-free model call (it can never write, so the ceiling is met) and its
answer is delivered as is. A pinned skill that has tools but none that can
be offered this run — every one denied by the owner's profile or on a
disabled server — also runs tool-less rather than failing, and its output
is delivered marked as not grounded in a tool result.

Every AI step runs as a persona (the only run shape, a declared breaking change). For an admin blueprint it is the
persona through which the owner reaches the blueprint — that persona must
offer every pinned skill, or the run is refused before any step; for an
employee's own automation it is, per step, the first of the owner's
personas offering the step's skill (a free prompt: their first persona).
A pinned skill step is that persona invoking the skill (its attached tools
plus the skill's, under the same ceiling), a free prompt is a turn of that
persona, and the persona's own model writes the output. The owner is that
persona's connected user, so the step reaches no more than they could in
chat. The admin blueprint list marks a blueprint "Needs attention" when a
persona it is attached to does not offer one of its steps' skills, naming
the persona, the step and the skill.

Output goes to two places: every run traces into the instance's monitoring
conversation, and a chat delivery step posts into a user-facing
conversation, fresh per run or reused per delivery step. A new
chat-delivery thread is pinned to the first of the owner's connected
personas that offers the blueprint, in the order the owner's persona
picker lists them; when none does it is left unpinned, and takes no reply
until the owner picks a persona in it. The monitoring conversation
has no persona selection and is read only: the owner can read it but not
reply. Webhook delivery posts outbound; it writes no delivery conversation, and a failed post is
noted in the monitoring conversation.

Blocks and blueprints are edited under **Automations**; instances and runs
belong to the employee surfaces and the run log.

## Rules of thumb

- A person is one user with a fixed role, admin or user, and at most one
  security profile.
- What a user can reach is what their personas offer (skills, their own
  personal skills on their home personas, and admin blueprints) plus their
  own private blueprints; their profile then narrows
  the MCP servers and tools those skills call. Nothing else grants.
- Tools come from MCP servers, attached to personas; a turn goes to a
  persona, which works with them. A skill is instructions plus zero or more
  tools from any servers, invoked by the employee for one turn. Personas
  offer skills; nothing sits between them.
- One access gate guards every tool call: the connected persona attaches
  the tool (or the invoked skill it offers declares it), and the profile
  denies neither the server nor the tool. The same per-call check also
  enforces the turn's tool budget, the automation ceiling and a skill's
  declared tool set.
- Every outbound call carries the acting user's own credential where the
  server has one. Automations act as their owner.

## Decisions taken (2026-09-23)

The open questions the first draft listed were settled by the maintainer; the sections above already reflect them. For the record:

1. **Personal skills**: no owner on skills; an employee's self-serve skills
   live in a private persona connected only to them. *Superseded
   (decision 2026-10-19): a personal skill has an owner and a home persona,
   the persona it was taught on, and private personas are gone.*
2. **Persona prompt**: the persona carries a short prompt layered under the
   skill; skill instructions are task-only.
3. **No profile**: full access to every MCP server and tool, plus everything
   the personas offer; a profile only narrows; no workspace default profile.
4. **Manifest drift**: allow lists are strict (new or renamed tools denied
   until added); unresolvable deny entries are flagged on the profile page
   and the users list; deny a whole server to be rename-safe.
5. **Migration**: every existing role that is neither the admin role nor a
   plain employee role becomes `user`; the migration prints the affected
   accounts. Groups become personas; a role's group grants become persona
   connections for its users; per-role chat policies become one profile per
   role. *As shipped:* the change was later declared breaking
   with no backfill owed (maintainer, 2026-09-23), so migration `0107` does the
   role fold and its printout only — role grants and per-role chat policies
   are dropped, not converted into connections or profiles.

Later decisions, :

6. **Profiles restrict servers and tools only** (2026-09-24): a security
   profile holds MCP server and MCP tool lists plus the chat policy; the
   skill-level lists an earlier version shipped were removed (migration `0109`). A skill's
   access never depends on the profile except through its tools.
7. **The code matches the model** (2026-09-28, after the independent
   rebuild and gap check): personas govern automations (shipped) and
   skills may have zero tools (shipped); a personal skill's description
   never enters the skill run's system prompt (an invariant, upheld).
