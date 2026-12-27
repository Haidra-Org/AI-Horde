# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from collections.abc import Iterable, Sequence
from typing import Any

from flask import request
from flask_restx import Api, Resource, reqparse
from flask_restx.reqparse import ParseResult

import horde.apis.limiter_api as lim
from horde import exceptions as e
from horde.apis.generation_parameters import GenerationParameters
from horde.apis.v2.base import api, models, parsers
from horde.classes.base.style import Style, StyleCollection
from horde.classes.base.style_contract import (
    StyleContractVocabulary,
    StyleParameterPolicy,
    check_style_models_match_baseline,
    load_parameter_policy,
    parse_parameter_policy,
    parse_template_fields,
    serialize_parameter_policy,
    serialize_template_fields,
)
from horde.classes.base.user import User
from horde.consts import ANONYMOUS_API_KEY
from horde.database import functions as database
from horde.enums import WarningMessage
from horde.flask import cache, db
from horde.limiter import limiter
from horde.logger import logger
from horde.style_contract_document import published_style_contract
from horde.utils import ensure_clean
from horde.validation import ParamValidator

STYLE_CREATE_WINDOW_RATE_LIMIT = "20/hour"
"""How many styles of one type an address may create in an hour. The per-second limit applies on top of it."""

STYLE_CREATE_METHODS = ["POST"]
"""The methods the create limits apply to on a route that also lists. A read falls under the app's default limit."""

STYLE_MODIFY_METHODS = ["PATCH", "DELETE"]
"""The methods the modify limits apply to on a route that also reads one item. A read falls under the app's default limit."""

STYLE_API_ROOT = "/api/v2"
"""Where the style routes are mounted. The shared response cache keys a single-style read by its path."""

RESPONSE_CACHE_KEY_FORMAT = "view/{path}"
"""How ``cache.cached`` keys a response it caches without the query string: its default ``view/%s`` prefix over the path."""


def style_read_cache_keys(style: Style, *, names: Iterable[str]) -> list[str]:
    """Return the response cache keys a style's single-style reads are served from.

    An anonymous read of one style is cached for a short while, keyed by the request path. A write
    clears these keys so the next read is built from the database. A style can be read by its id, by
    its name, or by its name qualified with its owner's alias; any other spelling of the name keeps
    serving its cached response until that expires.

    Args:
        style: The style that was written.
        names: Every name the style could have been read under, including a name a rename replaced.

    Returns:
        The cache keys of the style's read by id and of its reads by each name.
    """
    owner_alias = style.user.get_unique_alias()
    paths = [f"{STYLE_API_ROOT}/styles/{style.style_type}/{style.id}"]
    for name in dict.fromkeys(names):
        paths.append(f"{STYLE_API_ROOT}/styles/{style.style_type}_by_name/{name}")
        paths.append(f"{STYLE_API_ROOT}/styles/{style.style_type}_by_name/{owner_alias}::{name}")
    return [RESPONSE_CACHE_KEY_FORMAT.format(path=path) for path in paths]


def clear_cached_responses(cache_keys: Iterable[str]) -> None:
    """Mutate the response cache by dropping each of the given keys.

    Each key is deleted on its own: ``cache.delete_many`` stops at the first key that is not cached,
    and most of a style's read keys usually are not.

    Args:
        cache_keys: The keys to drop.
    """
    for cache_key in cache_keys:
        cache.delete(cache_key)


def resolve_collection_styles(style_references: Sequence[str]) -> tuple[list[Style], str]:
    """Return the styles a collection request lists, and the one type they share.

    Each reference is a style id or a style name. A collection holds styles of one type only, since
    a request using it runs under whichever style is drawn.

    Args:
        style_references: The ids or names the request lists.

    Returns:
        The styles in the order listed, and their type.

    Raises:
        horde.exceptions.BadRequest: If a reference matches no style, or with the ``StyleMismatch``
            return code if the styles are not all of one type.
    """
    styles: list[Style] = []
    for style_reference in style_references:
        style = database.get_style_by_uuid(style_reference, is_collection=False)
        if not style:
            style = database.get_style_by_name(style_reference, is_collection=False)
        if not style:
            raise e.BadRequest(f"A style with name '{style_reference}' cannot be found")
        styles.append(style)
    style_types = {style.style_type for style in styles}
    if len(style_types) > 1:
        raise e.BadRequest("Cannot mix image and text styles in the same collection", rc="StyleMismatch")
    return styles, styles[0].style_type


def describe_style(style: Style) -> str:
    """Return the summary of a style that style write log lines carry.

    Args:
        style: The style written.

    Returns:
        The style's id, name, type, policy mode, declared field count and visibility.
    """
    stored_policy = style.parameter_policy if isinstance(style.parameter_policy, dict) else {}
    stored_fields = style.template_fields if isinstance(style.template_fields, list) else []
    policy_mode = stored_policy.get("override", "undeclared")
    return (
        f"style {style.id} '{style.name}' type {style.style_type} policy '{policy_mode}' "
        f"template_fields={len(stored_fields)} public={style.public} nsfw={style.nsfw}"
    )


def describe_collection(collection: StyleCollection) -> str:
    """Return the summary of a collection that collection write log lines carry.

    Args:
        collection: The collection written.

    Returns:
        The collection's id, name, type, style count and visibility.
    """
    return (
        f"collection {collection.id} '{collection.name}' type {collection.style_type} "
        f"styles={len(collection.styles)} public={collection.public}"
    )


STYLE_PATCH_FIELDS = (
    "name",
    "info",
    "public",
    "nsfw",
    "prompt",
    "params",
    "parameter_policy",
    "template_fields",
    "models",
    "tags",
    "sharedkey",
)
"""The style PATCH arguments a patch log line lists when the request carries them."""


## Styles


def request_carries_a_user_key() -> bool:
    """Report whether the request names a key other than the anonymous one.

    The single-style routes leave the shared response cache only for a request that can be served
    something the cache does not hold. The anonymous user owns no style, so a request carrying its key
    gets the same body as one carrying none, and generated clients send that key whenever none is
    configured.

    Returns:
        True when an owner lookup could change the response.
    """
    return request.headers.get("apikey", ANONYMOUS_API_KEY) != ANONYMOUS_API_KEY


def _style_user(api_key: str, operation: str) -> User:
    user = database.find_user_by_api_key(api_key)
    if user is None:
        raise e.InvalidAPIKey(operation)
    return user


def _style_for_write(style_id: str) -> Style:
    style = database.get_style_by_uuid(style_id, is_collection=False)
    if not isinstance(style, Style):
        raise e.ThingNotFound("Style", style_id)
    return style


def _style_models(models: list[str] | None) -> list[str]:
    if not models:
        raise e.BadRequest("A style has to specify at least one model.")
    if len(models) > 5:
        raise e.BadRequest("A style can only use a maximum of 5 models.")
    return models.copy()


def _style_tags(tags: list[str] | None) -> list[str]:
    if not tags:
        return []
    if len(tags) > 10:
        raise e.BadRequest("A style can be tagged a maximum of 10 times.")
    return tags.copy()


class StyleContractArgs:
    """Validate the effective style before creation or modification.

    Each style type supplies its generation fields, policy vocabulary and parameter validation.
    Both writes store the same normalized params they validate. An omitted patch field retains
    its stored value.
    """

    api: Api
    warnings: set[WarningMessage] | None
    user: User
    models: list[str]
    style_name: str | None
    args: ParseResult
    generation_parameters: GenerationParameters
    params: dict[str, Any]
    existing_style: Style | None = None
    """The style being patched. None on a resource that creates styles."""

    def style_contract_vocabulary(self) -> StyleContractVocabulary:
        """Return what this style type lets a policy talk about.

        Returns:
            The vocabulary a policy sent to this endpoint is validated against.

        Raises:
            NotImplementedError: If the style type did not supply one.
        """
        raise NotImplementedError("A style type accepting a parameter policy has to supply its vocabulary.")

    def validate_parameters(self, validator: ParamValidator) -> None:
        """Validate the effective parameters and prompt for this style type.

        Args:
            validator: The validator for the proposed style.

        Raises:
            NotImplementedError: If the style type did not supply its validation rules.
        """
        raise NotImplementedError("A style type must validate its parameters and prompt.")

    def parse_type_specific_args(self) -> None:
        """Validate this request's policy and template field declarations onto the resource.

        Sets ``parameter_policy`` and ``template_fields`` to the JSON to store, or to None when the
        request declares neither and an existing style's declarations are to be left alone. Also
        checks the style's models against the baseline declared by its policy, because a write can
        change either one without the other. ``self.models`` must hold the style's models as they are
        after this write.

        Raises:
            horde.exceptions.BadRequest: If either declaration is malformed or out of bounds, or a model
                of the style does not have the baseline declared by its policy.
        """
        self.parameter_policy = None
        self.template_fields = None
        vocabulary = self.style_contract_vocabulary()

        written_policy = None
        if self.args.parameter_policy is not None:
            written_policy = parse_parameter_policy(self.args.parameter_policy, vocabulary=vocabulary)
            self.parameter_policy = serialize_parameter_policy(written_policy)

        check_style_models_match_baseline(
            written_policy if written_policy is not None else self.stored_parameter_policy(vocabulary),
            style_models=self.models,
            vocabulary=vocabulary,
        )

        if self.args.template_fields is not None:
            self.template_fields = serialize_template_fields(parse_template_fields(self.args.template_fields))

    def validate(self) -> None:
        """Validate the style as it will be stored, including fields retained by a patch.

        Raises:
            horde.exceptions.BadRequest: If the shared key, name, declarations or generation settings are invalid.
            horde.exceptions.Forbidden: If a deleted user tries to create a style.
        """
        self.sharedkey = None
        if self.args.sharedkey:
            self.sharedkey = database.find_sharedkey(self.args.sharedkey)
            if self.sharedkey is None:
                raise e.BadRequest("This shared key does not exist", rc="SharedKeyInvalid")
            valid, reason, refusal_code = self.sharedkey.is_valid()
            if not valid:
                raise e.BadRequest(reason or "This shared key is invalid.", rc=refusal_code or "SharedKeyInvalid")
        if self.existing_style is None and self.user.deleted:
            raise e.Forbidden(message="This account has been scheduled for deletion and is disabled.", rc="DeletedUser")
        self.parse_type_specific_args()

        if self.style_name is not None and (self.existing_style is None or self.style_name != self.existing_style.name):
            owner = self.user.get_unique_alias()
            if database.get_style_by_name(f"{owner}::style::{self.style_name}"):
                advice = (
                    "Please use PATCH to modify an existing style."
                    if self.existing_style is None
                    else "Please use a different name if you want to rename."
                )
                raise e.BadRequest(f"Style with name '{self.style_name}' already exists for user '{owner}'. {advice}")

        prompt = self.args.prompt
        if self.existing_style is not None and prompt is None:
            prompt = self.existing_style.prompt
        if self.existing_style is not None and self.args.params is None:
            self.params = self.generation_parameters.prepare_style(
                self.existing_style.params,
                self.api,
                stored_style_name=self.existing_style.name,
            )
        else:
            self.params = self.generation_parameters.prepare_style(self.args.params or {}, self.api)
        self.validate_parameters(ParamValidator(prompt=prompt, models=self.models, params=self.params, user=self.user))

    def stored_parameter_policy(self, vocabulary: StyleContractVocabulary) -> StyleParameterPolicy | None:
        """Return the policy already stored on the style being patched.

        Args:
            vocabulary: The vocabulary of this style type.

        Returns:
            The stored policy. None when the request creates a style, when the style does not declare a
            policy, or when the stored policy does not pass validation.
        """
        existing_style = self.existing_style
        if existing_style is None:
            return None

        try:
            return load_parameter_policy(
                existing_style.parameter_policy,
                vocabulary=vocabulary,
                style_name=existing_style.name,
            )
        except e.BadRequest:
            # load_parameter_policy logs the invalid policy. The request path refuses the style until its
            # author writes a valid policy, and the models are checked again on that write.
            return None

    def apply_type_specific_args(self, style: Style) -> bool:
        """Write the declarations this request carried onto a style.

        Args:
            style: The style being created or modified.

        Returns:
            Whether either declaration was written.
        """
        written = False

        if self.args.parameter_policy is not None:
            style.parameter_policy = self.parameter_policy
            written = True

        if self.args.template_fields is not None:
            style.template_fields = self.template_fields
            written = True

        return written


class StyleTemplate(StyleContractArgs, Resource):
    gentype = "template"

    def get(self):
        if self.args.sort not in ["popular", "age"]:
            raise e.BadRequest("'model_state' needs to be one of ['popular', 'age']")
        styles_ret = database.retrieve_available_styles(
            style_type=self.gentype,
            sort=self.args.sort,
            page=self.args.page - 1,
            tag=self.args.tag,
            model=self.args.model,
        )
        styles_ret = [st.get_details() for st in styles_ret]
        return styles_ret, 200

    def post(self) -> tuple[dict[str, object], int]:
        """Create a style with the parameters validated for this generation type.

        Returns:
            The created style identifier and validation warnings with the HTTP status.
        """
        self.args = parsers.style_parser.parse_args()
        self.models = _style_models(self.args.models)
        self.tags = _style_tags(self.args.tags)
        self.user = _style_user(self.args["apikey"], f"{self.gentype.title()}Style POST")
        # The anonymous user is never a customizer, so its refusal comes first to report the real reason.
        if self.user.is_anon():
            raise e.Forbidden("Anonymous users cannot create styles", rc="StylesAnonForbidden")
        if not self.user.customizer and not self.user.trusted:
            raise e.Forbidden(
                "Only customizers and trusted users can create new styles. You can request the customizer role in our channels.",
                rc="StylesRequiresCustomizer",
            )
        self.style_name = ensure_clean(self.args.name, "style name")
        self.validate()
        new_style = Style(
            user_id=self.user.id,
            style_type=self.gentype,
            info=ensure_clean(self.args.info, "style info") if self.args.info is not None else "",
            name=self.style_name,
            public=self.args.public,
            nsfw=self.args.nsfw,
            prompt=self.args.prompt,
            params=self.params,
            sharedkey_id=self.sharedkey.id if self.sharedkey else None,
        )
        self.apply_type_specific_args(new_style)
        new_style.create()
        new_style.set_models(self.models)
        new_style.set_tags(self.tags)
        logger.info(f"Style created: {describe_style(new_style)} by {self.user.get_unique_alias()}")
        return {
            "id": new_style.id,
            "message": "OK",
            "warnings": self.warnings,
        }, 200


class SingleStyleTemplateGet(Resource):
    gentype = "template"

    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        location="headers",
        help="The style owner's API key, to include the style's shared key.",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    def get_existing_style(self, style: Style) -> tuple[dict[str, Any], int, dict[str, str]]:
        """Return the resolved style, with its shared key only when the caller owns the style.

        A request carrying an ``apikey`` header is not served from the shared response cache, so the
        response is marked private to keep an owner's shared key out of any other cache as well.

        Args:
            style: The style resolved by name or id.

        Returns:
            tuple[dict, int, dict]: The style's details, the success status, and the response headers.

        Raises:
            horde.exceptions.BadRequest: If the style is not of this endpoint's type.
        """
        if style.style_type != self.gentype:
            raise e.BadRequest(
                f"Style was found but was of the wrong type: {style.style_type} != {self.gentype}",
                rc="StyleGetMistmatch",
            )
        self.args = self.get_parser.parse_args()
        caller = None
        if request_carries_a_user_key():
            caller = database.find_user_by_api_key(self.args.apikey)
        caller_owns_style = caller is not None and caller.id == style.user_id
        details = style.get_details(include_shared_key=caller_owns_style)
        response_headers = {}
        if request_carries_a_user_key():
            response_headers = {"Cache-Control": "private, no-store"}
        return details, 200, response_headers

    def get_through_id(self, style_id):
        style = database.get_style_by_uuid(style_id, is_collection=False)
        if not isinstance(style, Style):
            raise e.ThingNotFound(f"{self.gentype} Style", style_id)
        return self.get_existing_style(style)

    def get_through_name(self, style_name: str) -> tuple[dict[str, Any], int, dict[str, str]]:
        """Read a style by name with the same ownership checks as a lookup by id.

        Args:
            style_name: The name supplied in the route.

        Returns:
            The style details, HTTP status and cache headers.

        Raises:
            horde.exceptions.ThingNotFound: If the name does not identify a style.
        """
        style = database.get_style_by_name(style_name, is_collection=False)
        if not isinstance(style, Style):
            raise e.ThingNotFound("Style", style_name)
        return self.get_existing_style(style)


class SingleStyleTemplate(StyleContractArgs, SingleStyleTemplateGet):
    def patch(self, style_id):
        # The patch parser rather than the creation one: its arguments have no defaults, so a field
        # the request left out arrives as None and is left alone instead of being reset to the value
        # a newly created style gets.
        self.args = parsers.style_parser_patch.parse_args()
        style_modified = False
        self.tags = _style_tags(self.args.tags)
        self.user = _style_user(self.args["apikey"], "Style PATCH")
        self.existing_style = _style_for_write(style_id)
        if self.existing_style.user_id != self.user.id:
            raise e.Forbidden(f"This Style is not owned by user {self.user.get_unique_alias()}")
        if self.existing_style.style_type != self.gentype:
            raise e.BadRequest("Update a style through the endpoint for its generation type.", rc="StyleMismatch")
        self.models = _style_models(self.args.models) if self.args.models else self.existing_style.get_model_names()
        previous_name = self.existing_style.name
        self.style_name = None
        if self.args.name:
            self.style_name = ensure_clean(self.args.name, "style name")
            style_modified = True
        self.validate()
        if self.style_name is not None:
            self.existing_style.name = self.style_name
        if self.args.info is not None:
            self.existing_style.info = ensure_clean(self.args.info, "style info")
            style_modified = True
        if self.args.public is not None:
            self.existing_style.public = self.args.public
            style_modified = True
        if self.args.nsfw is not None:
            self.existing_style.nsfw = self.args.nsfw
            style_modified = True
        if self.args.prompt is not None:
            self.existing_style.prompt = self.args.prompt
            style_modified = True
        if self.args.params is not None:
            self.existing_style.params = self.params
            style_modified = True
        if self.apply_type_specific_args(self.existing_style):
            style_modified = True
        if len(self.models) > 0:
            style_modified = True
        if len(self.tags) > 0:
            style_modified = True
        if self.sharedkey is not None:
            self.existing_style.sharedkey_id = self.sharedkey.id
            style_modified = True
        if not style_modified:
            return {
                "id": self.existing_style.id,
                "message": "OK",
            }, 200
        db.session.commit()
        self.existing_style.set_models(self.models)
        self.existing_style.set_tags(self.tags)
        clear_cached_responses(style_read_cache_keys(self.existing_style, names=(previous_name, self.existing_style.name)))
        patched_fields = ",".join(field for field in STYLE_PATCH_FIELDS if self.args.get(field) is not None)
        logger.info(f"Style patched: {describe_style(self.existing_style)} by {self.user.get_unique_alias()} fields={patched_fields}")
        return {
            "id": self.existing_style.id,
            "message": "OK",
            "warnings": self.warnings,
        }, 200

    def delete(self, style_id):
        self.args = parsers.apikey_parser.parse_args()
        self.user = _style_user(self.args["apikey"], "Style DELETE")
        if self.user.is_anon():
            raise e.Forbidden("Anonymous users cannot delete styles", rc="StylesAnonForbidden")
        self.existing_style = _style_for_write(style_id)
        if self.existing_style.user_id != self.user.id and not self.user.moderator:
            raise e.Forbidden(f"This Style is not owned by user {self.user.get_unique_alias()}")
        if self.existing_style.user_id != self.user.id and self.user.moderator:
            logger.info(f"Moderator {self.user.moderator} deleted style {self.existing_style.id}")
        # Read from the style before the delete removes it.
        cached_read_keys = style_read_cache_keys(self.existing_style, names=(self.existing_style.name,))
        deleted_style = describe_style(self.existing_style)
        self.existing_style.delete()
        clear_cached_responses(cached_read_keys)
        logger.info(f"Style deleted: {deleted_style} by {self.user.get_unique_alias()}")
        return ({"message": "OK"}, 200)


class StyleContract(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    decorators = [limiter.exempt]

    @logger.catch(reraise=True)
    @api.expect(get_parser)
    @api.response(200, "Contract Published", models.response_model_style_contract)
    def get(self):
        """What a style may declare, and what becomes of the braces in its prompt

        Everything a style of either type is validated against, published so a client can offer only
        the params a policy may name, write a prompt template that comes out of formatting as it was
        meant to, and know what it may set on a request running under someone else's style. A client
        pins 'schema_version' and re-reads this when it moves.
        """
        # The contract is a pure function of the installed code, so it is compiled once per process and
        # held rather than cached between them: a response cache could only ever return what this
        # process already has, and would outlive the build that filled it.
        return published_style_contract(), 200


## Collections


class Collection(Resource):
    args = None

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
        "type",
        required=False,
        default="all",
        type=str,
        help="Filter by type. Accepts either 'image', 'text' or 'all'.",
        location="args",
    )

    @cache.cached(timeout=30, query_string=True)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_collection,
        code=200,
        description="Lists collection information",
        as_list=True,
    )
    def get(self):
        """Displays all existing collections. Can filter by type"""
        self.args = self.get_parser.parse_args()
        if self.args.sort not in ["popular", "age"]:
            raise e.BadRequest("'model_state' needs to be one of ['popular', 'age']")
        if self.args.type not in ["all", "image", "text"]:
            raise e.BadRequest("'type' needs to be one of ['all', 'image', 'text']")
        collections = database.retrieve_available_collections(
            sort=self.args.sort,
            page=self.args.page - 1,
            collection_type=self.args.type if self.args.type in ["image", "text"] else None,
        )
        collections_ret = [co.get_details() for co in collections]
        return collections_ret, 200

    post_parser = reqparse.RequestParser()
    post_parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The API Key corresponding to a registered user.",
        location="headers",
    )
    post_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )
    post_parser.add_argument(
        "name",
        type=str,
        required=True,
        location="json",
    )
    post_parser.add_argument(
        "info",
        type=str,
        required=False,
        location="json",
    )
    post_parser.add_argument(
        "public",
        type=bool,
        default=True,
        required=False,
        location="json",
    )
    post_parser.add_argument(
        "styles",
        type=list,
        required=True,
        location="json",
    )

    decorators = [
        limiter.limit(
            limit_value=lim.get_request_90min_limit_per_ip,
            key_func=lim.get_request_path,
            methods=STYLE_CREATE_METHODS,
        ),
        limiter.limit(
            limit_value=lim.get_request_2sec_limit_per_ip,
            key_func=lim.get_request_path,
            methods=STYLE_CREATE_METHODS,
        ),
    ]

    @api.expect(post_parser, models.input_model_collection, validate=True)
    @api.marshal_with(
        models.response_model_styles_post,
        code=200,
        description="Collection Added",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_validation_errors)
    @api.response(401, "Invalid API Key", models.response_model_error)
    def post(self):
        """Creates a new style collection."""
        self.warnings = set()
        # For styles, we just store the models in the params
        self.styles = []
        styles_type = None
        self.args = self.post_parser.parse_args()
        if self.args.styles:
            if len(self.args.styles) < 1:
                raise e.BadRequest("A collection has to include at least 1 style")
        else:
            raise e.BadRequest("A collection has to include at least 1 style")
        self.user = database.find_user_by_api_key(self.args["apikey"])
        if not self.user:
            raise e.InvalidAPIKey("Collection POST")
        if self.user.deleted:
            raise e.Forbidden(message="This account has been scheduled for deletion and is disabled.", rc="DeletedUser")
        if self.user.is_anon():
            raise e.Forbidden("Anonymous users cannot create collections", rc="StylesAnonForbidden")
        self.styles, styles_type = resolve_collection_styles(self.args.styles)
        self.collection_name = ensure_clean(self.args.name, "collection name")
        new_collection = StyleCollection(
            user_id=self.user.id,
            style_type=styles_type,
            info=ensure_clean(self.args.info, "collection info") if self.args.info is not None else "",
            name=self.collection_name,
            public=self.args.public,
        )
        new_collection.create(self.styles)
        logger.info(f"Collection created: {describe_collection(new_collection)} by {self.user.get_unique_alias()}")
        return {
            "id": new_collection.id,
            "message": "OK",
            "warnings": self.warnings,
        }, 200


class SingleCollectionGet(Resource):
    def get_through_id(self, style_id):
        self.existing_collection = database.get_style_by_uuid(style_id, is_collection=True)
        if not self.existing_collection:
            raise e.ThingNotFound("Collection", style_id)
        return self.existing_collection.get_details()


class SingleCollection(SingleCollectionGet):
    args = None

    @cache.cached(timeout=30, query_string=True)
    @api.expect(parsers.basic_parser)
    @api.marshal_with(
        models.response_model_collection,
        code=200,
        description="Lists collection information",
        as_list=False,
    )
    def get(self, collection_id):
        """Displays information about a single style collection."""
        return super().get_through_id(collection_id)

    patch_parser = reqparse.RequestParser()
    patch_parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The API Key corresponding to a registered user.",
        location="headers",
    )
    patch_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )
    patch_parser.add_argument(
        "name",
        type=str,
        required=False,
        location="json",
    )
    patch_parser.add_argument(
        "info",
        type=str,
        required=False,
        location="json",
    )
    patch_parser.add_argument(
        "public",
        type=bool,
        required=False,
        location="json",
    )
    patch_parser.add_argument(
        "styles",
        type=list,
        required=False,
        location="json",
    )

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

    @api.expect(patch_parser, models.input_model_collection, validate=True)
    @api.marshal_with(
        models.response_model_styles_post,
        code=200,
        description="Collection Modified",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_validation_errors)
    @api.response(401, "Invalid API Key", models.response_model_error)
    def patch(self, collection_id):
        """Modifies an existing style collection."""
        self.warnings = set()
        # For styles, we just store the models in the params
        self.styles = []
        styles_type = None
        self.args = self.patch_parser.parse_args()
        if self.args.styles:
            if len(self.args.styles) < 1:
                raise e.BadRequest("A collection has to include at least 1 style")
            self.styles, styles_type = resolve_collection_styles(self.args.styles)
        self.user = database.find_user_by_api_key(self.args["apikey"])
        if not self.user:
            raise e.InvalidAPIKey("Collection PATCH")
        self.existing_collection = database.get_style_by_uuid(collection_id, is_collection=True)
        if not self.existing_collection:
            raise e.ThingNotFound("Collection", collection_id)
        if self.existing_collection.user_id != self.user.id:
            raise e.Forbidden(f"This Collection is not owned by user {self.user.get_unique_alias()}")
        # A patch that leaves the styles alone keeps the collection's type.
        if styles_type is not None and self.existing_collection.style_type != styles_type:
            raise e.BadRequest("Cannot mix image and text styles in the same collection", rc="StyleMismatch")
        collection_modified = False
        if self.args.name:
            self.existing_collection.name = ensure_clean(self.args.name, "collection name")
            collection_modified = True
        if self.args.info is not None:
            self.existing_collection.info = ensure_clean(self.args.info, "style info")
            collection_modified = True
        if self.args.public is not None:
            self.existing_collection.public = self.args.public
            collection_modified = True
        if len(self.styles) > 0:
            self.existing_collection.styles.clear()
            for st in self.styles:
                self.existing_collection.styles.append(st)
            collection_modified = True
        if not collection_modified:
            return {
                "id": self.existing_collection.id,
                "message": "OK",
            }, 200
        db.session.commit()
        logger.info(f"Collection patched: {describe_collection(self.existing_collection)} by {self.user.get_unique_alias()}")
        return {
            "id": self.existing_collection.id,
            "message": "OK",
            "warnings": self.warnings,
        }, 200

    @api.expect(parsers.apikey_parser)
    @api.marshal_with(
        models.response_model_simple_response,
        code=200,
        description="Operation Completed",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_validation_errors)
    @api.response(401, "Invalid API Key", models.response_model_error)
    def delete(self, collection_id):
        """Deletes a style collection."""
        self.args = parsers.apikey_parser.parse_args()
        self.user = database.find_user_by_api_key(self.args["apikey"])
        if not self.user:
            raise e.InvalidAPIKey("Collection PATCH")
        self.existing_collection = database.get_style_by_uuid(collection_id, is_collection=True)
        if not self.existing_collection:
            raise e.ThingNotFound("Collection", collection_id)
        if self.existing_collection.user_id != self.user.id and not self.user.moderator:
            raise e.Forbidden(f"This Collection is not owned by user {self.user.get_unique_alias()}")
        if self.existing_collection.user_id != self.user.id and self.user.moderator:
            logger.info(f"Moderator {self.user.moderator} deleted collection {self.existing_collection.id}")
        deleted_collection = describe_collection(self.existing_collection)
        self.existing_collection.delete()
        logger.info(f"Collection deleted: {deleted_collection} by {self.user.get_unique_alias()}")
        return ({"message": "OK"}, 200)


class SingleCollectionByName(SingleCollectionGet):
    @cache.cached(timeout=30)
    @api.expect(parsers.basic_parser)
    @api.marshal_with(
        models.response_model_collection,
        code=200,
        description="Lists collection information by name",
        as_list=False,
    )
    def get(self, collection_name):
        """Seeks an style collection by name and displays its information."""
        self.existing_collection = database.get_style_by_name(collection_name)
        if not self.existing_collection:
            raise e.ThingNotFound("Collection", collection_name)
        return self.existing_collection.get_details()


# TODO: vote and transfer kudos on vote
