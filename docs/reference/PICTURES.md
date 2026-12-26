# Pictures in the chat (FRE-2006)

When the person asks to see something, Seshat shows a small row of pictures under its answer. Each
picture has its title, its site and a link to the page. The first prompt does not grow, except for one
skill line, and only while the switch is on.

## How it works

1. The model loads the skill `show-pictures` (hidden while `AGENT_PICTURES_ENABLED` is off) and calls
   `show_pictures(subjects=[...])` once, with the subjects in the order that the person named them.
2. The tool sends one Brave Image Search request for each subject (`safesearch=strict`), downloads the
   best results on the server, decodes each one, writes it new as WebP (at most 1280 px, no metadata) and
   stores it in `chat_pictures` (migration 0066) for the user of the conversation.
3. The app reads the stored call history of the answer. When it holds a `show_pictures` call, it asks
   `GET /api/v1/sessions/{id}/pictures?trace_id=` for the places and loads each picture from
   `GET /api/v1/pictures/{id}` with its auth header, as an object URL. The phone never contacts the sites.

## Rules that the code keeps

| Rule | Where |
|---|---|
| At most 8 places for each answer (all calls of the turn together), 2 for each subject | `store.add_pictures` (under an advisory lock), `tools/pictures.py` |
| One call, several subjects, one hard deadline (`AGENT_PICTURES_DEADLINE_SECONDS`, 10 s). A picture that is not ready keeps its place as title and link | `tools/pictures.py` |
| Guarded client, private and internal targets refused on every hop, `http`/`https` on ports 80 and 443 only, no credentials | `pictures/download.py` |
| The body is read as a stream and cut at 10 MB. The content type and the announced length are not trusted | `pictures/download.py` |
| JPEG, PNG, GIF and WebP only (the format list of Pillow, so no EPS and no other plugin). SVG and markup are refused. A pixel limit is checked from the header before the decode. First frame only. A new image from the pixels, so no EXIF, XMP or ICC survives | `pictures/decode.py` |
| Safe search `strict` on every request. Results that Brave marks `might_be_offensive` are dropped | `pictures/search.py` |
| Own pictures only: every read names the `user_id` of the row. Another user, a purged conversation and an expired row get 404 | `pictures/store.py`, `service/pictures_router.py` |
| Kept 7 days (`AGENT_PICTURES_RETENTION_DAYS`), with the title, site and link of the search result. After it the sweep clears bytes, subject, title, site and link, and the row reads "Pictures expired. Ask again to see them." and nothing else. A purged conversation loses its rows at once. The sweep runs with the session retention sweep | `pictures/store.py`, `service/session_retention.py`, `MessagePictures.tsx` |
| Titles and sites are plain text. A link is used only when it is `http` or `https` | `seshat-pwa/src/components/MessagePictures.tsx` |
| The memory and the logs get titles and links (the tool result). The pictures are never in a log line, a capture, an artifact or a share link | `tools/pictures.py` (no bytes in the result) |
| Cost: one `api_costs` row for each billed request (`provider=brave`, `model=brave/images`, `purpose=picture_search`). It counts for the monthly web search alert | `tools/pictures.py` |

## The vendor

Brave Image Search, `GET https://api.search.brave.com/res/v1/images/search`, header `X-Subscription-Token`.
It is in the Search plan: $5 per 1,000 requests (one request for each subject), the same price as the web
endpoints (docs read 2026-12-26). Parameters: `q`, `safesearch` (`strict` or `off`), `count` (at most 200),
`spellcheck`. Each result has `title`, `url` (the page), `source` (the site), `properties.url` (the original
file) and `thumbnail.src` (500 px, proxied by Brave). A plan or key without Images answers HTTP 400
`OPTION_NOT_IN_PLAN` or 403 `API_KEY_NOT_GRANTED`; the tool then fails with `search_unavailable`.

Exa was not chosen: it has no image search. Its results carry one image of the page (`image`) and
`extras.imageLinks`/`richImageLinks`, which are the pictures that the result page holds, with no title of
their own. It has no safe search level, only a `moderation` switch.

Licence and the choice made (coordinator decision, 2026-12-26): the Brave terms (3(b)(i)) allow only
transient storage of search results ("transient storage required for operation"), and the pictures are
third-party content with their owners' rights. So the retention is **7 days as a setting**
(`AGENT_PICTURES_RETENTION_DAYS`, default 7), for the bytes and for the title, site and link that came from
Brave. After it the row keeps nothing of the search result and the app shows "Pictures expired. Ask again to
see them." The stored bytes come from the original site (`properties.url`), not from Brave, and the app
shows a preview with a link to the page, no copy into artifacts or share links. The tool result that the
model reads in the conversation holds titles and links, as the result of `web_search` does. A plan with
storage rights is the way to a longer retention.

## Switching on

1. Apply `docker/postgres/migrations/0066_chat_pictures.sql` (admin credential).
2. Check that the key of `AGENT_BRAVE_API_KEY` has the Images endpoint: `uv run python scripts/probe_picture_search.py --go "Eiffel Tower"` (one paid request).
3. Set `AGENT_PICTURES_ENABLED=true` and restart the gateway. The skill line adds about 150 characters
   (38 tokens) to the first prompt.
