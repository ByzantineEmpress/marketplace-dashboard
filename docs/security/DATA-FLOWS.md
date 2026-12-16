# Data flows

Browser sessions cross ingress and application authentication boundaries. Team and account identifiers require authorization on every operation. OAuth crosses external identity/provider boundaries. Marketplace tokens remain server-side. Imports, photos and descriptions are untrusted inputs. Background sync and publishing cross external write boundaries; backup and deployment administration are separate privileged operations.

## Sensitive assets
User identities, sessions, team memberships, marketplace credentials, listings, costs, sales, images, configuration, audit records and backups.

For every flow document producer, recipient, purpose, authorization, encryption, retention and failure behavior before enabling it. Never log credentials or raw sensitive payloads.
