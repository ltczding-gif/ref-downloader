# Security Considerations

## Browser Profile Isolation (v0.5.0+)

By default, `ref-downloader` launches an **isolated, dedicated browser profile** rather than touching your daily-driver browser:

- **Windows**: `%LOCALAPPDATA%\ref-downloader\edge-profile`
- **macOS / Linux**: `~/.local/share/ref-downloader/edge-profile` (or `chromium-profile` when falling back to Playwright Chromium)
- **Optional CloakBrowser**: `~/.local/cloakbrowser/profiles/ref-downloader`

Your daily browser's cookies, saved passwords, extensions, and browsing history remain completely separate.

### Opt-in default profile or CDP attachment

You can optionally reuse an existing browser session via `--use-default-edge-profile`, `[browser].use_default_edge_profile = true`, or `--cdp-url http://127.0.0.1:9222`. If you opt in, keep in mind that the automated browser shares that profile's authenticated cookies and extensions — we recommend keeping the default isolated profile and signing into your institutional library portal inside it only.

When switching between Edge and optional CloakBrowser, the application can copy cookies between profiles. It skips domains listed in `[institution].auth_hosts` and their subdomains. The default list is empty. Add the domains that set your sign-in cookies, including any parent domains, or use one browser backend to keep sessions separate.

## Local GUI & Filesystem Boundaries

When running `refdl gui`:

- The FastAPI server binds to loopback (`127.0.0.1`) by default and serves a 100% offline SPA with bundled Alpine.js (zero external CDN requests).
- On Windows, the `pywebview` WebView2 host uses an isolated storage directory (`%LOCALAPPDATA%\ref-downloader\webview2`) separate from Edge.
- Keep the GUI on loopback. Its local API can change settings and start downloads without authentication.
- `/api/open-path` opens files in active, previewed or previously used project directories. Before a project is selected, the working directory is allowed. Only open files you trust.
- When reading Zotero (`[zotero].db_path`), `ref-downloader` copies `zotero.sqlite` (+ WAL/SHM) to a temporary directory and opens it in SQLite read-only URI mode (`?mode=ro`), never writing to your live Zotero database.

## Credentials & Personal Metadata in Config Files

`config.local.toml` (and `*.local.toml`) is in `.gitignore` from the start. **Do not commit it.**

- `crossref.mailto` identifies you in requests to services such as Crossref and Unpaywall.
- `zotero.db_path` / `zotero.base_attachment_path` reveal your local filesystem layout.
- `[institution]` patterns identify your employer or university SSO portal.
- `[user].verified_no_si_dois` reflects your personal reading list.

Browser profiles can retain login cookies. Keep profiles private and redact contact details, proxy credentials and local paths before sharing diagnostics or reports.

If you fork this repository and accidentally commit `config.local.toml`, remove it from git history and rotate any exposed session/auth details.

## Reporting a Vulnerability

Please **do not** file a public issue for an unpatched security vulnerability.

Open a private security advisory on GitHub (`Security` tab → `Report a vulnerability`), or contact the maintainer through GitHub. For non-critical hardening suggestions, regular issues or pull requests are welcome.

## What This Tool Does NOT Do

- It does **not** bypass paywalls or DRM.
- It does **not** modify your live Clash/Mihomo configuration or live Zotero database.
- It does **not** exfiltrate browsing history or make telemetry calls.
