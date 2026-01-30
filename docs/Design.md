# Design Document

## Implementation Specifications

### Modular Monolith Structure
The codebase is organized into decoupled domains within a single repository to maintain velocity while enforcing boundary separation.

```text
nexopia_project/
├── config/               # Infrastructure Configs (Nginx, Supervisor)
├── nexopia/              # Project Root (Settings, ASGI entry)
├── apps/                 # Domain Modules
│   ├── identity/         # User Model, Auth, Profile Themes
│   ├── graph/            # Relationship Logic & Tiers
│   ├── forum/            # Polymorphic Thread Engine
│   └── dashboard/        # View Aggregation Service
```


### Data Models
**apps.identity.models.User**

Inherits AbstractUser.

`theme_config`: JSONField (Schema: { "primary": "#hex", "font": "str" }).

**apps.forum.models.Thread**

Polymorphic Relation:

`content_type`: ForeignKey(ContentType)

`object_id`: PositiveIntegerField

Rationale: Enables unified thread logic across Public Categories and User Profiles.

**apps.graph.models.Relationship**

`tier`: Enum('KNOWN', 'MUTUAL', 'TRUSTED')

`interaction_score`: Integer (Calculated asynchronously).

### Deployment Configuration
**Environment Variables (12-Factor)**

Configuration is injected via .env (handled by django-environ).

No environment-specific settings files (settings/prod.py is deprecated).

**Docker Composition**

- Web: Supervisor managing Nginx + Uvicorn.
- Worker: Celery process.
- Data: Postgres + Redis.
