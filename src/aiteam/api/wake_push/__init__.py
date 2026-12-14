"""Wake push for channel mentions (docs/wake-native-local-design.md).

One entry (``entry.wake_on_message``), called after a message is stored, decides in
the background whom to push: ``addressing`` picks the session behind a mentioned
name. The source spec selects the delivery rules and renderer. The target's
transport delivers a Claude Code message or an unread reminder. Hook events tell
``observer`` who sent, read and waited where. A prompt-time notice fetch
confirms eligible deliveries and advances only the contiguous delivered
prefix. ``switches`` controls availability per host and ``status`` summarizes
the ledger for the settings page.
The ledger and the conversation bindings live in ``aiteam.storage.wake_push``.
"""
