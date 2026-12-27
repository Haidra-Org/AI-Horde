# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later


from flask_restx import reqparse

import horde.apis.limiter_api as lim
from horde.apis.v2.kobold import models, parsers, text_style_contract_vocabulary
from horde.apis.v2.styles import (
    STYLE_CREATE_METHODS,
    STYLE_CREATE_WINDOW_RATE_LIMIT,
    STYLE_MODIFY_METHODS,
    SingleStyleTemplate,
    SingleStyleTemplateGet,
    StyleContractArgs,
    StyleTemplate,
    api,
    request_carries_a_user_key,
)
from horde.classes.base.style_contract import StyleContractVocabulary
from horde.flask import cache
from horde.limiter import limiter
from horde.logger import logger
from horde.validation import ParamValidator


class TextStyleContractArgs(StyleContractArgs):
    """Supplies the text params vocabulary to the shared contract argument handling."""

    parameter_fields = models.input_model_generation_payload.resolved

    def validate_parameters(self, validator: ParamValidator) -> None:
        """Check the text parameters and prompt and collect warnings.

        Args:
            validator: The validator for the proposed style.
        """
        self.warnings = validator.validate_text_params()
        validator.check_for_special()
        validator.validate_text_prompt(validator.prompt)

    def style_contract_vocabulary(self) -> StyleContractVocabulary:
        """Return what a text style's parameter policy may talk about.

        Returns:
            The text vocabulary.
        """
        return text_style_contract_vocabulary()


## Styles
class TextStyle(TextStyleContractArgs, StyleTemplate):
    gentype = "text"

    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    get_parser.add_argument(
        "sort",
        required=False,
        default="popular",
        type=str,
        help="How to sort returned styles. 'popular' sorts by usage and 'age' sorts by date added.",
        location="args",
    )
    get_parser.add_argument(
        "page",
        required=False,
        default=1,
        type=int,
        help="Which page of results to return. Each page has 25 styles.",
        location="args",
    )
    get_parser.add_argument(
        "tag",
        required=False,
        type=str,
        help="If included, will only return styles with this tag",
        location="args",
    )
    get_parser.add_argument(
        "model",
        required=False,
        type=str,
        help="If included, will only return styles using this model",
        location="args",
    )

    @logger.catch(reraise=True)
    @cache.cached(timeout=1, query_string=True)
    @api.expect(get_parser)
    # skip_none is off on every route that serves a style: parameter_policy and template_fields
    # are always present in the response, as null when the style declares neither, so a client
    # sees the same shape either way.
    @api.marshal_with(
        models.response_model_style,
        code=200,
        description="Lists text styles information",
        as_list=True,
    )
    def get(self):
        """Retrieves information about all text styles
        Can be filtered based on model or tags
        """
        self.args = self.get_parser.parse_args()
        return super().get()

    decorators = [
        limiter.limit(
            limit_value=STYLE_CREATE_WINDOW_RATE_LIMIT,
            key_func=lim.get_request_path,
            methods=STYLE_CREATE_METHODS,
        ),
        limiter.limit(
            limit_value=lim.get_request_2sec_limit_per_ip,
            key_func=lim.get_request_path,
            methods=STYLE_CREATE_METHODS,
        ),
    ]

    @api.expect(parsers.style_parser, models.input_model_style, validate=True)
    @api.marshal_with(
        models.response_model_styles_post,
        code=200,
        description="Style Added",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_validation_errors)
    @api.response(401, "Invalid API Key", models.response_model_error)
    def post(self):
        """Creates a new text style"""
        return super().post()


class SingleTextStyle(TextStyleContractArgs, SingleStyleTemplate):
    gentype = "text"

    @cache.cached(timeout=30, unless=request_carries_a_user_key)
    @api.expect(SingleStyleTemplateGet.get_parser)
    @api.marshal_with(
        models.response_model_style,
        code=200,
        description="Lists text styles information",
        as_list=False,
    )
    def get(self, style_id):
        """Displays information about a single text style."""
        return super().get_through_id(style_id)

    decorators = [
        limiter.limit(
            limit_value=lim.get_request_90min_limit_per_ip,
            key_func=lim.get_request_path,
            methods=STYLE_MODIFY_METHODS,
        ),
        limiter.limit(
            limit_value=lim.get_request_2sec_limit_per_ip,
            key_func=lim.get_request_path,
            methods=STYLE_MODIFY_METHODS,
        ),
    ]

    @api.expect(parsers.style_parser_patch, models.patch_model_style, validate=True)
    @api.marshal_with(
        models.response_model_styles_post,
        code=200,
        description="Style Updated",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_validation_errors)
    @api.response(401, "Invalid API Key", models.response_model_error)
    def patch(self, style_id):
        """Modifies a text style."""
        return super().patch(style_id)

    @api.expect(parsers.apikey_parser)
    @api.marshal_with(
        models.response_model_simple_response,
        code=200,
        description="Style Deleted",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_validation_errors)
    @api.response(401, "Invalid API Key", models.response_model_error)
    def delete(self, style_id):
        """Deletes a text style."""
        return super().delete(style_id)


class SingleImageStyleByName(SingleStyleTemplateGet):
    gentype = "text"

    @cache.cached(timeout=30, unless=request_carries_a_user_key)
    @api.expect(SingleStyleTemplateGet.get_parser)
    @api.doc("get_single_text_style_by_name")
    @api.marshal_with(
        models.response_model_style,
        code=200,
        description="Lists text style information by name",
        as_list=False,
    )
    def get(self, style_name):
        """Seeks a text style by name and displays its information."""
        return super().get_through_name(style_name)
