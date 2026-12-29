# Security policy

CollHive sits between employees, models and company tools, so we treat security reports as the highest priority.

## Reporting a vulnerability

**Do not open a public issue.** Report it privately through GitHub: the repository's **Security** tab → **Report a vulnerability**. Only the maintainers can see the report.

Please include:

- what an attacker can do, and what they need first (an employee account, an admin account, network access to the backend, none);
- the steps to reproduce it, or a proof of concept;
- the CollHive version (Admin → Overview) and how it is deployed (the shipped compose file, your own ingress, an external Postgres).

We will acknowledge the report, work on the fix in a private advisory, and credit you when the fix is published unless you prefer otherwise. Please give us the chance to release a fix before you disclose it.

## Supported versions

Fixes go into the latest release. Upgrade with `./collhive.sh update` (an install that predates `collhive.sh` first downloads it from the release page and checks it against `SHA256SUMS`; see [DEPLOYMENT.md](DEPLOYMENT.md)).

## What counts

In scope: anything that breaks one of the guarantees in [CLAUDE.md § Security Invariants](CLAUDE.md#security-invariants), for example:

- a user calling a tool their personas and security profile do not allow;
- one user's OAuth token, credentials or messages reaching another user;
- a way to change or delete audit rows;
- the Studio Assistant running a mutating tool without the admin's confirmation;
- a sandbox, service or environment reaching the host or another tenant's data.

Out of scope: a problem that needs an admin to configure something unsafe on purpose, a self-hosted deployment's own infrastructure (its proxy, its TLS, its host), and the behaviour of a third-party model or MCP server.
