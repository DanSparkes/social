# 017 — Like generic-relation integrity (decision)

**Status:** Decided — keep the generic relation, add orphan reaping.
**Owner:** forum team (Dan Sparkes)
**Ticket:** tickets/017-like-generic-relation-integrity.md

## Decision

Keep `Like`'s `content_type`/`object_id` GenericForeignKey relation.
Do not replace it with per-content-type foreign keys.

## Rationale

- `Like` targets a polymorphic set of forum objects (Post, Thread, and future
  content types). Per-type FKs would require one migration and one model per
  liked content type, and would not scale as new content types are added.
- The existing `unique_user_like` constraint and `like_target_idx` index are
  already in place and remain unchanged.
- The cost of the generic relation is that `object_id` is not guarded by a
  database FK, so referential integrity is application-enforced. That cost is
  mitigated by:
  - `Like.clean()` raising `ValidationError` when the target object does not
    exist (write-time validation for `full_clean()` callers).
  - `sync_likes_to_db` skipping Redis like/unlike pairs whose target no
    longer exists, instead of creating orphan rows.
  - A `reap_orphaned_likes` management command with a dry-run mode that
    detects and deletes `Like` rows whose `(content_type, object_id)` no
    longer resolves.
- The implicit dependency from `forum` onto every other app's models is
  accepted: `forum` queries `ContentType.model_class()` generically and never
  imports other apps' models directly.

## Rejected alternative

Explicit FKs per content type — restores cascade/integrity but costs one
migration per liked content type and does not scale; rejected.

## Reliability notes

- Orphan reaping is idempotent (detection is read-only; deletion is keyed on
  the orphaned id list).
- Reaping runs as an operator/cron command, not in the request path, so a
  target that is temporarily missing during a deploy will not be reaped by
  the sync task (which only skips creation of new likes). Operators should
  use `--dry-run` (the default) before deleting.
- `toggle_like` validates the target exists via `get_object_or_404`
  before any Redis write (the view's equivalent of the write-time
  validation helper; the helper itself is used by `sync_likes_to_db`).
