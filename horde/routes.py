# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import os
import random
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import oauthlib
from flask import Blueprint, redirect, render_template, request, send_from_directory, session, url_for
from flask_dance.contrib.discord import discord
from flask_dance.contrib.github import github
from flask_dance.contrib.google import google
from markdown import markdown

from horde import vars as hv
from horde.account_links import evaluate_registration, record_account_link, report_registration
from horde.apis.request_utils import get_remoteaddr
from horde.argparser import maintenance
from horde.classes.base import settings
from horde.classes.base.news import News
from horde.classes.base.user import User
from horde.consts import HORDE_API_VERSION, HORDE_VERSION, PEER_INSTANCE_CONTRACT_VERSION
from horde.countermeasures import CounterMeasures
from horde.database import functions as database
from horde.flask import cache, db
from horde.logger import logger
from horde.patreon import patrons
from horde.recaptcha import RecaptchaOutcome, record_recaptcha_disabled, refusal_message, verify_registration_token
from horde.stripe_subs import stripe_subs
from horde.utils import ConvertAmount, generate_api_key, hash_api_key, is_profane, sanitize_string
from horde.vars import (
    google_verification_string,
    horde_contact_email,
    horde_logo,
    horde_repository,
    horde_title,
    horde_url,
    img_url,
)
from horde.worker_rows import mark_worker_rows_dirty

routes_bp = Blueprint("routes", __name__)

OAUTH_RETURN_TO_SESSION_KEY = "oauth_return_to"
OAUTH_RETURN_TO_FALLBACK = "/"
"""The post-login target used when the requested one is not a plain same-origin path."""
TEST_BOOTSTRAP_TRUE_VALUES = {"1", "true", "yes", "on"}
LOOPBACK_IPS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def _is_control_character(character: str) -> bool:
    codepoint = ord(character)
    return codepoint < 0x20 or 0x7F <= codepoint <= 0x9F


def _is_plain_relative_path(candidate: str) -> bool:
    if candidate == "" or candidate.startswith("/"):
        return False
    if "\\" in candidate or "//" in candidate:
        return False
    if any(_is_control_character(character) for character in candidate):
        return False
    parts = urlsplit(candidate)
    return parts.scheme == "" and parts.netloc == ""


def sanitise_return_path(value: object) -> str:
    """Return a same-origin absolute path for the post-login redirect.

    Browsers treat a `Location` of `/` followed by a backslash and a host (or by a tab or newline and `/host`) as a
    protocol-relative URL on another host, so the target is limited to a plain relative path behind a
    single `/`. The value is checked both as given and after one round of URL decoding, which refuses
    percent-encoded forms such as `%5C` that a later decode would turn into a backslash.

    A single leading `/` is accepted and dropped, so the function also applies to a value already
    stored with the prefix, and applying it twice returns the same result.

    Args:
        value: The `return_to` path segment, or a previously stored target.

    Returns:
        `/` followed by the value when both forms are non-empty, contain no backslash, `//`,
        leading `/`, URL scheme, authority or control character; otherwise
        [OAUTH_RETURN_TO_FALLBACK][horde.routes.OAUTH_RETURN_TO_FALLBACK].
    """
    if not isinstance(value, str):
        return OAUTH_RETURN_TO_FALLBACK
    candidate = value.removeprefix("/")
    if not (_is_plain_relative_path(candidate) and _is_plain_relative_path(unquote(candidate))):
        return OAUTH_RETURN_TO_FALLBACK
    return "/" + candidate


def _is_test_apikey_bootstrap_enabled() -> bool:
    return os.getenv("HORDE_TEST_APIKEYS", "0").strip().lower() in TEST_BOOTSTRAP_TRUE_VALUES


def _genuine_remote_addr() -> str | None:
    """Return the real socket peer address, defeating X-Forwarded-For spoofing.

    The app wraps its WSGI stack in ``ProxyFix(x_for=1)``, which overwrites
    ``request.remote_addr`` (and ``environ["REMOTE_ADDR"]``) with the
    client-controllable ``X-Forwarded-For`` value. A caller could therefore
    forge ``X-Forwarded-For: 127.0.0.1`` and pass a naive loopback check.
    ProxyFix preserves the genuine pre-rewrite socket peer under
    ``werkzeug.proxy_fix.orig``; prefer it, falling back to ``REMOTE_ADDR`` when
    the app is not proxied.
    """
    orig = request.environ.get("werkzeug.proxy_fix.orig")
    if isinstance(orig, dict) and orig.get("REMOTE_ADDR"):
        return orig["REMOTE_ADDR"]
    return request.environ.get("REMOTE_ADDR")


def _is_loopback_request() -> bool:
    return _genuine_remote_addr() in LOOPBACK_IPS


@logger.catch(reraise=True)
@routes_bp.route("/")
# @cache.cached(timeout=300)
def index():
    with open(os.getenv("HORDE_MARKDOWN_INDEX", "index_stable.md")) as index_file:
        index = index_file.read()
    align_image = 0
    big_image = align_image
    while big_image == align_image:
        big_image = random.randint(1, 5)
    policies = """
## Policies

[Privacy Policy](/privacy)

[Terms of Service](/terms)"""
    news = ""
    sorted_news = News().sorted_news()
    for riter in range(len(sorted_news)):
        news += f"* {sorted_news[riter]['newspiece']}\n"
        if riter > 1:
            break
    totals = database.get_total_usage()
    processing_totals = database.retrieve_totals()
    (
        interrogation_worker_count,
        interrogation_worker_thread_count,
    ) = database.count_active_workers("interrogation")
    image_worker_count, image_worker_thread_count = database.count_active_workers("image")
    text_worker_count, text_worker_thread_count = database.count_active_workers("text")
    avg_performance = ConvertAmount(database.get_request_avg() * image_worker_thread_count)
    avg_text_performance = ConvertAmount(database.get_request_avg("text") * image_worker_thread_count)
    # We multiple with the divisor again, to get the raw amount, which we can convert to prefix accurately
    total_image_things = ConvertAmount(totals[hv.thing_names["image"]] * hv.thing_divisors["image"])
    total_text_things = ConvertAmount(totals[hv.thing_names["text"]] * hv.thing_divisors["text"])
    queued_image_things = ConvertAmount(
        processing_totals[f"queued_{hv.thing_names['image']}"] * hv.thing_divisors["image"],
    )
    queued_text_things = ConvertAmount(
        processing_totals[f"queued_{hv.thing_names['text']}"] * hv.thing_divisors["text"],
    )
    total_image_fulfillments = ConvertAmount(totals["image_fulfilments"])
    total_text_fulfillments = ConvertAmount(totals["text_fulfilments"])
    total_forms = ConvertAmount(totals["forms"])
    findex = index.format(
        page_title=horde_title,
        horde_img_url=img_url,
        horde_image=align_image,
        avg_performance=avg_performance.amount,
        avg_thing_name=avg_performance.prefix + hv.raw_thing_names["image"],
        avg_text_performance=avg_text_performance.amount,
        avg_text_thing_name=avg_text_performance.prefix + hv.raw_thing_names["text"],
        total_image_things=total_image_things.amount,
        total_total_image_things_name=total_image_things.prefix + hv.raw_thing_names["image"],
        total_text_things=total_text_things.amount,
        total_text_things_name=total_text_things.prefix + hv.raw_thing_names["text"],
        total_image_fulfillments=total_image_fulfillments.amount,
        total_image_fulfillments_char=total_image_fulfillments.char,
        total_text_fulfillments=total_text_fulfillments.amount,
        total_text_fulfillments_char=total_text_fulfillments.char,
        total_forms=total_forms.amount,
        total_forms_char=total_forms.char,
        image_workers=image_worker_count,
        image_worker_threads=image_worker_thread_count,
        text_workers=text_worker_count,
        text_worker_threads=text_worker_thread_count,
        interrogation_workers=interrogation_worker_count,
        interrogation_worker_threads=interrogation_worker_thread_count,
        total_image_queue=processing_totals["queued_requests"],
        total_text_queue=processing_totals["queued_text_requests"],
        total_forms_queue=processing_totals.get("queued_forms", 0),
        queued_image_things=queued_image_things.amount,
        queued_image_things_name=queued_image_things.prefix + hv.raw_thing_names["image"],
        queued_text_things=queued_text_things.amount,
        queued_text_things_name=queued_text_things.prefix + hv.raw_thing_names["text"],
        maintenance_mode=maintenance.active,
        news=news,
    )

    style = """<style>
        body {
            max-width: 120ex;
            margin: 0 auto;
            color: #333333;
            line-height: 1.4;
            font-family: sans-serif;
            padding: 1em;
        }
        </style>
    """

    head = f"""<head>
    <title>{horde_title}</title>
    <meta name="google-site-verification" content="{google_verification_string}" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    {style}
    </head>
    """
    return head + markdown(findex + policies)


@routes_bp.route("/sponsors")
@logger.catch(reraise=True)
@cache.cached(timeout=300)
def patrons_route():
    every_supporter = patrons.get_names(min_entitlement=3, max_entitlement=99) + stripe_subs.get_names()
    all_patrons = ", ".join(every_supporter)
    all_sponsors = patrons.get_sponsors() + stripe_subs.get_sponsors()
    return render_template(
        "document.html",
        doc="sponsors.html",
        page_title="Sponsors",
        all_patrons=all_patrons,
        all_sponsors=all_sponsors,
    )


@logger.catch(reraise=True)
def get_oauth_id():
    google_data = None
    discord_data = None
    github_data = None
    patreon_data = None
    authorized = False
    if google.authorized:
        google_user_info_endpoint = "/oauth2/v2/userinfo"
        try:
            google_data = google.get(google_user_info_endpoint).json()
            authorized = True
        except oauthlib.oauth2.rfc6749.errors.TokenExpiredError:
            pass
    if not authorized and discord.authorized:
        discord_info_endpoint = "/api/users/@me"
        try:
            discord_data = discord.get(discord_info_endpoint).json()
            authorized = True
        except oauthlib.oauth2.rfc6749.errors.TokenExpiredError:
            pass
    if not authorized and github.authorized:
        github_info_endpoint = "/user"
        try:
            github_data = github.get(github_info_endpoint).json()
            authorized = True
        except oauthlib.oauth2.rfc6749.errors.TokenExpiredError:
            pass
    # if not authorized and patreon.OAuth(os.getenv("PATREON_CLIENT_ID"), os.getenv("PATREON_CLIENT_SECRET")):
    #     patreon_info_endpoint = '/api/oauth2/token'
    #     try:
    #         patreon_data = github.get(patreon_info_endpoint).json()
    #         authorized = True
    #     except oauthlib.oauth2.rfc6749.errors.TokenExpiredError:
    #         pass
    oauth_id = None
    if google_data:
        oauth_id = f"g_{google_data['id']}"
    elif discord_data:
        oauth_id = f"d_{discord_data['id']}"
    elif github_data:
        oauth_id = f"gh_{github_data['id']}"
    elif patreon_data:
        oauth_id = f"p_{patreon_data['id']}"
    return oauth_id


def _render_register_page(
    *,
    use_recaptcha: bool,
    welcome: str,
    user: User | None,
    api_key: str | None,
    username: str,
    pseudonymous: bool,
    oauth_id: str | None,
    registration_error: str | None = None,
    status: int = 200,
) -> tuple[str, int]:
    """Render the register page, with an error above the form when a submission was refused.

    Args:
        use_recaptcha: Whether the form runs the reCAPTCHA check.
        welcome: The page's heading for a signed-in account.
        user: The signed-in or newly created account, if any.
        api_key: A newly generated API key to show once, if any.
        username: The name to fill in the form.
        pseudonymous: Whether the account was created without a sign-in.
        oauth_id: The sign-in identity, if any.
        registration_error: The reason a submission was refused, shown above the form.
        status: The HTTP status of the response.

    Returns:
        The page and its status.
    """
    page = render_template(
        "register.html",
        page_title=f"Join the {horde_title}!",
        use_recaptcha=use_recaptcha,
        recaptcha_site=os.getenv("RECAPTCHA_SITE_KEY"),
        welcome=welcome,
        user=user,
        api_key=api_key,
        username=username,
        pseudonymous=pseudonymous,
        oauth_id=oauth_id,
        registration_error=registration_error,
    )
    return page, status


@logger.catch(reraise=True)
@routes_bp.route("/register", methods=["GET", "POST"])
def register():
    api_key = None
    user = None
    welcome = "Welcome"
    username = ""
    pseudonymous = False
    oauth_id = get_oauth_id()
    if oauth_id:
        user = database.find_user_by_oauth_id(oauth_id)
        if user:
            username = user.username
    use_recaptcha = True
    secret_key = os.getenv("RECAPTCHA_SECRET_KEY")
    if not secret_key:
        use_recaptcha = False
    if user:
        welcome = f"Welcome back {user.get_unique_alias()}"
    if request.method == "POST":
        recaptcha_verdict = None
        if use_recaptcha:
            recaptcha_verdict = verify_registration_token(request.form.get("g-recaptcha-response"), secret_key)
            if not recaptcha_verdict.passed:
                # Preserve the submitted display name when reCAPTCHA fails.
                username = request.form.get("username", username)
                status = 503 if recaptcha_verdict.outcome is RecaptchaOutcome.UNAVAILABLE else 400
                return _render_register_page(
                    use_recaptcha=use_recaptcha,
                    welcome=welcome,
                    user=user,
                    api_key=None,
                    username=username,
                    pseudonymous=pseudonymous,
                    oauth_id=oauth_id,
                    registration_error=refusal_message(recaptcha_verdict.outcome),
                    status=status,
                )
        else:
            record_recaptcha_disabled()
        # Use the same client address as the API timeout check, even if reCAPTCHA is disabled.
        registration_ip = get_remoteaddr()
        if CounterMeasures.retrieve_timeout(registration_ip):
            return render_template(
                "ipaddr_ban_error.html",
                page_title="IP Address Banned",
                use_recaptcha=False,
            )
        api_key = generate_api_key()
        hashed_api_key = hash_api_key(api_key)
        if user:
            username = sanitize_string(request.form["username"])
            if is_profane(username):
                return render_template("bad_username.html", page_title="Bad Username")
            user.username = username
            user.api_key = hashed_api_key
            db.session.commit()
            # Each worker's row shows its owner's alias, which includes the username.
            mark_worker_rows_dirty(database.get_worker_ids_of_user(user.id))
        else:
            if is_profane(request.form["username"]):
                return render_template("bad_username.html", page_title="Bad Username")
            if not oauth_id:
                oauth_id = str(uuid4())
                pseudonymous = True
                if settings.mode_raid():
                    return render_template(
                        "error.html",
                        page_title="Not Allowed",
                        error_message="Registration currently requires sign-in. Sign in with a provider to continue.",
                    )
                registration_decision = evaluate_registration(registration_ip, pseudonymous=True, recaptcha=recaptcha_verdict)
                if not registration_decision.allowed:
                    report_registration(registration_decision)
                    return _render_register_page(
                        use_recaptcha=use_recaptcha,
                        welcome=welcome,
                        user=None,
                        api_key=None,
                        username=request.form.get("username", ""),
                        pseudonymous=False,
                        oauth_id=None,
                        registration_error=registration_decision.reason,
                        status=403,
                    )
            else:
                registration_decision = evaluate_registration(registration_ip, pseudonymous=False)
            username = sanitize_string(request.form["username"])
            user = User(username=username, oauth_id=oauth_id, api_key=hashed_api_key)
            user.create()
            report_registration(registration_decision, user)
        record_account_link(user, registration_ip, commit=True)
    if user:
        welcome = f"Welcome back {user.get_unique_alias()}"
    return _render_register_page(
        use_recaptcha=use_recaptcha,
        welcome=welcome,
        user=user,
        api_key=api_key,
        username=username,
        pseudonymous=pseudonymous,
        oauth_id=oauth_id,
    )


@logger.catch(reraise=True)
@routes_bp.route("/api/v2/dev/test-user", methods=["POST"])
def create_test_user_for_local_testing():
    """Create or refresh a local test user and return a plaintext API key.

    This endpoint is intended for CI/local integration testing only and is
    guarded by two independent layers (belt-and-suspenders), because it mints a
    privileged, kudos-laden API key:

    1. The ``HORDE_TEST_APIKEYS`` env gate must be explicitly enabled. This is
       the primary control and is never set in production deployments. Without
       it the endpoint reports ``404`` and is indistinguishable from absent.
    2. The request must originate from the loopback interface, checked against
       the genuine socket peer (see ``_genuine_remote_addr``) so it cannot be
       bypassed by forging ``X-Forwarded-For`` through the proxy.
    """
    if not _is_test_apikey_bootstrap_enabled():
        return {"message": "Not Found"}, 404
    if not _is_loopback_request():
        return {"message": "Forbidden"}, 403

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return {"message": "JSON object payload expected"}, 400

    username = payload.get("username", "test_user")
    oauth_id = payload.get("oauth_id", "ci_test_user")
    moderator = payload.get("moderator", True)
    trusted = payload.get("trusted", True)
    kudos = payload.get("kudos", 10000)

    if not isinstance(username, str):
        return {"message": "username must be a string"}, 400
    if not isinstance(oauth_id, str):
        return {"message": "oauth_id must be a string"}, 400
    if not isinstance(moderator, bool):
        return {"message": "moderator must be a boolean"}, 400
    if not isinstance(trusted, bool):
        return {"message": "trusted must be a boolean"}, 400
    if isinstance(kudos, bool) or (kudos is not None and not isinstance(kudos, int)):
        return {"message": "kudos must be an integer or null"}, 400
    if isinstance(kudos, int) and kudos < 0:
        return {"message": "kudos must be non-negative"}, 400

    username = sanitize_string(username)
    oauth_id = sanitize_string(oauth_id)
    if not username:
        return {"message": "username cannot be empty"}, 400
    if not oauth_id:
        return {"message": "oauth_id cannot be empty"}, 400
    if is_profane(username):
        return {"message": "Bad Username"}, 400

    user = database.find_user_by_oauth_id(oauth_id)
    api_key = generate_api_key()
    hashed_api_key = hash_api_key(api_key)
    created = False
    if user:
        user.username = username
        user.api_key = hashed_api_key
        db.session.commit()
    else:
        user = User(username=username, oauth_id=oauth_id, api_key=hashed_api_key)
        user.create()
        created = True

    user.set_moderator(moderator)
    if not moderator:
        user.set_trusted(trusted)
    if isinstance(kudos, int) and user.kudos != kudos:
        # The materialized balance is applier-maintained, so routing this through
        # the ledger would re-emit the same delta on every call while the applier
        # lags (user.kudos stays stale), over-crediting the account. This local
        # bootstrap sets an absolute target balance, so write users.kudos directly.
        user.kudos = kudos
        db.session.commit()
    user.refresh_cache()
    # Each worker's row shows its owner's alias and trust, both set above.
    mark_worker_rows_dirty(database.get_worker_ids_of_user(user.id))

    return (
        {
            "api_key": api_key,
            "user_id": str(user.id),
            "username": user.username,
            "alias": user.get_unique_alias(),
            "kudos": user.kudos,
            "trusted": user.trusted,
            "moderator": user.moderator,
            "created": created,
        },
        201 if created else 200,
    )


@logger.catch(reraise=True)
@routes_bp.route("/transfer", methods=["GET", "POST"])
def transfer():
    src_user = None
    dest_username = None
    kudos = None
    error = None
    welcome = "Welcome"
    oauth_id = get_oauth_id()
    if oauth_id:
        src_user = database.find_user_by_oauth_id(oauth_id)
        if not src_user:
            # This probably means the user was deleted
            oauth_id = None
    if request.method == "POST":
        dest_username = request.form["username"]
        amount = request.form["amount"]
        if not amount.isnumeric():
            kudos = 0
            error = "Please enter a number in the kudos field"
        # Triggered when the user submited without logging in
        elif src_user:
            ret = database.transfer_kudos_to_username(src_user, dest_username, int(amount))
            kudos = ret[0]
            error = ret[1]
        else:
            ret = database.transfer_kudos_from_apikey_to_username(
                request.form["src_api_key"],
                dest_username,
                int(amount),
            )
            kudos = ret[0]
            error = ret[1]
    if src_user:
        welcome = f"Welcome back {src_user.get_unique_alias()}. You have {src_user.kudos} kudos remaining"
    return render_template(
        "transfer_kudos.html",
        page_title="Kudos Transfer",
        welcome=welcome,
        kudos=kudos,
        error=error,
        dest_username=dest_username,
        oauth_id=oauth_id,
    )


@routes_bp.route("/google/<return_to>")
def google_login(return_to):
    session[OAUTH_RETURN_TO_SESSION_KEY] = sanitise_return_path(return_to)
    return redirect(url_for("google.login"))


@routes_bp.route("/discord/<return_to>")
def discord_login(return_to):
    session[OAUTH_RETURN_TO_SESSION_KEY] = sanitise_return_path(return_to)
    return redirect(url_for("discord.login"))


@routes_bp.route("/github/<return_to>")
def github_login(return_to):
    session[OAUTH_RETURN_TO_SESSION_KEY] = sanitise_return_path(return_to)
    return redirect(url_for("github.login"))


# @routes_bp.route('/patreon/<return_to>')
# def patreon_login(return_to):
#     global dance_return_to
#     dance_return_to = '/' + return_to
#     return redirect('/patreon/patreon')


@routes_bp.route("/finish_dance")
def finish_dance():
    return redirect(sanitise_return_path(session.pop(OAUTH_RETURN_TO_SESSION_KEY, OAUTH_RETURN_TO_FALLBACK)))


@routes_bp.route("/privacy")
def privacy():
    return render_template(
        "document.html",
        doc=os.getenv("HORDE_HTML_TERMS", "privacy_policy.html"),
        horde_title=horde_title,
        horde_url=horde_url,
        horde_contact_email=horde_contact_email,
    )


@routes_bp.route("/terms")
def terms():
    return render_template(
        "document.html",
        doc=os.getenv("HORDE_HTML_TERMS", "terms_of_service.html"),
        horde_title=horde_title,
        horde_url=horde_url,
        horde_contact_email=horde_contact_email,
    )


@routes_bp.route("/assets/<filename>")
def assets(filename):
    return send_from_directory("../assets", filename)


@routes_bp.route("/.well-known/serviceinfo")
def serviceinfo():
    return {
        "version": "0.2",
        "software": {
            "name": horde_title,
            "version": HORDE_VERSION,
            "repository": horde_repository,
            "homepage": horde_url,
            "logo": horde_logo,
        },
        "api": {
            "aihorde": {
                "name": "AI Horde API",
                "version": HORDE_API_VERSION,
                "peer_instance_contract_version": PEER_INSTANCE_CONTRACT_VERSION,
                "base_url": f"{horde_url}/api/v2",
                "rel_url": "/api/v2",
                "documentation": f"{horde_url}/api",
            },
        },
    }, 200
