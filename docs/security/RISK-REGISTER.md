# Risk register

| Issue | STRIDE | Risk | Priority | Treatment | Status |
|---|---|---|---|---|---|
| [#4](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/4) | I/E/T | Tenant and object authorization | P0 | Central policy and two-tenant tests | Open |
| [#5](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/5) | S/E | Authentication and session assurance | P0 | Production configuration and role checks | Open |
| [#6](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/6) | I | Credential storage and recovery | P0 | Encryption required; safe error handling | Open |
| [#7](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/7) | I/E | Key lifecycle | P1 | Independent keys and tested rotation | Open |
| [#8](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/8) | S/T | OAuth and account linking | P1 | State, PKCE where supported, scope and callback validation | Open |
| [#9](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/9) | E/R | External publishing permissions | P1 | Ownership and delegated permissions | Open |
| [#10](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/10) | T/D | Financial and sync integrity | P1 | Idempotency, coordination and bounded retries | Open |
| [#11](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/11) | I/E/D | Untrusted uploads and imported content | P1 | Validation, isolation and safe rendering | Open |
| [#12](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/12) | E/T | Configuration and secret boundaries | P1 | Least privilege and managed secrets | Open |
| [#13](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/13) | E/T | Plugin and deployment trust | P1 | Approved plugins and isolation | Open |
| [#14](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/14) | R/I | Audit and monitoring | P1 | Protected redacted events and alerts | Open |
| [#15](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/15) | I/T | Deletion and recovery | P1 | Authorized deletion and restore reconciliation | Open |
| [#16](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/16) | D/S | Ingress and abuse controls | P1 | Trusted proxy, TLS and quotas | Open |
| [#17](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/17) | T/E | Supply chain | P2 | Pinned artifacts and scanning | Open |
| [#18](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/18) | R/D | Operational assurance | P2 | Documentation and review | Open |

Priorities are provisional based on potential impact and exposure. P0: immediate/release gate; P1: high; P2: planned. Assign owner, likelihood, impact, due date and residual risk during triage. No risk is accepted by default.
