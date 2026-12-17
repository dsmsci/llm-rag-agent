from copy import deepcopy

from nimbus.agent.trace import metadata
from nimbus.config import settings


def test_presets_change_only_ranking():
    base = deepcopy(settings("baseline"))
    trial = deepcopy(settings("candidate"))
    assert base["retrieval"].pop("lexical_weight") == 0
    assert trial["retrieval"].pop("lexical_weight") > 0
    assert base == trial

    baseline = metadata(config="baseline", provider="vllm")
    candidate = metadata(config="candidate", provider="vllm")
    assert baseline["fingerprint"] == candidate["fingerprint"]
    assert baseline["config_hash"] != candidate["config_hash"]
    assert baseline["fingerprint"] != metadata(provider="mock")["fingerprint"]
