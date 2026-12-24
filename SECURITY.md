# Reporting a security issue

If a problem could expose credentials, reveal alarm activity or allow
unintended control of a panel, **do not describe it in a public issue,
pull request or commit**.

Use [GitHub's private vulnerability reporting form](https://github.com/RenierM26/fsk_armme/security/advisories/new)
for this integration. You can also find it under **Security → Report a
vulnerability** in this repository.

In private, include the integration release or commit, Home Assistant Core
version, expected behavior and impact. Prefer a synthetic example. Never
send passwords, tokens, panel codes, serial numbers, device or session IDs,
raw diagnostics, logs, backups, screenshots of your installation or alarm
history. You do not need to operate a real alarm to report a problem.

For a problem in the Python client itself, follow the
[SDK security policy](https://github.com/RenierM26/pyfskelec/security/policy).
