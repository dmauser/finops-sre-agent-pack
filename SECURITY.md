# Security policy

This repository is a community project maintained under a personal GitHub account. It is not a
Microsoft product and is not covered by the Microsoft Security Response Center (MSRC).

## Reporting a vulnerability in this pack

**Do not report security vulnerabilities through public GitHub issues, discussions, or pull requests.**

Report them privately with GitHub's private vulnerability reporting:

1. Open the repository's [**Security** tab](https://github.com/dmauser/finops-sre-agent-pack/security).
2. Select **Report a vulnerability**.
3. Describe the issue, the affected file or skill, the version (`plugins/finops/plugin.json`), and
   the steps to reproduce it.

Use synthetic data in the report. Do not include credentials, tokens, subscription or tenant IDs,
billing exports, or live report output.

Examples of issues in scope:

- a way for a skill, prompt, or scheduled task to query or report on resources outside the agent's
  managed scope;
- a way for the pack to perform an Azure write, or for an installer to grant more than the
  documented roles;
- unescaped content, a Content Security Policy bypass, or a view-time network call in a rendered
  Live Report;
- an installer or deployment script that leaks a token or runs unintended commands.

## What to expect

This project is maintained on a best-effort basis, with no response-time guarantee. A confirmed
vulnerability is fixed in a new release, recorded under **Security** in
[CHANGELOG.md](CHANGELOG.md), and credited to the reporter unless they ask otherwise. Agents
installed with auto-update pick up the fix from `main`.

Only the latest release is supported.

## Vulnerabilities in Azure SRE Agent or Azure

Report issues in Azure SRE Agent itself, or in any other Microsoft product or service, to the
Microsoft Security Response Center at <https://msrc.microsoft.com/create-report>, not to this
repository.
