"""The living outline (FRE-2004): one document that the owner and Seshat extend over months.

The document is a set of single entries with versions, open questions and contradictions. The model
never writes the whole document. It adds, corrects, moves or retires one entry at a time, and the
program renders the document (study FRE-1986: a model that rewrites a whole notebook loses most of it).

* :mod:`personal_agent.outline.model`: the entry, the operation and their checks. No database.
* :mod:`personal_agent.outline.engine`: the rules that need the other entries. No database.
* :mod:`personal_agent.outline.render`: the pages of a read and the exports. No database.
* :mod:`personal_agent.outline.store`: Postgres. Every statement reaches an outline through its user.

Nothing of an outline goes to R2, to the knowledge graph or to an embedding call. No log line holds
the text of an entry.
"""
