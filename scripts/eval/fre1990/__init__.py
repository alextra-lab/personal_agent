"""FRE-1990 PR 2: measurement and replay scripts for the kept tool results.

Two command-line tools and their shared parts:

* ``measure_wait`` measures the wait on the turn after a tool turn, on the real local model.
* ``replay_answers`` replays the six probe conversations through the real history code and scores
  the answers of the questions.

Both tools run the real orchestrator OFFLINE, with a scripted model and fake tools that return
the stored text. They send a request to the model only through the callable that the caller
passes in. The command-line tools pass a callable that waits while Seshat works
(``polite.py``). The tests pass a fake model.

The repository holds no conversation text. The tools read the conversations from a path that the
caller names, and they write their results to a path outside the repository.
"""
