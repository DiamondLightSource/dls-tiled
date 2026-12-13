"""A small authz data document, in the shape OPA's bundle serves it."""

DATA = {
    "beamlines": {"i22": {"sessions": [1, 2]}, "p46": {"sessions": [3]}},
    "proposals": {
        "12345": {"sessions": {"1": 1, "2": 2}},
        "67890": {"sessions": {"1": 3}},
    },
    "sessions": {
        "1": {"beamline": "i22", "proposal_number": 12345, "visit_number": 1},
        "2": {"beamline": "i22", "proposal_number": 12345, "visit_number": 2},
        "3": {"beamline": "p46", "proposal_number": 67890, "visit_number": 1},
    },
    "admin": {"i22_admin": ["i22"]},
    "subjects": {
        "admin": {"permissions": ["super_admin"], "proposals": [], "sessions": []},
        "alice": {"permissions": [], "proposals": [], "sessions": [1]},
        "bob": {"permissions": [], "proposals": [67890], "sessions": []},
        "carol": {"permissions": ["i22_admin"], "proposals": [], "sessions": []},
        "dave": {"permissions": [], "proposals": [], "sessions": []},
    },
}
