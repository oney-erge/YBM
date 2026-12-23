# Threat Model

YBM is a **single-operator, local** agent-control system. The supported deployment is one trusted
operator, loopback-bound services, and an OS account that protects local config and runtime data.
Internet exposure, untrusted local users, and multi-tenancy are out of scope.

This describes what's implemented. It is not a claim that model output or external content can be
made trustworthy.

## Trust boundary

The operator and local configuration are trusted. Everything crossing the dashed line is
**untrusted data, even when it looks like an instruction.**

```mermaid
flowchart TB
    subgraph trusted["Trusted"]
        OP["Operator - you"]
        CFG["config.yaml · .env · policy"]
    end
    subgraph enforce["Deterministic enforcement"]
        POL["Capability policy<br/>risk ceilings · scopes · allowlists"]
        APR["Approvals<br/>exact · expiring · one-shot"]
    end
    subgraph untrusted["Untrusted input"]
        LLM["LLM responses"]
        WEB["Web pages · HTTP · MCP results"]
        DOC["Files · documents · tool output"]
        MSG["Messages from non-allowlisted identities"]
        GEN["Generated code and adapters"]
        MEM["Memory derived from any of the above"]
    end
    OP --> APR
    CFG --> POL
    untrusted -.->|"cannot grant authority"| POL
    POL --> APR
    APR --> ACT["Tool execution"]
```

An enabled tool is not a trusted tool. Its result may be malicious, stale, malformed, or
controlled by someone else.

## Security invariants

Enforcement is deterministic code. The model takes part in one place only: `ability.acquire` lets it ask for an approval that the
fixed rules would not have required (`ask_first`); it can add a question there, never remove one.

1. The **runtime tool definition** owns each tool's capability and minimum operation risk. A model
   cannot substitute a lower-risk capability or understate an operation's risk.
2. A capability must be **enabled**, in **scope**, and at or below its **risk ceiling**.
3. The **global approval floor** (`approval_policy.require_approval_at_or_above`) applies even when a capability's
   `requires_approval` is false. One deliberate choice removes it for one group: **Full access** on the Access page.
4. An operation that **declares its own approval** needs one in every access mode: installing an MCP server, promoting a
   generated adapter, running generated Python, installing packages, sending mail, and HTTP requests that carry vault secrets.
   Browser and desktop control do **not** declare one: with Full access they run without asking, critical risk included.
5. An approval is bound to one task, tool, capability, validated input, scope, risk, timeout, and
   approval requirement. It **expires** and is **atomically consumed** before a single dispatch.
   Changing any parameter or replaying it fails closed.
6. **Who can answer an approval** depends on the autonomy level (`operator.autonomy_level`). At Ask and Balanced a person does. At
   **Autonomous** the assistant grants the routine ones itself, including those of item 4, and each is recorded with the actor
   `autonomy`. It never grants itself a payment or a call with critical risk.
7. **A payment waits for a person** at every level and in every access mode. The check reads the call for payment words and card
   fields, so it is a guard and not a proof.

Autonomous together with Full access for the browser and the desktop is the widest setting: only a payment still stops. Use it on
a computer and accounts whose loss you could accept, because text on a web page can try to steer the model.

Defaults keep terminal, filesystem writes, browser/desktop control, network access and Git push disabled. `dependencies.install` is
enabled in the shipped configuration for the curated downloads of `ability.acquire`; the pip tool of the same name stays off.
`http.request` needs an allowlisted host, except for reading public pages when `adapters.http_request.allow_public_reads` is on. Web
search and the browser have no host allowlist.

## Principal threats

| Threat | What limits it | What it does *not* do |
|---|---|---|
| **Indirect prompt injection** - untrusted content redirects the model | Runtime-owned capabilities, risk levels, scopes, approvals bound the blast radius; content labeled `operation_content_trust` is fenced and labeled data-not-instruction in the Operator prompt itself | Does not make injected content safe, or guarantee the model ignores it |
| **Memory poisoning** - tool output persists into later context | Treat recalled content as untrusted; clear conversation state after processing known-bad content | Provenance tracking and automated poisoning detection remain open work |
| **Excessive agency** | Capability policy, operation risk, bounded retries/steps, exact approvals, and stopping it (`/stop` or "cancel" in the chat, `ybm stop` for everything) | You remain responsible for approving the exact operation shown |
| **Generated / unsandboxed code** | Docker is the preferred boundary when enabled; local-subprocess fallback runs with the YBM account's authority and therefore requires approval | Docker is defense in depth, **not** equivalent to a separate host or VM |
| **MCP servers and generated adapters** | Both need an exact one-shot approval; review package, command, env vars, declared risks, and generated files first | Use a separate OS account or VM for anything untrusted |
| **Secret disclosure** | Secrets enter via env vars or vault refs; vault-secret HTTP calls need approval; CI scans full history with Gitleaks | Redaction is a safeguard, **not** a substitute for keeping secrets out of prompts and output |
| **Local control-plane exposure** | Services bind loopback by default; the admin API refuses cross-origin requests and fails closed if bound non-loopback without a token | Not hardened as a public or multi-user API |
| **Supply chain** | Actions pinned to commit SHAs, lockfiles committed, dependency audit in CI | Updates are reviewed manually |

Do not treat "Full Access" as a safe mode for browsing or processing untrusted content.

## Keep private

`.env`, `config/config.yaml`, `.agent_control/agent_control.db`, logs, screenshots, generated workspaces, and
everything under `.agent_control/`.

A Gitleaks finding requires **credential revocation and history cleanup** - not just deleting the
current file.

## Repository hardening

The repository is public. This is the state of its protections, checked against the GitHub API on
2026-10-02; re-check it after changing repository settings.

| Item | Status |
|---|---|
| Open-source license | MIT, in `LICENSE` |
| Deterministic test and quality suites | Run on every pull request: backend on Linux, Windows, and macOS, backend quality, frontend, WhatsApp bridge, VS Code extension, container, and launcher checks |
| Secret scanning | Gitleaks scans the full history in CI (`secrets` job) |
| Private vulnerability reporting | Enabled; see [SECURITY.md](../SECURITY.md) |
| `main` protection | Pull requests only; ten CI jobs are required, the `design-rule` check among them, and the branch must be up to date; no force pushes; no deletions; applies to administrators. No approving review is required, because there is one maintainer |
| Dependency updates | Dependabot opens pull requests; each is merged only when CI is green on its exact head |
| Private data in tracked files and release artifacts | Not automated beyond the secret scan; review release artifacts before publishing |

The launcher smoke jobs (`Launcher smoke`, `Launcher contract`) run on every pull request but are not yet
in the required list, so a failure there would not block a merge until they are added.

Visibility and release publication each take an explicit decision by the owner and are never a side
effect of a settings change.

## References

- [OWASP Top 10 for Agentic Applications](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/)
- [OWASP AI Agent Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html)
- [Security hardening for GitHub Actions](https://docs.github.com/en/actions/security-for-github-actions/security-guides/security-hardening-for-github-actions)
