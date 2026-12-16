---
name: Bug report
about: Something doesn't download or fails unexpectedly
title: "[BUG] "
labels: bug
---

## Environment

- OS: (e.g. Windows 11, macOS 15, Ubuntu 24.04)
- Browser: (Microsoft Edge version or Playwright Chromium)
- Python version: `python --version`
- Package version: `refdl --version`
- Offline diagnostics (`refdl doctor --offline`). Remove contact information, proxy credentials and local paths before posting.

```text
(paste `refdl doctor --offline` output here)
```

## What happened

Run command:

```bash
refdl run <DOI_OR_INPUT> ...
```

## Expected behavior

What did you expect to happen?

## Actual behavior

What happened instead? Paste the relevant console output.

## Reference details

- Parent DOI (if Mode A):
- Failing reference DOI / index:
- Publisher (per `download_report.csv`):
- Status from report (e.g. `manual_pending (institutional_login_required)`):

## Logs

Paste the LAST 30 lines of
`<project_dir>/runs/<timestamp>/events.jsonl` that mention the failing ref.
**Remove session tokens, signed URLs, email addresses, institutional URLs and personal paths** before posting.

```jsonl
(events.jsonl excerpt here)
```

## What you've already tried

- [ ] Verified the failing DOI resolves at `https://doi.org/<DOI>`
- [ ] Ran `refdl doctor --offline`
- [ ] If using `--use-default-edge-profile`, closed all Edge processes before retrying
- [ ] Checked `config.local.toml` for typos in `[institution]` or `[network]`
- [ ] Other: ___

## Additional context

Anything else that might help — institutional VPN / proxy status, recent publisher site changes, etc.
