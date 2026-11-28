# Trust boundaries

Browser sessions cross ingress and application authentication boundaries. Team and account identifiers require authorization on every operation. OAuth crosses external identity/provider boundaries. Marketplace tokens remain server-side. Imports, photos and descriptions are untrusted inputs. Background sync and publishing cross external write boundaries; backup and deployment administration are separate privileged operations.

| Boundary | Required control |
|---|---|
| Internet to ingress | TLS, request limits, canonical origin |
| Browser to application | Authentication, CSRF where applicable, object authorization |
| Application to persistence | Least privilege, encryption, integrity constraints |
| Application to external services | Scoped credentials, authenticated callbacks, retries |
| Untrusted content to processing | Validation, resource limits, isolation |
| Operator to production | MFA, audited access, separate deployment permissions |
| Backup to restore | Restricted access, integrity verification, deletion reconciliation |
