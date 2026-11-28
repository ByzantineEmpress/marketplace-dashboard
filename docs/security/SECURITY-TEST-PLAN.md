# Security acceptance test plan

Use isolated staging, synthetic accounts and sandbox providers. Do not test against live customer data.

- [ ] [#4](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/4) — Tenant and object authorization: verify Central policy and two-tenant tests; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#5](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/5) — Authentication and session assurance: verify Production configuration and role checks; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#6](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/6) — Credential storage and recovery: verify Encryption required; safe error handling; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#7](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/7) — Key lifecycle: verify Independent keys and tested rotation; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#8](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/8) — OAuth and account linking: verify State, PKCE where supported, scope and callback validation; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#9](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/9) — External publishing permissions: verify Ownership and delegated permissions; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#10](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/10) — Financial and sync integrity: verify Idempotency, coordination and bounded retries; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#11](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/11) — Untrusted uploads and imported content: verify Validation, isolation and safe rendering; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#12](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/12) — Configuration and secret boundaries: verify Least privilege and managed secrets; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#13](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/13) — Plugin and deployment trust: verify Approved plugins and isolation; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#14](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/14) — Audit and monitoring: verify Protected redacted events and alerts; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#15](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/15) — Deletion and recovery: verify Authorized deletion and restore reconciliation; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#16](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/16) — Ingress and abuse controls: verify Trusted proxy, TLS and quotas; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#17](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/17) — Supply chain: verify Pinned artifacts and scanning; include positive, negative and failure-path cases; retain redacted evidence.
- [ ] [#18](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/18) — Operational assurance: verify Documentation and review; include positive, negative and failure-path cases; retain redacted evidence.

Run relevant regression tests on pull requests; run integration and recovery exercises before release. Record environment, commit, expected/actual results and reviewer. No tests were executed as part of this documentation review.
