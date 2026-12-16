# Security requirements

## P0 — Tenant and object authorization ([#4](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/4))
The system must implement and verify: Central policy and two-tenant tests.

## P0 — Authentication and session assurance ([#5](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/5))
The system must implement and verify: Production configuration and role checks.

## P0 — Credential storage and recovery ([#6](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/6))
The system must implement and verify: Encryption required; safe error handling.

## P1 — Key lifecycle ([#7](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/7))
The system must implement and verify: Independent keys and tested rotation.

## P1 — OAuth and account linking ([#8](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/8))
The system must implement and verify: State, PKCE where supported, scope and callback validation.

## P1 — External publishing permissions ([#9](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/9))
The system must implement and verify: Ownership and delegated permissions.

## P1 — Financial and sync integrity ([#10](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/10))
The system must implement and verify: Idempotency, coordination and bounded retries.

## P1 — Untrusted uploads and imported content ([#11](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/11))
The system must implement and verify: Validation, isolation and safe rendering.

## P1 — Configuration and secret boundaries ([#12](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/12))
The system must implement and verify: Least privilege and managed secrets.

## P1 — Plugin and deployment trust ([#13](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/13))
The system must implement and verify: Approved plugins and isolation.

## P1 — Audit and monitoring ([#14](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/14))
The system must implement and verify: Protected redacted events and alerts.

## P1 — Deletion and recovery ([#15](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/15))
The system must implement and verify: Authorized deletion and restore reconciliation.

## P1 — Ingress and abuse controls ([#16](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/16))
The system must implement and verify: Trusted proxy, TLS and quotas.

## P2 — Supply chain ([#17](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/17))
The system must implement and verify: Pinned artifacts and scanning.

## P2 — Operational assurance ([#18](https://github.com/ByzantineEmpress/marketplace-dashboard/issues/18))
The system must implement and verify: Documentation and review.

Release gates: no unresolved applicable P0; P1 exceptions require documented owner approval, expiry and compensating controls. Secrets must not enter source or logs. Review security-sensitive changes before deployment.
