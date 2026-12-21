"""Missing observations and mixed timestamps must not produce derived numbers."""

from copy import deepcopy
from typing import Any
from uuid import uuid4

from app.creator_studio.metrics_profile import metrics_profile


def test_ratios_require_matching_observations_and_positive_reach() -> None:
    identity: dict[str, Any] = {
        "content_id": str(uuid4()),
        "statistical_facts": [
            {
                "id": str(uuid4()),
                "name": name,
                "value": value,
                "observed_at": "2026-11-10T10:00:00+00:00",
                "horizon": "current_observation_not_comparable",
            }
            for name, value in (("reach", "100"), ("saves", "0"), ("shares", "5"))
        ],
    }
    profile = metrics_profile(identity)
    assert profile["observations"]["ratios"] == {
        "saves_per_reach_percent": "0",
        "shares_per_reach_percent": "5",
    }
    mixed = deepcopy(identity)
    mixed["statistical_facts"][0]["observed_at"] = "2026-11-10T11:00:00+00:00"
    assert metrics_profile(mixed)["observations"]["ratios"] == {}
    zero = deepcopy(identity)
    zero["statistical_facts"][0]["value"] = "0"
    assert metrics_profile(zero)["observations"]["ratios"] == {}
    assert (
        metrics_profile({"content_id": str(uuid4()), "statistical_facts": []})["statistical_facts"]
        == []
    )
