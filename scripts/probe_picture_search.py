"""Live probe of the picture search (FRE-2006). It PAYS: one Brave Image Search request per subject.

It runs the same code as the tool ``show_pictures`` (the request with ``safesearch=strict``, the bounded
download through the guarded client, the decode into a clean WebP), and writes nothing: no database row,
no file, no ``api_costs`` row. It prints what each step gave, so that one run shows whether the plan of the
key has the Images endpoint, how long a subject takes, and what the downloads do.

Hard limits, not settings: at most 3 subjects (so at most 3 paid requests, about $0.015), at most 2 picture
downloads for each subject, one deadline of 30 seconds for the whole run. Without ``--go`` it prints the plan
and sends nothing. It never prints the key.

Usage:
    uv run python scripts/probe_picture_search.py --go "Eiffel Tower" "Notre-Dame" "Louvre"
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

import httpx

from personal_agent.config import settings
from personal_agent.pictures import search
from personal_agent.pictures.decode import PictureRefused, normalise_picture
from personal_agent.pictures.download import (
    PictureNotFetched,
    download_picture,
    make_picture_client,
)

MAX_SUBJECTS = 3
PER_SUBJECT = 2
DEADLINE_SECONDS = 30
PRICE_PER_REQUEST_USD = 0.005


async def _probe_subject(client: httpx.AsyncClient, subject: str) -> None:
    started = time.monotonic()
    try:
        candidates = await search.search_images(client, subject)
    except search.PictureSearchError as exc:
        print(f"[{subject}] search failed: {exc.kind} (billed={exc.billed})")
        return
    print(
        f"[{subject}] search ok in {time.monotonic() - started:.2f} s: {len(candidates)} usable results"
    )
    for candidate in candidates[:PER_SUBJECT]:
        t0 = time.monotonic()
        try:
            data = await download_picture(client, candidate.image_url)
            clean = await asyncio.to_thread(normalise_picture, data)
            outcome = f"ok {len(data)} B -> {len(clean.webp)} B WebP {clean.width}x{clean.height}"
        except (PictureNotFetched, PictureRefused) as exc:
            outcome = f"not shown ({exc.reason})"
        print(
            f"    - {candidate.title[:60]!r} | {candidate.site} | "
            f"{'brave-proxy' if candidate.from_proxy else 'original'} | {outcome} | "
            f"{time.monotonic() - t0:.2f} s"
        )


async def main(subjects: list[str], go: bool) -> int:
    """Run the probe. Returns the exit code."""
    subjects = subjects[:MAX_SUBJECTS]
    print(
        f"Plan: {len(subjects)} subject(s), at most {len(subjects)} paid request(s) "
        f"(about ${len(subjects) * PRICE_PER_REQUEST_USD:.3f}), safesearch=strict, "
        f"key set: {settings.brave_api_key is not None}"
    )
    if not go:
        print("Dry run. Add --go to send the requests.")
        return 0
    async with make_picture_client(timeout_seconds=8) as client:
        try:
            async with asyncio.timeout(DEADLINE_SECONDS):
                await asyncio.gather(*(_probe_subject(client, s) for s in subjects))
        except TimeoutError:
            print(f"Stopped at the {DEADLINE_SECONDS} s deadline.")
            return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("subjects", nargs="+", help=f"at most {MAX_SUBJECTS} are used")
    parser.add_argument("--go", action="store_true", help="send the paid requests")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.subjects, args.go)))
