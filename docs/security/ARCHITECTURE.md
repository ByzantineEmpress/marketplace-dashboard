# Engineering architecture

FastAPI/Uvicorn with Jinja2 and browser JavaScript, SQLAlchemy/SQLite, marketplace adapters and server-side plugins. Cloudflare tunnel deployment and alternative Nginx ingress. eBay, Etsy, Amazon and Poshmark adapters are present; Facebook sales are treated as manual unless an integration is implemented. Google OIDC and local authentication are supported.

```mermaid
flowchart LR
 U[User browser] --> E[Trusted ingress]
 E --> F[FastAPI application]
 F --> D[(SQLite)]
 F --> P[Approved plugins]
 F --> M[Marketplace APIs]
 F --> G[Google OIDC]
 F --> O[Private upload storage]
 D --> B[Protected backups]
```

Logical diagram, not verified live infrastructure. Dashed edges denote planned components where applicable. Keep data stores and privileged interfaces off public ingress.
