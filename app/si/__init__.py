"""SI: natural-language search for the Science Data Portal.

Pipeline (see :mod:`app.si.service`): guards -> LLM translation -> pydantic
validation -> safe Mongo query -> execution, with every request logged.

Layers, each independently testable:

- ``schema_config``  field/operator/collection allow-list (single source of truth)
- ``models``         the validated filter schema (``NL2FilterRequest``)
- ``validator``      raw LLM text -> validated model or errors
- ``query_builder``  validated model -> Mongo query (the ONLY place operators are created)
- ``interpretation`` validated model -> human-readable rendering
- ``providers``      LLM access (the only code that talks to an LLM)
- ``translator``     one bounded, timed-out LLM call
- ``control``/``breaker``/``guards``/``ratelimit``  kill switch, circuit breaker, abuse protection
- ``query_log``/``metrics``/``audit``  observability
"""
