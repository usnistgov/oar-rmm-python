"""Which topic vocabulary counts as NIST's official research taxonomy.

Records carry topics from several vocabularies (``topic[].scheme``): the
official research taxonomy (``.../od/dm/nist-themes/v1.1``) and program
vocabularies such as ``nist-themes-chipsmetrology`` or
``nist-themes-additivemanufacturing``. The "Research Topics" facet and its
filter only use the official one; tags without a scheme are not counted.
"""
from typing import Any, Dict

# Matches every version and host of the official scheme
# (data.nist.gov/od/dm/nist-themes/v1.1, www.nist.gov/od/dm/nist-themes/v1.0),
# but not the program vocabularies ("nist-themes-chipsmetrology/...").
OFFICIAL_TOPIC_SCHEME_REGEX = r"/od/dm/nist-themes/v[0-9]"


def official_scheme_condition() -> Dict[str, Any]:
    """Condition on a topic's ``scheme`` (inside ``$elemMatch`` or after ``$unwind``)."""
    return {"$regex": OFFICIAL_TOPIC_SCHEME_REGEX}
