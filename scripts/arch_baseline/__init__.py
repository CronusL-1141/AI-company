"""Re-runnable baseline measurements: the appendices of the architecture baseline report as scripts.

Run ``python3 scripts/arch_baseline <section> [--json] [--out DIR]``; each section
prints the report's table for it in Markdown. ``all`` runs the light sections;
the heavy ones (marked in ``--help``) go through testlock one at a time, e.g.
``testlock run --site local -- python3 scripts/arch_baseline db --out DIR``.
``summary --from DIR`` then composes the first page from the saved results.

Everything here only reads: the database is opened read-only, the API is never
started or called, and the hook benchmark runs against a stand-in on a random port.
"""
