# SPDX-FileCopyrightText: 2026 db0 <db0@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regression coverage for the sponsors documentation endpoint."""

from __future__ import annotations

from typing import Any

import pytest


@pytest.mark.parametrize("document_format", ["html", "markdown"])
def test_sponsors_document_includes_stripe_sponsors(
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    document_format: str,
) -> None:
    from horde.patreon import patrons
    from horde.stripe_subs import stripe_subs

    monkeypatch.setattr(patrons, "get_sponsors", list)
    monkeypatch.setattr(
        stripe_subs,
        "get_sponsors",
        lambda: [{"name": "Stripe Sponsor", "url": "https://example.com/stripe"}],
    )

    response = client.get("/api/v2/documents/sponsors", query_string={"format": document_format})

    assert response.status_code == 200, response.get_json()
    assert "Stripe Sponsor" in response.get_json()[document_format]
