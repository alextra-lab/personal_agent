"""FRE-2001: measure the message passage search of ``search_memory`` against the test Neo4j.

``run`` loads the invented conversations of a study folder and foreign text into the TEST Neo4j
(never production), runs the real search function for every question, and compares it with the
plain word ranking over everything (``baseline``). The repository holds no conversation text: the
caller names the folder, and the result files go outside the repository.
"""
