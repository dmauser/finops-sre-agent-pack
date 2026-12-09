"""Layer-1 unit tests for the finops-for-ai skill (offline, deterministic)."""

import importlib.util
from pathlib import Path

_PATH = (
    Path(__file__).resolve().parent.parent
    / "plugins"
    / "finops"
    / "skills"
    / "finops-for-ai"
    / "attribute.py"
)
_spec = importlib.util.spec_from_file_location("attribute", _PATH)
attribute = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(attribute)

attribute_ai_costs = attribute.attribute_ai_costs

AOAI_ID = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.CognitiveServices/accounts/myaoai"
FOUNDRY_ID = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.CognitiveServices/accounts/myfoundry"
ML_ID = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.MachineLearningServices/workspaces/myml"


def _line(cost, *, consumed="Microsoft.CognitiveServices", cat="Azure OpenAI",
          sub="", name="", rid=AOAI_ID, date="2026-07-15"):
    return {
        "cost": cost,
        "consumedService": consumed,
        "meterCategory": cat,
        "meterSubCategory": sub,
        "meterName": name,
        "resourceId": rid,
        "date": date,
    }


def test_empty_input_is_all_zero_not_error():
    out = attribute_ai_costs([])
    assert out["total_ai_usd"] == 0.0
    assert out["resource_count"] == 0
    assert out["by_resource"] == []
    assert out["by_model"] == []
    assert out["hints"] == []
    assert out["as_of"] is None


def test_none_input_is_safe():
    out = attribute_ai_costs(None)
    assert out["total_ai_usd"] == 0.0


def test_foundry_aiservices_token_spend_is_counted():
    # An OpenAI model deployed in a Foundry (kind=AIServices) account still bills under
    # Microsoft.CognitiveServices with a token meter — it MUST be captured.
    items = [
        _line(100.0, cat="Cognitive Services", sub="gpt-4o",
              name="gpt-4o-0513 Inp glbl Tokens", rid=FOUNDRY_ID),
    ]
    out = attribute_ai_costs(items)
    assert out["total_ai_usd"] == 100.0
    assert out["by_meter_type"][0]["meter_type"] == "model_token"
    assert out["by_model"][0]["model"] == "gpt-4o"
    assert out["by_service_family"][0]["service_family"] == "Cognitive Services / OpenAI"


def test_kind_gating_would_not_drop_foundry():
    # Same data as above but assert the resource shows up regardless of kind label.
    out = attribute_ai_costs(
        [_line(50.0, name="gpt-4o Tokens", rid=FOUNDRY_ID)],
        resource_kinds={FOUNDRY_ID: "AIServices"},
    )
    assert out["by_resource"][0]["kind"] == "AIServices"
    assert out["by_resource"][0]["monthly_usd"] == 50.0


def test_machine_learning_compute_included():
    out = attribute_ai_costs([
        _line(200.0, consumed="Microsoft.MachineLearningServices", cat="Azure Machine Learning",
              name="Compute Instance vCPU", rid=ML_ID),
    ])
    assert out["total_ai_usd"] == 200.0
    assert out["by_service_family"][0]["service_family"] == "Machine Learning"
    assert out["by_meter_type"][0]["meter_type"] == "compute"


def test_non_ai_line_is_ignored():
    out = attribute_ai_costs([
        _line(100.0, name="gpt-4o Tokens"),
        _line(999.0, consumed="Microsoft.Compute", cat="Virtual Machines", name="D2s v5"),
    ])
    assert out["total_ai_usd"] == 100.0
    assert out["resource_count"] == 1


def test_meter_type_split_token_vs_compute_vs_other():
    out = attribute_ai_costs([
        _line(60.0, name="gpt-4o Inp glbl Tokens"),           # model_token
        _line(30.0, cat="Cognitive Services", sub="Speech",
              name="Speech to Text Standard", rid=FOUNDRY_ID),  # other_cognitive
        _line(10.0, consumed="Microsoft.MachineLearningServices",
              name="Compute vCPU", rid=ML_ID),                 # compute
    ])
    by_type = {r["meter_type"]: r["monthly_usd"] for r in out["by_meter_type"]}
    assert by_type["model_token"] == 60.0
    assert by_type["other_cognitive"] == 30.0
    assert by_type["compute"] == 10.0


def test_model_parsed_from_subcategory_preferred():
    out = attribute_ai_costs([
        _line(10.0, sub="gpt-4o-mini", name="something Tokens"),
    ])
    assert out["by_model"][0]["model"] == "gpt-4o-mini"


def test_model_parsed_from_meter_name_when_no_subcategory():
    out = attribute_ai_costs([
        _line(10.0, sub="", name="text-embedding-3-large Tokens"),
    ])
    assert out["by_model"][0]["model"] == "text-embedding-3-large"


def test_model_costs_aggregate_across_resources():
    out = attribute_ai_costs([
        _line(10.0, sub="gpt-4o", name="gpt-4o Tokens", rid=AOAI_ID),
        _line(15.0, sub="gpt-4o", name="gpt-4o Tokens", rid=FOUNDRY_ID),
    ])
    row = out["by_model"][0]
    assert row["model"] == "gpt-4o"
    assert row["monthly_usd"] == 25.0
    assert row["resource_count"] == 2


def test_concentration_hint_fires_when_one_model_dominates():
    out = attribute_ai_costs([
        _line(900.0, sub="gpt-4o", name="gpt-4o Tokens"),
        _line(100.0, sub="gpt-4o-mini", name="gpt-4o-mini Tokens"),
    ])
    types = {h["type"] for h in out["hints"]}
    assert "model_concentration" in types


def test_commitment_hint_fires_on_high_steady_spend():
    out = attribute_ai_costs([
        _line(1500.0, sub="gpt-4o", name="gpt-4o Tokens"),
    ])
    types = {h["type"] for h in out["hints"]}
    assert "commitment_opportunity" in types


def test_compute_no_tokens_verify_hint():
    out = attribute_ai_costs([
        _line(300.0, consumed="Microsoft.MachineLearningServices",
              name="Managed Online Endpoint vCPU", rid=ML_ID),
    ])
    types = {h["type"] for h in out["hints"]}
    assert "compute_no_tokens_verify" in types


def test_top_drivers_ranked_and_capped():
    items = [_line(float(i), sub=f"m{i}", name=f"m{i} Tokens",
                   rid=f"{AOAI_ID}{i}") for i in range(1, 15)]
    out = attribute_ai_costs(items)
    assert len(out["top_drivers"]) == 10
    costs = [d["monthly_usd"] for d in out["top_drivers"]]
    assert costs == sorted(costs, reverse=True)
    assert costs[0] == 14.0


def test_as_of_is_max_date():
    out = attribute_ai_costs([
        _line(1.0, name="gpt-4o Tokens", date="2026-07-10"),
        _line(1.0, name="gpt-4o Tokens", date="2026-07-15"),
    ])
    assert out["as_of"] == "2026-07-15"


def test_token_direction_and_deployment_type_split():
    out = attribute_ai_costs([
        _line(100.0, sub="gpt-4o", name="gpt-4o-0513 Inp glbl Tokens"),
        _line(20.0, sub="gpt-4o", name="gpt-4o-0513 cached Inp glbl Tokens"),
        _line(5.0, sub="gpt-5.6", name="gpt-5.6 cache write Inp DZ Tokens"),
        _line(50.0, sub="gpt-4o", name="gpt-4o-0513 Outp Data Zone Tokens"),
        _line(10.0, sub="gpt-4o", name="gpt-4o-0513 Batch Inp glbl Tokens"),
    ])
    by_dir = {r["token_direction"]: r["monthly_usd"] for r in out["by_token_direction"]}
    assert by_dir == {"input": 110.0, "cached_input": 20.0, "cache_write": 5.0, "output": 50.0}
    by_dep = {r["deployment_type"]: r["monthly_usd"] for r in out["by_deployment_type"]}
    assert by_dep == {"global": 120.0, "data_zone": 55.0, "batch": 10.0}


def test_unknown_meters_stay_unspecified_and_suppress_meter_based_hints():
    out = attribute_ai_costs([_line(5000.0, sub="gpt-4o", name="gpt-4o Tokens")])
    assert out["by_token_direction"] == [
        {"token_direction": "unspecified", "monthly_usd": 5000.0, "pct": 100.0}
    ]
    types = {h["type"] for h in out["hints"]}
    assert not types & {"prompt_caching_verify", "context_heavy_input", "batch_candidate"}


def test_prompt_caching_and_context_heavy_hints():
    out = attribute_ai_costs([
        _line(900.0, sub="gpt-4o", name="gpt-4o Inp glbl Tokens"),
        _line(100.0, sub="gpt-4o", name="gpt-4o Outp glbl Tokens"),
    ])
    hints = {h["type"]: h for h in out["hints"]}
    assert hints["prompt_caching_verify"]["monthly_usd"] == 900.0
    assert hints["context_heavy_input"]["target"] == "gpt-4o"
    assert hints["batch_candidate"]["monthly_usd"] == 1000.0


def test_healthy_cache_share_and_batch_usage_suppress_hints():
    out = attribute_ai_costs([
        _line(300.0, sub="gpt-4o", name="gpt-4o Inp glbl Tokens"),
        _line(200.0, sub="gpt-4o", name="gpt-4o cached Inp glbl Tokens"),
        _line(400.0, sub="gpt-4o", name="gpt-4o Outp glbl Tokens"),
        _line(100.0, sub="gpt-4o", name="gpt-4o Batch Inp glbl Tokens"),
    ])
    types = {h["type"] for h in out["hints"]}
    assert not types & {"prompt_caching_verify", "context_heavy_input", "batch_candidate"}


def test_fine_tune_hosting_is_compute_with_specific_hint():
    out = attribute_ai_costs([
        _line(250.0, cat="Azure OpenAI", sub="gpt-4o-mini-ft",
              name="gpt-4o-mini-2024-07-18 FT Hosting Hours", rid=FOUNDRY_ID),
    ])
    assert out["by_meter_type"][0]["meter_type"] == "compute"
    types = [h["type"] for h in out["hints"]]
    assert "fine_tune_hosting_verify" in types
    assert "compute_no_tokens_verify" not in types


def test_project_tag_attribution_only_when_tag_present():
    untagged = attribute_ai_costs([_line(10.0, name="gpt-4o Tokens")])
    assert untagged["by_project"] == []

    tagged = _line(30.0, name="gpt-4o Tokens")
    tagged["tags"] = {"Project": "support-bot"}
    out = attribute_ai_costs([tagged, _line(10.0, name="gpt-4o Tokens")])
    by_project = {r["project"]: r["monthly_usd"] for r in out["by_project"]}
    assert by_project == {"support-bot": 30.0, "(untagged)": 10.0}


def test_security_and_networking_addons_are_platform_not_model_or_compute():
    # Live lab: Defender for AI Services bills per token and was filed as model_token; a Foundry
    # hub's managed-network private endpoint and DNS zone were filed as ML compute.
    rows = [
        _line(1.10, sub="Azure OpenAI GPT5", name="gpt 5 inp glbl Tokens"),
        _line(0.06, cat="Microsoft Defender for AI Services", sub="Microsoft Defender for AI Services",
              name="Standard Tokens"),
        _line(21.38, consumed="Microsoft.MachineLearningServices", cat="Virtual Network",
              sub="", name="Standard Private Endpoint", rid=ML_ID),
        _line(0.38, consumed="Microsoft.MachineLearningServices", cat="Azure DNS",
              sub="", name="Private DNS Zone", rid=ML_ID),
    ]
    out = attribute_ai_costs(rows)
    types = {r["meter_type"]: r["monthly_usd"] for r in out["by_meter_type"]}
    assert types == {"platform": 21.82, "model_token": 1.1}
    assert all("Defender" not in m["model"] for m in out["by_model"])
    hint = next(h for h in out["hints"] if h["target"] == "myml")
    assert hint["type"] == "compute_no_tokens_verify"
    assert "security/networking" in hint["detail"]


def test_one_account_billed_under_two_casings_is_one_resource():
    # v0.4.4 regression: the two casings were reported as two resources of $600 each.
    out = attribute_ai_costs([_line(600.0, rid=AOAI_ID), _line(600.0, rid=AOAI_ID.upper())])
    assert out["resource_count"] == 1
    assert [row["monthly_usd"] for row in out["by_resource"]] == [1200.0]
