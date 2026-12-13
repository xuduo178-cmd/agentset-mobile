# Security policy

## Reporting a vulnerability

Please report security issues privately. Use GitHub's **Report a vulnerability**
feature on this repository (the **Security** tab, then **Advisories**, then
**Report a vulnerability**) rather than opening a public issue.

If private reporting is not available, open a minimal public issue asking for a
private channel, and do not include exploit details in that issue.

Include the affected version or commit, a description of the issue, the impact,
and steps to reproduce it. Reports are acknowledged as soon as possible, and a
fix and disclosure timeline are coordinated with the reporter.

## Scope

This project runs coding agents on a single owner's host and exposes a private
phone API. Security-relevant areas include device pairing and session handling,
the worker containment boundary, repository and artifact handling, and the
private HTTPS entry point described in the documentation.
