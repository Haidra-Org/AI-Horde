# SPDX-FileCopyrightText: 2026 AI Horde contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Check a JSON Lines export of style IDs, types and params without opening the database."""

from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Iterable

from flask import Flask
from werkzeug.exceptions import BadRequest

from horde.apis.apiv2 import api, blueprint
from horde.apis.v2.kobold import text_parameters
from horde.apis.v2.stable import image_parameters


def audit_styles(rows: Iterable[str]) -> int:
    """Report incompatible style IDs and field counts without printing submitted values.

    Args:
        rows: One JSON object per line with id, style_type and params from the styles table.

    Returns:
        The number of incompatible rows.
    """
    contracts = {"image": image_parameters, "text": text_parameters}
    counts: Counter[str] = Counter()
    checked = invalid = 0
    for checked, line in enumerate(rows, start=1):
        row = json.loads(line)
        contract = contracts.get(row["style_type"])
        if contract is None:
            fields = ["style_type"]
        elif not isinstance(row["params"], dict):
            fields = ["params"]
        else:
            try:
                contract.prepare_style(row["params"], api)
            except BadRequest as error:
                fields = sorted(getattr(error, "data", {}).get("errors", {}))
                if not fields:
                    fields = ["params.seed" if getattr(error, "rc", None) == "BadSeed" else "params"]
            else:
                continue
        invalid += 1
        counts.update(fields)
        print(json.dumps({"id": row["id"], "fields": fields}))
    print(json.dumps({"checked": checked, "invalid": invalid, "counts": counts}))
    return invalid


if __name__ == "__main__":
    # RESTX needs the application's schema registry, without starting database or background services.
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    with app.test_request_context():
        sys.exit(int(audit_styles(sys.stdin) > 0))
