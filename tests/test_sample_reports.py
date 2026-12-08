import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_generator():
    spec = importlib.util.spec_from_file_location(
        "generate_samples", ROOT / "docs" / "samples" / "generate_samples.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_sample_report_builds_and_renders():
    gen = _load_generator()
    assert len(gen.REPORTS) == 13
    for name, build in gen.REPORTS.items():
        html = gen.renderer.render_report(build())
        assert "<html" in html.lower(), name
        assert (ROOT / "docs" / "samples" / f"{name}.html").exists(), name
        assert (ROOT / "docs" / "images" / "reports" / f"{name}.png").exists(), name


def test_sample_data_uses_placeholder_subscription_only():
    for path in (ROOT / "docs" / "samples").glob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert "00000000-0000-0000-0000-000000000000" in text, path.name
        assert not re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}\b", text.replace("chart.js@", "")), path.name


def test_committed_samples_match_the_generator():
    """A renderer, adapter or helper change must be followed by regenerating the samples."""
    gen = _load_generator()
    stale = [
        name for name in gen.REPORTS
        if (ROOT / "docs" / "samples" / f"{name}.html").read_text(encoding="utf-8")
        != gen.sample_html(name)
    ]
    assert not stale, f"run `python docs/samples/generate_samples.py`; stale samples: {stale}"


def _maturity(score):
    return "run" if score >= 80 else "walk" if score >= 50 else "crawl"


def test_sample_scorecards_follow_the_documented_score_and_maturity_rules():
    """docs/REPORTS.md: score = share of known KPIs that pass; Run >= 80, Walk >= 50, else Crawl."""
    gen = _load_generator()

    monthly = {metric["label"]: metric for metric in gen.REPORTS["monthly-review"]()["metrics"]}
    passed, known = map(int, re.match(r"(\d+) of (\d+)$", monthly["KPIs passing"]["value"]).groups())
    score = round(100.0 * passed / known, 1)
    assert monthly["FinOps score"]["value"] == f"{score}%"
    assert monthly["FinOps score"]["detail"] == f"Maturity: {_maturity(score)}"

    executive = {metric["label"]: metric for metric in gen.REPORTS["executive-value"]()["metrics"]}
    share = float(re.match(r"([\d.]+)% of scored KPIs pass$", executive["FinOps maturity"]["detail"]).group(1))
    assert executive["FinOps maturity"]["value"].casefold() == _maturity(share)

    card = gen.scorecard_result()
    assert card["score_pct"] == round(100.0 * card["counts"]["pass"] / (
        card["counts"]["pass"] + card["counts"]["warn"] + card["counts"]["fail"]), 1)
