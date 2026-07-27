# Security

## This is an unofficial tool

Substack has **no official/public API**. This project works by reverse-engineering
the private endpoints the Substack web app uses, authenticated with your browser
session cookie. Consequences you accept by using it:

- **It can break at any time.** Endpoints are undocumented and change without notice.
- **It may conflict with Substack's Terms of Service.** You are responsible for how
  you use it. Respect rate limits (this client throttles to ~1 request/second).
- **No warranty.** Provided "as is" (see [LICENSE](LICENSE)).

## Your session cookie is a bearer secret

Authentication is a session cookie — `substack.sid` on `substack.com`, and
`connect.sid` on a custom domain. **Anyone who has it can act as you**, and it stays
valid for months even with MFA enabled. Treat it exactly like a password:

- **Never commit it.** It belongs only in a local `.env`, which is gitignored.
  Never paste it into code, config, issues, or screenshots.
- **Never share it** or send it to any third party. This tool only ever sends it to
  `substack.com` and your own publication host.
- **Rotate it if exposed.** Sign out / sign back in on Substack to invalidate the old
  session, then re-extract the cookie.
- Consider a **dedicated account with limited permissions** for automation.

If you accidentally commit a cookie, rotate it immediately — assume anything pushed
to a public repo is permanently compromised, even after deletion.

## What this tool does not do

- It does not store or transmit your cookie anywhere except Substack's own hosts.
- It does not collect telemetry.
- Generated analytics (`health-checks/`) contain real account data and are gitignored
  so they are never published.

## Reporting a vulnerability

Please report security issues privately via GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
(the **Security** tab → *Report a vulnerability*) rather than opening a public issue.
