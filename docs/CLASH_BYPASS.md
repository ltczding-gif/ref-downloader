# Optional Clash / Mihomo Campus-Network Bypass Guide

> **Optional feature**: If you do **not** use Clash / Mihomo (or another local proxy alongside a campus network), you can skip this guide — `ref-downloader` works out of the box on standard home, lab, or VPN connections.  
> Conversely, if your organization **requires** an outbound corporate/institutional HTTP proxy to reach academic publishers, set `[network].bypass_clash_for_publishers = false` in `config.local.toml`.

`ref-downloader` is designed to work seamlessly on university / campus networks when Clash (e.g., **Clash Verge Rev**, **Mihomo**, **Clash Meta**) is running.

## Why Two Layers of Bypass Matter

1. **System / HTTP Proxy Mode (`127.0.0.1:7897`)**:
   - `ref-downloader` automatically bypasses system and environment proxies (`HTTP_PROXY`, `HTTPS_PROXY`, Windows WinINet) for all configured academic publisher domains and institutional SSO hosts (`[institution].auth_hosts`):
     - Python HTTP clients use `trust_env=False, proxy=None` for publisher URLs while keeping `[network].api_proxy` (`"auto"`, `"direct"`, or explicit proxy URL) for public metadata APIs (Crossref, OpenAlex, Unpaywall, Semantic Scholar, Europe PMC, DataCite).
     - Playwright / Edge / CloakBrowser launches pass `--proxy-bypass-list=<domain;*.domain;...>` (including both apex and wildcard forms) and sanitized `NO_PROXY`.

2. **TUN Mode (`Mihomo Meta Tunnel`)**:
   - When Clash TUN mode is active, the virtual network adapter intercepts **OS-level IP/DNS packets** even when an application sets `NO_PROXY` or `proxy=None`.
   - To ensure campus-network publisher traffic exits directly with your campus IP in TUN mode, import the ready-to-use rule snippet provided in this repository:
     `docs/clash/ref-downloader-academic-direct.yaml`.
   - `ref-downloader` **never** modifies your live Clash configuration files automatically.

---

## Option A: Import as a Mihomo / Clash Verge `rule-provider` (Recommended)

1. Copy `docs/clash/ref-downloader-academic-direct.yaml` into your Clash Verge profiles/rules directory (for example, `rules/ref-downloader-academic-direct.yaml`).
2. Add the provider and `RULE-SET` entry in your Clash Verge **Merge / Script** or profile YAML **above `MATCH`**:

```yaml
rule-providers:
  ref-downloader-academic-direct:
    type: file
    behavior: classical
    path: ./rules/ref-downloader-academic-direct.yaml

rules:
  - RULE-SET,ref-downloader-academic-direct,DIRECT
  # ... your existing rules ...
```

> **Tip**: If your Clash profile uses `behavior: domain` rule-sets, convert each `DOMAIN-SUFFIX,example.com` line to `+.example.com` or keep `behavior: classical` as shown above (supported by Mihomo / Clash Verge Rev).

---

## Option B: Paste Directly into `rules:`

In Clash Verge Rev, open your profile's **Rules** editor (or Append/Prepend Rules script) and prepend entries such as:

```yaml
rules:
  - DOMAIN-SUFFIX,doi.org,DIRECT
  - DOMAIN-SUFFIX,dx.doi.org,DIRECT
  - DOMAIN-SUFFIX,sciencedirect.com,DIRECT
  - DOMAIN-SUFFIX,sciencedirectassets.com,DIRECT
  - DOMAIN-SUFFIX,els-cdn.com,DIRECT
  - DOMAIN-SUFFIX,acs.org,DIRECT
  - DOMAIN-SUFFIX,wiley.com,DIRECT
  - DOMAIN-SUFFIX,rsc.org,DIRECT
  - DOMAIN-SUFFIX,springer.com,DIRECT
  - DOMAIN-SUFFIX,nature.com,DIRECT
  - DOMAIN-SUFFIX,iop.org,DIRECT
  - DOMAIN-SUFFIX,aip.org,DIRECT
  - DOMAIN-SUFFIX,ieee.org,DIRECT
  - DOMAIN-SUFFIX,aps.org,DIRECT
  - DOMAIN-SUFFIX,science.org,DIRECT
  # ... see docs/clash/ref-downloader-academic-direct.yaml for the full list ...
```

If your university uses a separate institutional SSO domain (e.g., `sso.your-uni.edu`), also add:
1. That hostname to `[institution].auth_hosts` in `config.local.toml` (auto-added to app-level bypass).
2. `DOMAIN-SUFFIX,your-uni.edu,DIRECT` to your Clash rules if TUN mode is enabled.

---

## Verifying Bypass Routing

Run the built-in diagnostics command:

```bash
refdl doctor
```

`refdl doctor` inspects:
- Active local proxy env vars / Windows WinINet proxy (`127.0.0.1:7897`, etc.)
- Active `Mihomo` TUN adapter presence on Windows
- Configured `[network]` bypass domain count (`publisher_bypass_domains` + `extra_bypass_domains` + `[institution].auth_hosts`)
- Direct publisher connectivity vs metadata API connectivity.
