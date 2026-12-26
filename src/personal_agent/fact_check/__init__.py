"""The facts check of an answer (FRE-2011): an aid for the person, not a verdict.

After an answer is complete, a background job picks up to 3 checkable statements, searches the web for
each one, and a judge marks it ``confirmed``, ``wrong``, ``unclear``, ``values_differ`` or ``no_source``.
The method comes from the study of FRE-2009 and is fixed: see ``docs/reference/FACT_CHECK.md``.

Modules:

* :mod:`~personal_agent.fact_check.quote`: the position of a quote in the stored answer.
* :mod:`~personal_agent.fact_check.typerule`: a quantity with a tolerance never turns red.
* :mod:`~personal_agent.fact_check.rule`: the thresholds and the verdict.
* :mod:`~personal_agent.fact_check.passages`: the archive filter and the choice of passages.
* :mod:`~personal_agent.fact_check.pipeline`: the steps of one answer, with injected model and search.
* :mod:`~personal_agent.fact_check.slm`: the calls to the local model server.
* :mod:`~personal_agent.fact_check.store`: the Postgres rows.
* :mod:`~personal_agent.fact_check.runner`: the background worker.
"""
