"""The model note that tells a session its channel name and how its declarations came out.

Said at a prompt, appended to the model text of ``POST /api/notices/pending``. It is
not a catalog entry: it has no user line, takes none of a context's line budget
(docs/user-notice-design.md §17.6), and never pushes a notice the user should see
into "model only". Two parts, each when due:

* the session's name and active tasks, once per context generation (again after a compaction or
  /clear), not offered unasked to a Claude Code SDK run (``sdk-cli``);
* every outcome of its channel_identity calls not told yet, oldest first, all of
  a turn's calls together; a former holder hears that its name passed on.

Told at most once: whether a part was said is recorded with the row it came from
(aiteam.storage.channel_identities), so an API restart does not repeat it, and a
hook that fails to write the note loses it. The identity shown and the outcomes told
come from the one transaction that marks them told. The rest of the prompt's notes
are ready by now and must not wait on the database for this one: with nothing due
no lock is taken, and a lock that cannot be had at once leaves the note to the next
prompt. Only validated tokens are shown from declaration arguments.
"""

from __future__ import annotations

import hashlib
import logging

from sqlalchemy.exc import OperationalError, SQLAlchemyError

from aiteam.clock import utc_now
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.repository import StorageRepository

from ._identity_note_text import render

logger = logging.getLogger(__name__)

# Outcomes listed in one note; older ones are counted, not repeated.
MAX_OUTCOMES = 5
# Longest wait for the write lock: the prompt's fetch has 1.2s in all.
LOCK_WAIT_S = 0.2
_SDK_ENTRYPOINT = "sdk-cli"
# Keep old generations valid for the host and the rest of the notice ledger.
_INTRO_VERSION = b"channel-identity-intro:v2\0"


async def identity_note(
    repo: StorageRepository, *, session_id: str, context_gen: str, entrypoint: str, language: str
) -> str:
    """The note due for this session at this prompt, or "" (and what it says is marked told)."""
    store = ChannelIdentityStore(repo.db_url)
    names_wanted = entrypoint != _SDK_ENTRYPOINT
    generation = hashlib.sha256(_INTRO_VERSION + context_gen.encode()).hexdigest()
    if not await store.note_due(session_id, generation, names_wanted=names_wanted):
        return ""
    try:
        note = await store.claim_note(session_id, generation, names_wanted=names_wanted, now=utc_now(),
                                      wait_s=LOCK_WAIT_S)
    except OperationalError as error:
        if "locked" not in str(error):
            raise
        logger.info("identity note of session %s left to the next prompt: database busy", session_id[:8])
        return ""
    if note is None or not (note.outcomes or note.names_due):
        return ""
    outcomes = note.outcomes[-MAX_OUTCOMES:]
    task_ids = set(note.identity.task_ids) if note.names_due else set()
    for call in outcomes:
        if call.details is not None:
            task_ids.update(call.details.added_task_ids, call.details.dropped_task_ids)
    titles = await _titles(repo, note.identity.project_id, task_ids)
    return render(
        note.identity, outcomes, names_due=note.names_due, titles=titles,
        older=len(note.outcomes) - len(outcomes), language=language,
    )


async def _titles(repo: StorageRepository, project_id: str, task_ids: set[str]) -> dict[str, str]:
    if not task_ids:
        return {}
    try:
        return await repo.active_task_titles(project_id, task_ids)
    except SQLAlchemyError:
        logger.warning("could not read task titles for the identity note in project %s", project_id, exc_info=True)
        return dict.fromkeys(task_ids, "")
