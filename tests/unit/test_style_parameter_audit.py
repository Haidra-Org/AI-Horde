# SPDX-FileCopyrightText: 2026 AI Horde contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pre-deployment compatibility checks against the API's generation models."""

from __future__ import annotations

import json

import pytest
from flask import Flask

from tools.audit_style_parameters import audit_styles

pytestmark = pytest.mark.unit


def test_audit_reports_only_incompatible_ids_and_fields(app: Flask, capsys: pytest.CaptureFixture[str]) -> None:
    rows = [
        {"id": "valid", "style_type": "image", "params": {"steps": 30.0, "n": None, "loras": [{"name": "123"}]}},
        {"id": "legacy", "style_type": "image", "params": {"seed": 42, "seed_variation": None}},
        {"id": "image", "style_type": "image", "params": {"seed": 12.5, "extra_texts": [42]}},
        {"id": "text", "style_type": "text", "params": {"max_length": "private"}},
        {"id": "digits", "style_type": "image", "params": {"seed": "\u00b2"}},
    ]
    with app.test_request_context():
        assert audit_styles(json.dumps(row) for row in rows) == 3

    reports = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert reports == [
        {"id": "image", "fields": ["params.extra_texts.0", "params.seed"]},
        {"id": "text", "fields": ["params.max_length"]},
        {"id": "digits", "fields": ["params.seed"]},
        {"checked": 5, "invalid": 3, "counts": {"params.seed": 2, "params.extra_texts.0": 1, "params.max_length": 1}},
    ]
