"""What OS answers at the points of a session's turn: a prompt, a sub-agent's start, a denied tool call.

One judge for every host. A host's adapter turns its payload into facts (``facts``), asks
here, and writes the answer in its own output format; the host's file formats, field names
and environment stay on its side, and everything about the session arrives as an argument.
"""
