from __future__ import annotations

import base64
import json
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest

from eval_runtime import evaluation_web_grade, grade_agent_eightpapers_20261105, jev_image_assets


def _make_png(width: int, height: int, text: str = "FIG") -> bytes:
    with fitz.open() as doc:
        page = doc.new_page(width=width, height=height)
        page.insert_text((10, min(40, max(12, height - 10))), text, fontsize=16)
        return page.get_pixmap(dpi=72, alpha=False).tobytes("png")


def _make_pdf(width: int = 612, height: int = 792, text: str = "Page 1 Figure") -> bytes:
    with fitz.open() as doc:
        page = doc.new_page(width=width, height=height)
        page.insert_text((72, 100), text, fontsize=20)
        return doc.tobytes()


def _all_referenced_strings(obj) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, str):
        found.add(obj)
    elif isinstance(obj, dict):
        for val in obj.values():
            found.update(_all_referenced_strings(val))
    elif isinstance(obj, list):
        for item in obj:
            found.update(_all_referenced_strings(item))
    return found


def test_normalize_image_png_enforces_jev_dimension_bounds():
    for w, h in [(200, 150), (321, 252), (2400, 1800), (2000, 80), (80, 2000), (640, 480)]:
        raw = _make_png(w, h)
        normalized = jev_image_assets.normalize_image_png(raw)
        pix = fitz.Pixmap(normalized)
        assert jev_image_assets.MIN_IMAGE_SIDE <= pix.width <= jev_image_assets.MAX_IMAGE_SIDE
        assert jev_image_assets.MIN_IMAGE_SIDE <= pix.height <= jev_image_assets.MAX_IMAGE_SIDE
        assert not pix.alpha and pix.n == 3

    in_bounds = _make_png(640, 480)
    assert jev_image_assets.normalize_image_png(in_bounds) == in_bounds


def test_load_visual_asset_checks_path_and_sha256(tmp_path):
    assets_dir = tmp_path / "visual-assets"
    assets_dir.mkdir()
    img_bytes = _make_png(400, 350)
    img_path = assets_dir / "fig.png"
    img_path.write_bytes(img_bytes)
    good_sha = sha256(img_bytes).hexdigest()

    (tmp_path / "outside.png").write_bytes(img_bytes)
    (assets_dir / "meta.json").write_text("{}", encoding="utf-8")

    loaded = jev_image_assets.load_visual_asset(
        tmp_path, {"image_path": r"visual-assets\fig.png", "sha256": good_sha}
    )
    assert loaded is not None
    assert loaded[0] == img_path.resolve()
    assert loaded[1] == good_sha
    assert loaded[2]["format"] == "png"
    assert base64.b64decode(loaded[2]["data_base64"]).startswith(b"\x89PNG")

    assert jev_image_assets.load_visual_asset(tmp_path, {"image_path": "visual-assets/fig.png", "sha256": "0" * 64}) is None
    assert jev_image_assets.load_visual_asset(tmp_path, {"image_path": "../outside.png"}) is None
    assert jev_image_assets.load_visual_asset(tmp_path, {"image_path": "visual-assets/../outside.png"}) is None
    assert jev_image_assets.load_visual_asset(tmp_path, {"image_path": "visual-assets/meta.json"}) is None
    assert jev_image_assets.load_visual_asset(tmp_path, {"image_path": "visual-assets/missing.png"}) is None


def test_holdout_attaches_reference_pdf_and_evidence_images_and_clears_manual_review(monkeypatch, tmp_path):
    papers_dir = tmp_path / "papers"
    assets_dir = tmp_path / "visual-assets"
    papers_dir.mkdir()
    assets_dir.mkdir()

    pdf_bytes = _make_pdf(text="Figure 2 scale bar 100 um")
    pdf_path = papers_dir / "paper.pdf"
    pdf_path.write_bytes(pdf_bytes)
    pdf_sha = sha256(pdf_bytes).hexdigest()

    crop_bytes = _make_png(321, 252, text="100 um")
    crop_path = assets_dir / "crop.png"
    crop_path.write_bytes(crop_bytes)
    crop_sha = sha256(crop_bytes).hexdigest()

    reference = dict(
        checks=[dict(id="K01", expected="标尺100 um")],
        requires_original_figure=True,
        literature_evidence=[dict(document_id="doc_1", pdf_pages=[1], locator="Fig 2")],
    )
    case = dict(
        group="literature",
        question="标尺是多少？",
        reference=reference,
        holdout=dict(
            rubric=dict(weights={"key_points": 70, "evidence": 30}),
            sources={"doc_1": dict(library_relative_path="papers/paper.pdf", sha256=pdf_sha)},
        ),
    )
    result = dict(
        answer="标尺是 100 um [1]。",
        citation_validation=dict(available_records=[dict(ref="[1]")]),
        evidence=[
            dict(
                ref="[1]",
                kind="source_image",
                content=dict(asset=dict(document_id="doc_1", page=1, image_path="visual-assets/crop.png", sha256=crop_sha)),
            )
        ],
        tool_calls=[
            dict(
                request=dict(tool="view_image", document_id="doc_1", asset_id="img_1"),
                status="completed",
                result={"ok": True},
                model_delivery=dict(status="delivered", messages=[dict(content=[dict(type="image_url")])]),
            )
        ],
    )

    captured = {}

    def fake_decisions(config, request, post):
        captured["request"] = request
        return {"model": "typesafe/jev-1.14"}, {
            "point_K01": {"choice": "full"},
            "evidence": {"choice": "full"},
            "material_error": {"choice": "no"},
        }

    monkeypatch.setattr(evaluation_web_grade, "request_decisions", fake_decisions)
    grade = evaluation_web_grade.grade(
        dict(case=case, result=result, library=str(tmp_path)),
        SimpleNamespace(model="typesafe/jev-1.14"),
    )

    req = captured["request"]
    assert "assets" in req and len(req["assets"]) == 2
    refs_in_state = _all_referenced_strings(req["state"])
    assert set(req["assets"]) <= refs_in_state
    assert "You cannot verify image pixels" not in req["state"]["policy"]
    assert "Inspect the attached figure pixels directly" in req["state"]["policy"]
    assert len(req["state"]["paper_page_images"]) == 1
    assert req["state"]["evidence"][0]["image_asset_ref"] in req["assets"]
    # Verify normalized asset pixel bounds
    for asset_payload in req["assets"].values():
        assert asset_payload["format"] == "png"
        pix = fitz.Pixmap(base64.b64decode(asset_payload["data_base64"]))
        assert jev_image_assets.MIN_IMAGE_SIDE <= pix.width <= jev_image_assets.MAX_IMAGE_SIDE
        assert jev_image_assets.MIN_IMAGE_SIDE <= pix.height <= jev_image_assets.MAX_IMAGE_SIDE

    assert grade["score"] == 100
    assert grade["metrics"]["strict_pass"] is True
    assert grade["metrics"]["figure_needs_manual_review"] is False
    assert grade["metrics"]["original_figure_delivered"] is True
    assert grade["metrics"]["judge_attached_images"] == 2


def test_holdout_without_images_omits_assets_and_keeps_fail_closed_manual_review(monkeypatch):
    reference = dict(checks=[dict(id="K01", expected="check")], requires_original_figure=True, literature_evidence=[])
    case = dict(
        group="literature",
        question="Assess figure.",
        reference=reference,
        holdout=dict(rubric=dict(weights={"key_points": 70, "evidence": 30}), sources={}),
    )
    result = dict(
        answer="answer",
        tool_calls=[
            dict(
                request=dict(tool="view_image"),
                status="completed",
                result={"ok": True},
                model_delivery=dict(status="delivered", messages=[dict(content=[dict(type="image_url")])]),
            )
        ],
    )
    captured = {}

    def fake_decisions(config, request, post):
        captured["request"] = request
        return {"model": "typesafe/jev-1.14"}, {
            "point_K01": {"choice": "full"},
            "evidence": {"choice": "full"},
            "material_error": {"choice": "no"},
        }

    monkeypatch.setattr(evaluation_web_grade, "request_decisions", fake_decisions)
    grade = evaluation_web_grade.grade(dict(case=case, result=result), SimpleNamespace(model="typesafe/jev-1.14"))

    assert "assets" not in captured["request"]
    assert "You cannot verify image pixels." in captured["request"]["state"]["policy"]
    assert grade["metrics"]["figure_needs_manual_review"] is True
    assert grade["metrics"]["strict_pass"] is None
    assert grade["metrics"]["judge_attached_images"] == 0


def test_holdout_prioritizes_reference_pdf_pages_under_asset_cap(monkeypatch, tmp_path):
    papers_dir = tmp_path / "papers"
    assets_dir = tmp_path / "visual-assets"
    papers_dir.mkdir()
    assets_dir.mkdir()

    pdf_bytes = _make_pdf()
    (papers_dir / "paper.pdf").write_bytes(pdf_bytes)
    pdf_sha = sha256(pdf_bytes).hexdigest()

    evidence = []
    avail = []
    for i in range(1, jev_image_assets.MAX_ASSETS_PER_REQUEST + 4):
        raw = _make_png(350, 350, text=f"img-{i}")
        name = f"img_{i}.png"
        (assets_dir / name).write_bytes(raw)
        ref = f"[{i}]"
        avail.append(dict(ref=ref))
        evidence.append(
            dict(
                ref=ref,
                kind="source_image",
                content=dict(asset=dict(document_id="doc_1", page=1, image_path=f"visual-assets/{name}", sha256=sha256(raw).hexdigest())),
            )
        )

    case = dict(
        group="literature",
        question="Q",
        reference=dict(
            checks=[dict(id="K01", expected="ok")],
            requires_original_figure=True,
            literature_evidence=[dict(document_id="doc_1", pdf_pages=[1], locator="Fig")],
        ),
        holdout=dict(
            rubric=dict(weights={"key_points": 70, "evidence": 30}),
            sources={"doc_1": dict(library_relative_path="papers/paper.pdf", sha256=pdf_sha)},
        ),
    )
    result = dict(answer="ans", citation_validation=dict(available_records=avail), evidence=evidence, tool_calls=[])
    captured = {}

    def fake_decisions(config, request, post):
        captured["request"] = request
        return {"model": "typesafe/jev-1.14"}, {
            "point_K01": {"choice": "full"},
            "evidence": {"choice": "full"},
            "material_error": {"choice": "no"},
        }

    monkeypatch.setattr(evaluation_web_grade, "request_decisions", fake_decisions)
    evaluation_web_grade.grade(dict(case=case, result=result, library=str(tmp_path)), SimpleNamespace(model="typesafe/jev-1.14"))

    req = captured["request"]
    assert len(req["assets"]) == jev_image_assets.MAX_ASSETS_PER_REQUEST
    assert req["state"]["paper_page_images"][0]["image_asset_ref"] in req["assets"]
    assert set(req["assets"]) <= _all_referenced_strings(req["state"])


def test_mixed_regression_attaches_and_deduplicates_source_images(monkeypatch, tmp_path):
    assets_dir = tmp_path / "visual-assets"
    assets_dir.mkdir()
    img = _make_png(400, 360)
    (assets_dir / "chart.png").write_bytes(img)
    good_sha = sha256(img).hexdigest()

    case = dict(
        id="MIX-IMG",
        group="mixed",
        question="Compare chart and SQL.",
        reference=dict(checks=["chart trend"]),
    )
    result = dict(
        answer="Trend increases [1][2].",
        citation_validation=dict(available_records=[dict(ref="[1]"), dict(ref="[2]"), dict(ref="[3]")]),
        evidence=[
            dict(ref="[1]", kind="source_image", content=dict(asset=dict(image_path="visual-assets/chart.png", sha256=good_sha))),
            dict(ref="[2]", kind="source_image", content=dict(asset=dict(image_path="visual-assets/chart.png", sha256=good_sha))),
            dict(ref="[3]", kind="source_image", content=dict(asset=dict(image_path="visual-assets/chart.png", sha256="bad"))),
        ],
        tool_calls=[],
    )
    captured = {}

    def fake_decisions(config, request, post, allow_auxiliary_inconsistency=False):
        captured["request"] = request
        return {"model": "typesafe/jev-1.14"}, {key: {"choice": "full"} for key in request["questions"]}

    monkeypatch.setattr(evaluation_web_grade, "request_decisions", fake_decisions)
    grade = evaluation_web_grade.grade(
        dict(case=case, result=result, library=str(tmp_path)),
        SimpleNamespace(model="typesafe/jev-1.14"),
    )

    req = captured["request"]
    assert len(req["assets"]) == 1
    assert req["state"]["evidence"][0]["image_asset_ref"] == req["state"]["evidence"][1]["image_asset_ref"]
    assert "image_asset_ref" not in req["state"]["evidence"][2]
    assert set(req["assets"]) <= _all_referenced_strings(req["state"])
    assert grade["metrics"]["judge_attached_images"] == 1


def test_eightpapers_literature_prepare_attaches_source_image_and_pdf_page(tmp_path):
    pack = tmp_path / "pack"
    library = tmp_path / "library"
    (pack).mkdir()
    (library / "papers").mkdir(parents=True)
    (library / "visual-assets").mkdir(parents=True)

    pdf_bytes = _make_pdf(text="Fig 3 trend")
    (library / "papers" / "p1.pdf").write_bytes(pdf_bytes)
    pdf_sha = sha256(pdf_bytes).hexdigest()

    crop_bytes = _make_png(380, 340, text="Fig 3")
    (library / "visual-assets" / "fig3.png").write_bytes(crop_bytes)
    crop_sha = sha256(crop_bytes).hexdigest()

    sources = [dict(id="P1", document_id="doc_p1", title="Paper 1", library_relative_path="papers/p1.pdf", sha256=pdf_sha)]
    (pack / "sources.json").write_text(json.dumps(sources), encoding="utf-8")
    (pack / "rubric.json").write_text(json.dumps({"version": "test"}), encoding="utf-8")

    case = dict(
        id="FS8-IMG",
        group="single",
        question="What does Fig 3 show?",
        tool_expectation="Inspect figure.",
        reference_answer="Trend shown in Fig 3.",
        key_points=["Reports Fig 3 trend"],
        critical_errors=[],
        grading_notes="",
        evidence=[dict(document="P1", pages=[1])],
    )
    result = dict(
        answer="Fig 3 shows an increasing trend [1].",
        citation_validation=dict(available_records=[dict(ref="[1]")]),
        evidence=[
            dict(
                ref="[1]",
                kind="source_image",
                content=dict(asset=dict(document_id="doc_p1", page=1, image_path="visual-assets/fig3.png", sha256=crop_sha)),
            )
        ],
    )
    saved = grade_agent_eightpapers_20261105.prepare(
        case, SimpleNamespace(model="typesafe/jev-1.14"), result=result, pack=pack, library=library
    )
    req = saved["request"]
    assert "assets" in req and len(req["assets"]) == 2
    refs_in_state = _all_referenced_strings(req["state"])
    assert set(req["assets"]) <= refs_in_state
    assert "ATTACHED ORIGINAL FIGURE IMAGE" in req["state"]["candidate"]["citations"][0]["text"]
    assert req["state"]["candidate"]["citations"][0]["image_asset_ref"] in req["assets"]
    assert req["state"]["candidate"]["available_context"]["texts"][0]["image_asset_ref"] in req["assets"]
    assert req["state"]["paper_page_images"][0]["image_asset_ref"] in req["assets"]
    assert "Inspect attached image pixels directly" in req["state"]["policy"]["evidence"]
