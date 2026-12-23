"""What OS answers at the points of a session's turn: a prompt, a sub-agent's start, a denied tool call.

One judge for every host. A host's adapter turns its payload into facts (``facts``), asks
here, and writes the answer in its own output format; the host's file formats, field names
and environment stay on its side, and everything about the session arrives as an argument.
"""

from aiteam.hooks import hook_core, user_notice

# user_notice keeps the session record in files named by the session's config folder, and
# loads a hook_core of its own from beside itself, as a hook process has to. Here that has to
# be the service's, the one that knows the folder bound for the request (cc_config_scope).
user_notice._core = lambda: hook_core
