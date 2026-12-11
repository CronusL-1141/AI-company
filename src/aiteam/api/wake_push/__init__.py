"""Wake push: a stored channel mention wakes the idle session it names (docs/wake-layer-relocation-design.md).

One entry (``entry.wake_on_message``), called after a message is stored, decides in
the background whom to push: ``addressing`` picks the session behind a mentioned
name, ``policy`` holds a push back (merging, waits, budget), and the transport of
the target's host (``registry.TRANSPORTS``) delivers a note made only of the
channel name and the unread count. ``observer`` records from hook events and the
prompt-time notice fetch who sent, read and waited where, and whether a pushed
session took its turn; ``switches`` holds the two per-host switches and whether
this process can push at all; ``status`` sums the ledger up for the settings page.
The ledger and the conversation bindings live in ``aiteam.storage.wake_push``.
"""
