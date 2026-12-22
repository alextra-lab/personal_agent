# Calendar tools (FRE-1747)

Four native tools (tier 1, ADR-0028) read and write ONE Google calendar made for Seshat. They use the
Google Calendar REST API through a service account. No Google library and no MCP server is involved.

| Tool | Card | Modes | What it does |
|------|------|-------|--------------|
| `calendar_list` | none | NORMAL, ALERT, DEGRADED | Lists events of a time range, with their `event_id`. |
| `calendar_create` | none | NORMAL | Creates an event, an all-day event or a reminder. |
| `calendar_update` | every call | NORMAL | Changes the title, time, description or location of an event. |
| `calendar_delete` | every call | NORMAL | Deletes an event. |

## Settings

Both are secrets. Put them in `.env` only. With either one empty, the four tools are not offered and
startup does not fail. If only one is set, startup logs `calendar_tools_skipped_partial_config`.

| Setting | Format |
|---------|--------|
| `AGENT_GOOGLE_CALENDAR_SA_KEY_B64` | The service account JSON key file, base64-encoded on ONE line (`base64 -w0 key.json`). Standard and URL-safe alphabets both work. |
| `AGENT_GOOGLE_CALENDAR_ID` | The id of the calendar, as one plain value. Allowed characters: letters, digits and `. _ @ # + -`. No `/`, no space, no `..`. |

A value that is not a service account key file, or an id that is not a plain id, stops the settings
load. The error names the field and the rule. It holds no part of the value (`hide_input_in_errors`).

The service account needs "Make changes to events" on the calendar. The tools ask for the scope
`https://www.googleapis.com/auth/calendar.events` only.

## Boundary

- No tool parameter names a calendar. The URL always uses the configured id, percent-encoded as one segment.
- An `event_id` must match `[A-Za-z0-9_]{1,1024}`. Any other value is refused before a request leaves.
- No guest is invited: the body has no attendees, and every write sends `sendUpdates=none`.
- Sub-agents and the probe user hold none of the four tools (`sub_agent_tools` and `probe_tools` in
  `config/governance/tools.yaml`).
- `calendar_update` and `calendar_delete` have explicit `ask` rules in `config/governance/permissions.yaml`.
  The card offers "allow once" only. No session rule and no stored answer skips it. The pre-card check
  reads the event and puts its current title and time on the card (`current_title`, `current_start`,
  `current_end`). The executor reads the event again after the answer and refuses (`event_changed`) if
  the title or time moved since the card.
- Event text that a tool returns is data written by others. `calendar_list` is in the agent-writable
  store set of `grounding/source_registry.py`, so its rows cannot carry a citation.

## Time

The model passes local times with no offset (`2027-06-04T09:00`, or `2027-06-04` for an all-day event).
The tool attaches the time zone of the turn (`client_timezone`). If the turn has none, it uses the zone of
the calendar, and then the default zone. Every result repeats the local time with its weekday and zone.

- A local time that does not exist (the skipped hour of a spring change) is refused (`nonexistent_time`).
- A local time that occurs twice (the repeated hour of an autumn change) uses the first occurrence, and the result says so.
- An all-day event: `end` is the last day, inclusive. Google stores the day after.
