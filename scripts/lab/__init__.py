"""The model lab (FRE-2040): a shared core and one small driver for each experiment.

``scripts/lab/core`` holds the parts that every experiment needs: the event log, the wire
forms of the two local models, the control files, the file folders of the models and the
pattern score. ``scripts/lab/two_models`` is driver 1, the two-model experiment.

Run data lives outside the repository, in a run folder that the caller names.
"""
