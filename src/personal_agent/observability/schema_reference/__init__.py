"""Generated schema reference of the telemetry sources, and its scheduled check (FRE-1897).

One versioned file (``config/schema_reference/telemetry_schema_reference.yaml``) lists, for each data source, the
field names, their types and the values of the fields that hold a small closed set. A script
writes it from the live schema (``scripts/monitors/generate_schema_reference.py``). A scheduled
check in the brainstem compares the file with the live schema and writes the differences to the
``agent-monitors-schema-reference-*`` indices.

Modules:

* :mod:`~personal_agent.observability.schema_reference.policy`: which fields may list values, and
  the personal-data screen. Read this first: it is the rule.
* :mod:`~personal_agent.observability.schema_reference.reference`: the file model and its YAML form.
* :mod:`~personal_agent.observability.schema_reference.collect`: reads the live schema.
* :mod:`~personal_agent.observability.schema_reference.drift`: compares file and live schema.
"""
