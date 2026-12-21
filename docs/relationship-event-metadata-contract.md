# RelationshipEvent metadata payload contract

This document describes the **current** shape of
`RelationshipEvent.metadata` (`src/graph/models.py`) as written by the
service paths in `src/graph/services.py`. It records observed payloads; it is
not a runtime validation schema.

## Scope and non-goals

- **Current shape only.** The field is an unstructured
  `JSONField(default=dict, blank=True)` with no version discriminator and no
  validation path.
- **Actor attribution is future work.** Ticket 013 will add an explicit actor
  attribution field; `actor` is **not** currently permitted in `metadata`.
- **No runtime enforcement.** This document does not add validation, change
  defaults, or alter any existing payload or write path.
- **No PII or scoring.** `metadata` carries transition metadata and numeric
  values only. It must never contain usernames, emails, other PII, or
  `interaction_score`.

## General rules

- `_emit_event` in `src/graph/services.py` is the only production writer. It
  persists `metadata or {}`, so an omitted payload is stored as `{}`; an
  absent payload and an explicit `{}` are indistinguishable at the field
  level.
- All keys are strings. All values are JSON primitives: strings or booleans.
- String values are drawn from `Status` (`pending`, `active`, `declined`,
  `blocked`) and `Tier` (`KNOWN`, `MUTUAL`, `TRUSTED`).
- Keys other than those listed for an `EventType` below are not permitted.

## Key reference

| Key               | JSON type | Allowed values                             | Notes                                                             |
| ----------------- | --------- | ------------------------------------------ | ----------------------------------------------------------------- |
| `status`          | string    | `pending`, `active`, `declined`, `blocked` | Resulting `Relationship.status`                                   |
| `tier`            | string    | `KNOWN`, `MUTUAL`, `TRUSTED`               | Resulting `Relationship.tier`                                     |
| `previous_status` | string    | `pending`, `active`, `declined`, `blocked` | Status before the transition                                      |
| `previous_tier`   | string    | `KNOWN`, `MUTUAL`, `TRUSTED`               | Tier before the transition                                        |
| `action`          | string    | `withdrawn`, `removed`                     | `remove_connection` variants only                                 |
| `still_blocked`   | boolean   | `true`, `false`                            | Whether another block remains after unblock (`unblock_user` only) |

## Contract by EventType

`EventType` model values are `requested`, `accepted`, `declined`, `upgraded`,
`downgraded`, `blocked`, `unblocked`, and `interaction`.

| EventType     | Current writer(s)                                                | Permitted keys (type)                                                                                                  | Minimal payload                 |
| ------------- | ---------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- | ------------------------------- |
| `REQUESTED`   | `request_connection`                                             | `status` (string), `tier` (string); optional `previous_status` (string)                                                | `{status, tier}`                |
| `ACCEPTED`    | `accept_connection`                                              | `status` (string), `tier` (string)                                                                                     | `{status, tier}`                |
| `DECLINED`    | `decline_connection`; `remove_connection` (pending withdrawal)   | `status` (string), `tier` (string); `action` (string), `previous_status` (string) on withdrawal                        | `{status, tier}`                |
| `UPGRADED`    | `set_tier` (rank increase)                                       | `previous_tier` (string), `tier` (string), `status` (string)                                                           | `{previous_tier, tier, status}` |
| `DOWNGRADED`  | `set_tier` (rank decrease); `remove_connection` (active removal) | `previous_tier` (string), `tier` (string), `status` (string); `action` (string), `previous_status` (string) on removal | `{previous_tier, tier, status}` |
| `BLOCKED`     | `block_user`                                                     | `status` (string); optional `previous_status` (string), `previous_tier` (string)                                       | `{status}`                      |
| `UNBLOCKED`   | `unblock_user`                                                   | `status` (string), `still_blocked` (boolean)                                                                           | `{status, still_blocked}`       |
| `INTERACTION` | none                                                             | none defined                                                                                                           | `{}` (no current producer)      |

## Emitted payload variants

| Code path                                       | EventType    | Exact keys                                                     |
| ----------------------------------------------- | ------------ | -------------------------------------------------------------- |
| `request_connection` (new request)              | `REQUESTED`  | `status`, `tier`                                               |
| `request_connection` (re-request after decline) | `REQUESTED`  | `previous_status`, `status`, `tier`                            |
| `accept_connection`                             | `ACCEPTED`   | `status`, `tier`                                               |
| `decline_connection`                            | `DECLINED`   | `status`, `tier`                                               |
| `remove_connection` (pending withdrawal)        | `DECLINED`   | `action`, `previous_status`, `status`, `tier`                  |
| `set_tier` (increase)                           | `UPGRADED`   | `previous_tier`, `tier`, `status`                              |
| `set_tier` (decrease)                           | `DOWNGRADED` | `previous_tier`, `tier`, `status`                              |
| `remove_connection` (active removal)            | `DOWNGRADED` | `action`, `previous_status`, `previous_tier`, `status`, `tier` |
| `block_user` (no existing relationship row)     | `BLOCKED`    | `status`                                                       |
| `block_user` (existing relationship row)        | `BLOCKED`    | `status`, `previous_status`, `previous_tier`                   |
| `unblock_user`                                  | `UNBLOCKED`  | `status`, `still_blocked`                                      |

## Notes on current behavior

- `INTERACTION` is defined in `EventType` but has no writer in
  `src/graph/services.py`; no metadata keys are currently defined for it. The
  model default (`{}`) applies to any direct creation without `metadata`.
- `block_user` emits a minimal `{status}` payload when it creates the
  relationship row during the block; when a row already exists it also records
  `previous_status` and `previous_tier`. A repeated `block_user` for an
  already-existing block returns early without emitting an event.
- `unblock_user` sets `status` to `blocked` when `still_blocked` is `true`
  (another block still applies) and to `declined` otherwise.
- `previous_status` and `previous_tier` appear only on the transitions listed
  above; they are not global keys on every event.

## Invariants

- Metadata contains transition metadata and numeric values only.
- Metadata never contains usernames, emails, or `interaction_score`.
- Actor identity is not carried in metadata; attribution belongs to ticket 013.
