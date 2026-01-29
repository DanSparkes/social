# Technical Requirements Specification

## 1. Executive Summary

**Project Goal:** Re-architect and modernize the legacy social platform, shifting from a feed-centric model to a node-based community architecture.
**Core Philosophy:** "User as a Forum." The primary unit of interaction is the User Profile, which functions as a dedicated, self-moderated discussion space.
**Architecture:** A Modular Monolith using Django 5.x (Async/ASGI), utilizing HTMX for HATEOAS-driven interactions, deployed via self-contained "Fat Containers" (Supervisor/Nginx/Uvicorn).

## 2. Functional Requirements

### 2.1 Identity & Profile Architecture
* **Profile Structure:**
    * Profiles act as static document landing pages, not dynamic feeds.
    * **Components:** Bio/Stats, Personal Forum (Thread List), Media Gallery.
    * **Customization:** JSON-based theme configuration stored in `User.theme_config`. Frontend injects these values as CSS Variables to ensure sanitization while allowing granular control over layout and color schemes.
* **User-Hosted Forums:**
    * Standard users can create threads within another user's profile context.
    * Profile owners possess moderation privileges (Pin, Lock, Delete) within their namespace.

### 2.2 Social Graph & Privacy
* **Relationship Model:**
    * Replaces binary "Friend" status with a tiered graph:
        1.  **Known:** Unidirectional acknowledgment.
        2.  **Mutual:** Bidirectional confirmation.
        3.  **Trusted:** Explicit designation for elevated privileges.
* **Access Control:**
    * Permissions for content visibility (Galleries, Blogs) are strictly mapped to relationship tiers.

### 2.3 Dashboard Aggregation
* **Subscription Logic:**
    * The "Home" view is a chronological aggregation of subscribed entities (Users, Threads, Categories).
* **Sorting Constraint:**
    * Strict time-based sorting. No algorithmic ranking or engagement-based reordering.

### 2.4 Content Integrity & Safety
* **Media Pipeline (Async):**
    * Images are not served raw.
    * **Ingestion Flow:** Upload -> Celery Task -> AI Normalization/Sanitization -> Storage.
    * Original artifacts are discarded post-processing to enforce safety and stylistic consistency.
* **Text Analysis:**
    * Asynchronous sentiment analysis evaluates posts for toxicity scores, flagging high-confidence violations for human review without blocking the request/response cycle.


## 3. Technical Architecture

### 3.1 Stack Specification
* **Language/Framework:** Python 3.11+ / Django 5.0+
* **Server Interface:** ASGI (Asynchronous Server Gateway Interface)
* **Database:** PostgreSQL 16+ (Relational Data, JSONB for themes, Search Vector indexing).
* **Async/Broker:** Redis 7+ (Celery Broker, Cache Backend).
* **Task Queue:** Celery 5+ (Media processing, Email, Maintenance tasks).
* **Real-time:** Server-Sent Events (SSE) via `django-eventstream`.

### 3.2 Frontend Strategy (HATEOAS)
* **Rendering:** Server-Side Rendering (SSR) via Django Templates.
* **Interactivity:** **HTMX** for partial DOM updates (swapping HTML chunks) to replicate SPA responsiveness without client-side state complexity.
* **Logic:** **Alpine.js** for client-side micro-interactions (modals, dropdowns).
* **Styling:** Tailwind CSS (Utility-first) + CSS Custom Properties (Theme injection).

### 3.3 Infrastructure: Self-Contained Container ("Fat Container")
Deployment utilizes a single Docker image containing the full runtime stack to simplify orchestration on single-instance hosts.

* **Process Manager:** `Supervisor` (PID 1).
* **Reverse Proxy:** `Nginx` (Port 80). Handles static/media serving and proxies dynamic traffic.
* **Application Server:** `Uvicorn` (Localhost:8000). Handles Django ASGI requests.


## 4. Implementation Specifications

### 4.1 Modular Monolith Structure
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

### 4.2 Data Models
apps.identity.models.User

Inherits AbstractUser.

theme_config: JSONField (Schema: { "primary": "#hex", "font": "str" }).

apps.forum.models.Thread

Polymorphic Relation:

content_type: ForeignKey(ContentType)

object_id: PositiveIntegerField

Rationale: Enables unified thread logic across Public Categories and User Profiles.

apps.graph.models.Relationship

tier: Enum('KNOWN', 'MUTUAL', 'TRUSTED')

interaction_score: Integer (Calculated asynchronously).

### 4.3 Deployment Configuration
Environment Variables (12-Factor)

Configuration is injected via .env (handled by django-environ).

No environment-specific settings files (settings/prod.py is deprecated).

Docker Composition

Web: Supervisor managing Nginx + Uvicorn.

Worker: Celery process.

Data: Postgres + Redis.

## 5. Development Roadmap
Core Foundation: Docker/Supervisor setup, Identity module, HTMX auth flow.

Content Engines: Polymorphic Forum implementation, Profile rendering.

Social Layer: Graph logic, Subscription aggregation.

Async Integration: Celery pipeline, Media sanitization implementation.
