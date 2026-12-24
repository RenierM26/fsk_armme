# Reporting a security issue

If a problem could expose credentials, reveal alarm activity or allow
unintended control of a panel, **do not describe it in a public issue,
pull request or commit**.

Check the [Security tab](https://github.com/RenierM26/fsk_armme/security)
for **Report a vulnerability**. If that option is unavailable, ask the
maintainer for a private contact using a [blank issue](https://github.com/RenierM26/fsk_armme/issues/new).
Use a neutral title such as “Request for private contact” and include no
details or attachments. Wait for a private channel before sharing the report.

In private, include the integration release or commit, Home Assistant Core
version, expected behavior and impact. Prefer a synthetic example. Never
send passwords, tokens, panel codes, serial numbers, device or session IDs,
raw diagnostics, logs, backups, screenshots of your installation or alarm
history. You do not need to operate a real alarm to report a problem.

For a problem in the Python client itself, follow the
[SDK security policy](https://github.com/RenierM26/pyfskelec/security/policy).
