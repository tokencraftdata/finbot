"""A stand-in directory for the worker wiring test: FINBOT_DIRECTORY=directory_stub:connect."""
PEOPLE = {("m_100", "a1"): {"role": "support", "groups": ["risk"], "scopes": None}}


def connect():
    return lambda tenant_id, subject: PEOPLE.get((tenant_id, subject))


def broken():
    return "not a lookup"
