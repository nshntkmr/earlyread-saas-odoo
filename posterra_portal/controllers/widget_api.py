# -*- coding: utf-8 -*-
"""
Phase 6 — Widget & Page Config JSON API
========================================
All endpoints require a valid JWT Bearer token from /api/v1/auth/login.

Endpoints:
    GET /api/v1/page/<page_key>/config
        Returns page structure: tabs, filter definitions + initial options,
        widget metadata (no data), HHA selector options.

    GET /api/v1/widget/<widget_id>/data
        Returns a single widget's computed data with the supplied filter params.
        Calls dashboard.widget.get_portal_data() — identical to QWeb rendering.

    GET /api/v1/filters/cascade
        Returns dynamic options for a cascade-dependent filter.
        Calls dashboard.page.filter.get_options() — identical to the AJAX endpoint.

Key principle: all Python computation is unchanged.  The API is just a JSON
delivery layer on top of the existing model methods.
"""

import csv
import datetime
import io
import json
import logging
import re
from decimal import Decimal

from odoo import http
from odoo.http import content_disposition, request

from .auth_api import _get_request_json, _json_error, _json_response, _verify_token
from .portal import _get_providers_for_user, _pdf_export_config
from ..models.dashboard_widget import DOWNLOAD_MAX_ROWS
from ..utils.widget_filters import parse_widget_filter_kw, apply_widget_filter_values

_logger = logging.getLogger(__name__)

# Auto-select-ALL cap: when a resets_target cascade would select every option
# of a multiselect as one CSV value, anything longer than this resets to ''
# ("All") instead. Keeps widget URLs / permalinks sane when an unconstrained
# target has hundreds of options (e.g. 635 plan IDs ~= 4.7KB CSV). Client
# twin: AUTO_SELECT_ALL_MAX_CHARS in
# posterra_portal/static/src/react/src/components/FilterBar.jsx — keep in sync.
AUTO_SELECT_ALL_MAX_CHARS = 1500

# Remote-search input bounds. The typed term is short; a huge OFFSET is an
# arbitrarily expensive warehouse scan, so cap it (page size ≤ 1000 → this is
# ~100 pages deep, far past any typeahead need). Value/query length capped too.
_REMOTE_SEARCH_MAX_QUERY_LEN = 200
_REMOTE_SEARCH_MAX_OFFSET = 100000

# ── Widget download serialization helpers ────────────────────────────────────

# Strings starting with these characters can be interpreted as formulas by
# Excel / LibreOffice (CSV injection). Neutralised with a leading apostrophe
# in BOTH formats and for header labels too (POST labels are client-provided).
# xlsxwriter is additionally created with strings_to_formulas/urls disabled.
_FORMULA_PREFIXES = ('=', '+', '@', '-', '\t', '\r')

# Sanity ceiling for the POST rows-export path (AG Grid displayed columns).
_DOWNLOAD_MAX_COLUMNS = 256


def _norm_cell(value):
    """Normalise one cell (or header label) for CSV/XLSX output."""
    if value is None:
        return ''
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _serialize_csv(labels, matrix):
    """labels: list of header strings; matrix: iterable of row sequences."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\r\n')
    writer.writerow([_norm_cell(c) for c in labels])
    for row in matrix:
        writer.writerow([_norm_cell(v) for v in row])
    # utf-8-sig BOM so Excel auto-detects UTF-8 (accented provider names etc.)
    return buf.getvalue().encode('utf-8-sig')


def _serialize_xlsx(labels, matrix):
    # Lazy import — keeps module import light; Odoo core ships xlsxwriter.
    try:
        import xlsxwriter
    except ImportError as exc:  # pragma: no cover — core dependency
        raise RuntimeError('xlsxwriter is not installed on the server') from exc
    out = io.BytesIO()
    # strings_to_formulas/urls MUST stay off: with the defaults a cell value
    # like '=HYPERLINK(...)' becomes a live formula in the exported workbook.
    workbook = xlsxwriter.Workbook(out, {
        'in_memory': True,
        'strings_to_formulas': False,
        'strings_to_urls': False,
    })
    sheet = workbook.add_worksheet('Data')
    bold = workbook.add_format({'bold': True})
    for ci, label in enumerate(labels):
        sheet.write(0, ci, _norm_cell(label), bold)
    for ri, row in enumerate(matrix, start=1):
        for ci, val in enumerate(row):
            sheet.write(ri, ci, _norm_cell(val))
    workbook.close()
    return out.getvalue()


def _download_filename(widget, fmt):
    """Sanitized ASCII base name + date + extension (admin name may be junk)."""
    base = (widget.download_filename or widget.name or 'widget_data').strip()
    base = re.sub(r'\.(csv|xlsx)$', '', base, flags=re.IGNORECASE)
    slug = re.sub(r'[^A-Za-z0-9_-]+', '_', base).strip('_') or 'widget_data'
    return f"{slug}_{datetime.date.today():%Y%m%d}.{fmt}"


def _download_response(payload, fmt, filename, truncated):
    """File response with PHI-grade cache headers + CORS parity."""
    content_type = (
        'text/csv; charset=utf-8' if fmt == 'csv'
        else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    headers = [
        ('Content-Type', content_type),
        ('Content-Disposition', content_disposition(filename)),
        ('Cache-Control', 'private, no-store, no-cache, must-revalidate'),
        ('Pragma', 'no-cache'),
        ('X-Content-Type-Options', 'nosniff'),
        ('Access-Control-Allow-Origin', '*'),
        ('Access-Control-Allow-Headers', 'Authorization, Content-Type'),
        ('Access-Control-Allow-Methods', 'GET, POST, OPTIONS'),
        # Without Expose-Headers the JS blob client cannot read the filename.
        ('Access-Control-Expose-Headers',
         'Content-Disposition, X-Download-Truncated'),
    ]
    if truncated:
        headers.append(('X-Download-Truncated', '1'))
    return request.make_response(payload, headers=headers)


def _remote_search_response(data, status=200):
    """JSON response for the remote-search endpoint (PHI-grade).

    ``no-store`` on EVERY response (success and error) so a patient roster / a
    resolved patient label is never cached by a proxy or the browser, and
    ``Vary: Authorization`` so a response for one bearer token is never reused
    for another. Mirrors the CORS shape of the other JSON endpoints.
    """
    headers = [
        ('Content-Type', 'application/json; charset=utf-8'),
        ('Cache-Control', 'private, no-store'),
        ('Pragma', 'no-cache'),
        ('Vary', 'Authorization'),
        ('X-Content-Type-Options', 'nosniff'),
        ('Access-Control-Allow-Origin', '*'),
        ('Access-Control-Allow-Headers', 'Authorization, Content-Type'),
        ('Access-Control-Allow-Methods', 'POST, OPTIONS'),
    ]
    return request.make_response(json.dumps(data, default=str),
                                 headers=headers, status=status)


# ── JWT validation helper ─────────────────────────────────────────────────────

def _get_api_user():
    """Extract and validate the Bearer JWT from the request headers.

    Sets ``request.tenant_id = app.app_key`` on the request object so
    every downstream call (filter cascade options, widget data, badge
    SQL, saved-state ops) has tenant context — even endpoints that
    never call ``_build_portal_ctx``. CH-backed schema sources require
    this to be set; without it ``get_current_tenant_id()`` raises.

    Returns:
        (user, app) — both are sudo() recordsets.

    Raises:
        ValueError — with a human-readable message on any auth failure.
    """
    auth_header = request.httprequest.headers.get('Authorization', '')
    if not auth_header.startswith('Bearer '):
        raise ValueError('Missing or invalid Authorization header (expected: Bearer <token>)')
    token = auth_header[7:].strip()
    payload = _verify_token(token)      # raises ValueError on bad/expired token
    if payload.get('type') != 'access':
        raise ValueError('Expected an access token, not a refresh token')

    user = request.env['res.users'].sudo().browse(payload['user_id'])
    if not user.exists():
        raise ValueError('Token references a user that no longer exists')
    # Reject deactivated users — applies BEFORE the superadmin bypass.
    # A token issued before archiving must stop working immediately,
    # even if the token's user_id was a system admin. ``user.active`` is
    # the canonical revocation handle.
    if not user.active:
        raise ValueError('User account is deactivated')

    app = request.env['saas.app'].sudo().browse(payload.get('app_id'))
    if not app.exists() or not app.is_active:
        raise ValueError('Token references an app that no longer exists')

    # Defence in depth: token issuance access-checked the (user, app) pair
    # at login time (see auth_api.api_login + portal.session_refresh_token,
    # both of which call user_can_access_app). But membership can change
    # between issue and use — admin removes the user from portal_app_ids,
    # deactivates the app, drops the group XML ID. Re-check on every JWT
    # request so revoked access takes effect immediately, not after the
    # 1-hour token expiry. Cheap (one cached partner read).
    # Superadmins bypass the helper to match the browser dashboard route
    # (portal.app_dashboard) and the login/refresh paths — without this
    # bypass, an admin could load the QWeb shell but every API call
    # would 401, breaking cross-app debugging. The active check above
    # already gates the bypass, so an archived superadmin is rejected.
    from ..utils.access import user_can_access_app
    from .portal import _is_dashboard_admin
    if not _is_dashboard_admin(user) and not user_can_access_app(user, app):
        raise ValueError('Access to this app has been revoked')

    # Tenant context for executor dispatch — must run before any
    # CH-backed query downstream of this auth helper. Uses the stable
    # string ``app_key`` (DNS-validated). CH row policies see consistent
    # values across PG rebuilds.
    request.tenant_id = app.app_key

    return user, app


# ── portal_ctx builder for API calls ─────────────────────────────────────────

def _drop_foreign_tab_values(target_filter, page_filters, values,
                             keyed_by='param'):
    """Phase T cascade/search isolation: strip values that belong to filters
    scoped to a DIFFERENT tab than the TARGET filter, so Tab A's value can
    never constrain Tab B's dropdown options. Global target → only global
    values survive; tab target → global + same-tab. Keys that match no
    page filter are preserved (their existing rejection/validation behavior
    is unchanged). ``keyed_by``: 'param' or 'filter_id'."""
    if not values or not any(pf.tab_id for pf in page_filters):
        return values
    t_tab = target_filter.tab_id.id if target_filter.tab_id else None

    def _allowed(pf):
        return (not pf.tab_id) or (t_tab and pf.tab_id.id == t_tab)

    if keyed_by == 'filter_id':
        allowed_ids = {pf.id for pf in page_filters if _allowed(pf)}
        return {k: v for k, v in values.items() if k in allowed_ids}
    key_ok = {}
    for pf in page_filters:
        k = pf.param_name or pf.field_name
        if k:
            key_ok[k] = key_ok.get(k, False) or _allowed(pf)
    return {k: v for k, v in values.items() if key_ok.get(k, True)}


def _scope_ctx_for_consumer(ctx, page_filters, consumer):
    """Phase T: scope a full portal_ctx to one consumer's placement.

    Consumer table (plan v8): page-level section / badge / page_summary
    widget / global widget → GLOBAL filters only; tab widget / tab section →
    global + SAME-tab. Fails CLOSED server-side: a client sending every URL
    param never leaks a foreign tab's filter into this consumer's SQL.
    With zero tab-scoped filters, returns ``ctx`` unchanged (identical
    object — the binding non-regression guarantee).
    ``consumer=None`` keeps the legacy full ctx (non-executing callers only).
    """
    if consumer is None or not any(f.tab_id for f in page_filters):
        return ctx
    region = getattr(consumer, 'render_region', '') or ''
    tab = None if region == 'page_summary' \
        else (getattr(consumer, 'tab_id', False) or None)
    scoped = page_filters.filtered(
        lambda f: not f.tab_id or (tab and f.tab_id.id == tab.id))
    keys = {(f.param_name or f.field_name)
            for f in scoped if (f.param_name or f.field_name)}
    fvbn = {k: v for k, v in ctx['filter_values_by_name'].items() if k in keys}
    from ..utils.sql_params import build_sql_params
    ms = {(f.param_name or f.field_name) for f in scoped if f.is_multiselect}
    sp = build_sql_params(fvbn, ms)
    # Trusted system keys ride EVERY bundle (injected after partitioning).
    sp['selected_hha_ccn'] = ctx['sql_params'].get('selected_hha_ccn')
    sp['selected_hha_id'] = ctx['sql_params'].get('selected_hha_id')
    scoped_ctx = dict(ctx)
    scoped_ctx['filter_values_by_name'] = fvbn
    scoped_ctx['sql_params'] = sp
    scoped_ctx['_filter_defs'] = scoped.to_filter_defs()
    return scoped_ctx


def _build_portal_ctx(page, user, app, kw, consumer=None):
    """Build the portal_ctx dict that widget.get_portal_data() expects.

    Mirrors the filter/HHA resolution logic of portal.py app_dashboard(),
    but reads filter values from the API query-string (kw) instead of
    request.params.

    Args:
        page  — dashboard.page record (already sudo'd)
        user  — res.users record (already sudo'd)
        app   — saas.app record (already sudo'd)
        kw    — dict of query-string params from the API request
        consumer — Phase T: the executing widget/section/badge record; its
            placement selects the scoped bundle. None = legacy full ctx.

    Returns:
        portal_ctx dict with keys: sql_params, filter_values_by_name,
        selected_hha
    """
    # ``request.tenant_id`` is normally set inside ``_get_api_user()``
    # so every JWT-authenticated route has tenant context. Re-asserting
    # here covers the (rare) case of a caller that builds a portal_ctx
    # without going through that helper — keeps the contract simple:
    # any code path that builds a portal_ctx leaves tenant_id set.
    request.tenant_id = app.app_key

    providers = request.env['hha.provider'].sudo().browse()
    selected_provider = None

    if app.access_mode == 'hha_provider':
        providers = _get_providers_for_user(user)

    # ── Load page filters first (need filter config for provider resolution) ──
    page_filters = request.env['dashboard.page.filter'].sudo().search(
        [('page_id', '=', page.id), ('is_active', '=', True)],
        order='sequence asc',
    )

    # ── Generic provider resolution (reads param from filter config) ──────
    if app.access_mode == 'hha_provider' and providers:
        if len(providers) == 1:
            selected_provider = providers[0]
        else:
            provider_filter = page_filters.filtered(
                lambda f: f.is_provider_selector
            )
            if provider_filter:
                pf = provider_filter[0]
                pf_param = pf.param_name or pf.field_name or ''
                pf_field = pf.field_name or pf.schema_column_name or pf.param_name or ''
                pf_value = (kw.get(pf_param) or '').strip()

                if pf_value and pf_value != 'all' and pf_field:
                    if pf_field == 'id':
                        try:
                            matched = providers.filtered(
                                lambda p: p.id == int(pf_value))
                            if matched:
                                selected_provider = matched[0]
                        except (ValueError, TypeError):
                            pass
                    else:
                        matched = providers.filtered(
                            lambda p, fld=pf_field, val=pf_value:
                                str(getattr(p, fld, '')) == val)
                        if matched:
                            selected_provider = matched[0]

    # ── Auto-fill from selected HHA ───────────────────────────────────────
    # Use the actual ORM field_name for getattr, but store under param_name
    # (or field_name) so the key matches URL params and SQL placeholders.
    hha_auto_fill = {}
    if selected_provider:
        for f in page_filters:
            if f.auto_fill_from_hha:
                actual_field = f.field_name or f.param_name or f.schema_column_name or ''
                param_key = f.param_name or f.field_name or ''
                if actual_field and param_key and hasattr(selected_provider, actual_field):
                    val = getattr(selected_provider, actual_field, '') or ''
                    hha_auto_fill[param_key] = str(val).strip()

    # ── Resolve filter values from query params ───────────────────────────
    # Forgery validation: for filters with ``scope_to_user_hha=True``,
    # the URL value MUST be in the user's accessible provider set —
    # otherwise the request is constructing a query against another
    # tenant's HHA. Superadmins bypass (cross-tenant debugging).
    from ..utils.access import values_in_user_scope, ForgedProviderValueError
    from .portal import _is_dashboard_admin
    is_superadmin = _is_dashboard_admin(user)

    # Forgery validation gate. Two opt-ins trigger validation:
    #   1. scope_to_user_hha=True — admin explicitly said "this filter is
    #      bounded by user's HHA scope". Always validate.
    #   2. is_provider_selector=True AND access_mode='hha_provider' —
    #      the provider selector IS the multi-tenant boundary in HHA-mode
    #      apps. Even if the admin forgot to flip scope_to_user_hha, the
    #      selector must enforce the user's scope. (Group-mode apps have
    #      no per-user HHA scope, so we do not enforce there — admins
    #      can still flip scope_to_user_hha=True when they do want it.)
    is_hha_app = (app.access_mode == 'hha_provider')

    filter_values = {}
    for f in page_filters:
        eff_param = f.param_name or f.field_name or ''
        if eff_param:
            url_val  = (kw.get(eff_param) or '').strip()
            should_validate = (
                getattr(f, 'scope_to_user_hha', False)
                or (is_hha_app and getattr(f, 'is_provider_selector', False))
            )
            if (url_val
                    and not is_superadmin
                    and should_validate
                    and not values_in_user_scope(url_val, f, providers)):
                raise ForgedProviderValueError(
                    f'Provider value not in your accessible set '
                    f'for filter {eff_param!r}'
                )
            auto_val = hha_auto_fill.get(eff_param, '')
            if url_val or auto_val:
                filter_values[f.id] = url_val or auto_val
            elif (f.default_strategy or 'static') != 'static':
                filter_values[f.id] = '__DEFERRED__'
            else:
                filter_values[f.id] = f.default_value or ''
        else:
            if (f.default_strategy or 'static') != 'static':
                filter_values[f.id] = '__DEFERRED__'
            else:
                filter_values[f.id] = f.default_value or ''

    # ── Resolve deferred dynamic defaults ────────────────────────────────
    deferred_ids = [fid for fid, val in filter_values.items()
                    if val == '__DEFERRED__']
    if deferred_ids:
        for f in page_filters:
            if f.id in deferred_ids:
                pids = providers.ids if f.scope_to_user_hha and providers else None
                opts = f.get_options(provider_ids=pids)
                filter_values[f.id] = f.compute_default_value(opts)

    filter_values_by_name = {}
    for f in page_filters:
        key = f.param_name or f.field_name
        if key:
            filter_values_by_name[key] = filter_values.get(f.id, '')

    # Derive current_hha_id from whichever param the Provider filter uses.
    # Uses is_provider_selector (admin-configured) — never hardcoded model_name.
    pf_param_name = ''
    _pf = page_filters.filtered(lambda f: f.is_provider_selector)
    if _pf:
        pf_param_name = _pf[0].param_name or _pf[0].field_name or ''
    current_hha_id = (kw.get(pf_param_name) or 'all').strip() if pf_param_name else 'all'

    # Convert multi-select params from CSV strings to tuples for psycopg2.
    from ..utils.sql_params import build_sql_params
    multiselect_params = {
        (f.param_name or f.field_name)
        for f in page_filters if f.is_multiselect
    }
    sql_params = build_sql_params(filter_values_by_name, multiselect_params)

    # Inject user's selected HHA identity for widgets that want a YOU
    # comparison (e.g. ranked_detail_list with YOU indicator).
    sql_params['selected_hha_ccn'] = (
        selected_provider.hha_ccn if selected_provider else None)
    sql_params['selected_hha_id'] = (
        selected_provider.id if selected_provider else None)

    ctx = {
        'selected_hha':          selected_provider,
        'filter_values_by_name': filter_values_by_name,
        'sql_params':            sql_params,
        '_filter_defs':          page_filters.to_filter_defs(),
    }
    return _scope_ctx_for_consumer(ctx, page_filters, consumer)


# ── Widget-level filters ──────────────────────────────────────────────────────

def _apply_widget_filters(widget, kw, portal_ctx):
    """Bind this widget's own filter values (``_wf_<param>`` request params)
    into a COPY of ``portal_ctx``.

    Only params declared on the widget's ``widget_filter_ids`` are read, so a
    caller cannot smuggle arbitrary SQL params through the prefix. Widgets
    with no widget filters get the SAME ctx object back — byte-identical
    behaviour for every existing widget.
    """
    declared = widget.get_widget_filter_declarations()
    if not declared:
        return portal_ctx
    values = parse_widget_filter_kw(kw, declared)
    return apply_widget_filter_values(portal_ctx, declared, values)


# ── Widget scope resolution (shared by /data and the PDF export) ───────────

class InvalidScopeOption(ValueError):
    """Strict mode only: an explicit ``_scope_option_id`` that is not an
    active option (with SQL) of this widget."""


def _resolve_widget_scope(widget, scope_option_id, kw, strict=False):
    """Decide how a widget request is scoped. Pure: never mutates a ctx.

    Returns ``(option, binding)``:
      * ``option`` — the query-mode scope option to execute
        (``execute_option_sql``), or None;
      * ``binding`` — ``(param_name, value)`` for parameter mode (to put in
        ``sql_params``), or None. Computed whenever the widget is in a scope
        mode, exactly like ``api_widget_data`` always did (it is only used
        when no option runs).

    ``strict=False`` is the ``/data`` contract, unchanged: no id → the
    DEFAULT option; a foreign / inactive / SQL-less / non-integer id →
    silently fall back to the widget SQL. ``strict=True`` (PDF export) raises
    ``InvalidScopeOption`` for an explicit id that is not valid instead.
    """
    Option = widget.env['dashboard.widget.scope.option'].sudo()
    option = None
    if widget.scope_query_mode == 'query':
        opt_id = scope_option_id
        if not opt_id:
            default = widget._default_query_scope_option()
            if default:
                opt_id = default.id
        if opt_id:
            try:
                opt = Option.browse(int(opt_id))
                if (opt.exists() and opt.widget_id.id == widget.id
                        and opt.is_active and opt.query_sql):
                    option = opt
            except (ValueError, TypeError):
                pass
            if option is None and strict and scope_option_id:
                raise InvalidScopeOption(
                    f'Scope option {scope_option_id!r} is not valid for widget {widget.id}')

    binding = None
    if widget.scope_mode in ('dependent', 'independent'):
        pname = ''
        if widget.scope_mode == 'dependent' and widget.scope_filter_id:
            pname = (widget.scope_filter_id.param_name
                     or widget.scope_filter_id.field_name or '')
        elif widget.scope_mode == 'independent':
            pname = widget.scope_param_name or ''
        if pname:
            scope_val = (kw.get(pname) or '').strip()
            if scope_val and scope_val.lower() not in ('', 'all'):
                binding = (pname, scope_val)
    return option, binding


# ── Normalise widget data for JSON serialisation ──────────────────────────────

def _normalise_widget_data(data: dict) -> dict:
    """Convert widget data dict into a clean JSON-serialisable form.

    The main transformation: echart_json (a pre-serialised JSON string)
    is parsed back to a dict and stored as echart_option so the entire
    API response is a single consistent JSON object.
    """
    if not isinstance(data, dict):
        return data
    result = dict(data)
    if 'echart_json' in result:
        raw = result.pop('echart_json')
        try:
            result['echart_option'] = json.loads(raw) if raw else {}
        except (json.JSONDecodeError, TypeError):
            result['echart_option'] = {}
    return result


# ── Widget API controller ─────────────────────────────────────────────────────

class PosterraWidgetAPI(http.Controller):

    # ------------------------------------------------------------------ #
    # GET /api/v1/page/<page_key>/config                                  #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/page/<string:page_key>/config',
        type='http',
        auth='none',
        methods=['GET', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_page_config(self, page_key, **kw):
        """Return full page configuration for the React shell.

        Includes: page metadata, app branding, tabs, filter definitions
        with initial options, widget metadata (NOT data), HHA selector,
        and the filter dependency map.

        No widget data is returned here — each widget fetches its own
        data via GET /api/v1/widget/<id>/data.
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        # ── Resolve page ──────────────────────────────────────────────────
        page = request.env['dashboard.page'].sudo().search(
            [('app_id', '=', app.id), ('key', '=', page_key), ('is_active', '=', True)],
            limit=1,
        )
        if not page:
            return _json_error(404, f"Page '{page_key}' not found for app '{app.app_key}'")

        # ── Tabs ──────────────────────────────────────────────────────────
        tabs = page.tab_ids.filtered(lambda t: t.is_active).sorted('sequence')
        tabs_data = [
            {'id': t.id, 'key': t.key, 'name': t.name, 'sequence': t.sequence}
            for t in tabs
        ]

        # ── Filters + initial options ─────────────────────────────────────
        page_filters = request.env['dashboard.page.filter'].sudo().search(
            [('page_id', '=', page.id), ('is_active', '=', True)],
            order='sequence asc',
        )

        # Resolve accessible HHA IDs for scoped filters
        accessible_provider_ids = []
        if app.access_mode == 'hha_provider':
            providers = _get_providers_for_user(user)
            accessible_provider_ids = providers.ids

        # Default filter values (no URL params on config fetch)
        filter_values = {f.id: (f.default_value or '') for f in page_filters}

        # ── Build filter dependency graph (new system) ───────────────────
        dep_records = request.env['dashboard.filter.dependency'].sudo().search(
            [('page_id', '=', page.id)], order='sequence asc',
        )
        filter_dependencies = []
        for d in dep_records:
            # Resolve params with fallback — stored compute may be stale.
            src = d.source_filter_id
            tgt = d.target_filter_id
            src_param = (d.source_param
                         or src.param_name or src.field_name or '') if src else ''
            tgt_param = (d.target_param
                         or tgt.param_name or tgt.field_name or '') if tgt else ''
            filter_dependencies.append({
                'source_filter_id': src.id,
                'source_param':     src_param,
                'target_filter_id': tgt.id,
                'target_param':     tgt_param,
                'propagation':      d.propagation,
                'resets_target':    d.resets_target,
            })

        # Legacy filter_dep_map for backward compat
        filter_dep_map = {}
        filters_data = []
        for f in page_filters:
            eff_param = f.param_name or f.field_name or ''

            # Initial filter options — use new dependency graph for constraints.
            # remote_autocomplete carries NO roster (server search only); skip
            # get_options() entirely so no full-table SELECT runs on config load.
            options = []
            if (f.ui_type != 'remote_autocomplete') and (
                    f.manual_options or (f.model_id and f.field_id)
                    or (f.schema_source_id and f.schema_column_id)):
                # Build constraint_values from incoming dependencies with defaults
                constraint_values = {}
                for d in dep_records:
                    if d.target_filter_id.id == f.id:
                        src_val = filter_values.get(d.source_filter_id.id) or ''
                        if src_val:
                            constraint_values[d.source_filter_id.id] = src_val
                # Fall back to legacy depends_on_filter_id if no new deps
                if not constraint_values and f.depends_on_filter_id:
                    parent_val = filter_values.get(f.depends_on_filter_id.id) or None
                    if parent_val:
                        constraint_values[f.depends_on_filter_id.id] = parent_val
                pids = accessible_provider_ids if f.scope_to_user_hha else None
                options = f.get_options(
                    constraint_values=constraint_values or None,
                    provider_ids=pids,
                )

            # Legacy dependency map
            dep_field_name = (
                (f.depends_on_filter_id.param_name or f.depends_on_filter_id.field_name)
                if f.depends_on_filter_id else ''
            )
            if eff_param and dep_field_name:
                filter_dep_map[eff_param] = dep_field_name

            filters_data.append({
                'id':                    f.id,
                'name':                  f.display_label or f.field_name or f.param_name or '',
                'param_name':            f.param_name or f.field_name or '',
                'field_name':            f.field_name or '',
                # Phase T: only when set — mirrors portal.py's rule.
                **({'tab_key': f.tab_id.key} if f.tab_id else {}),
                'default_value':         f.default_value or '',
                'depends_on_filter_id':  f.depends_on_filter_id.id if f.depends_on_filter_id else None,
                'depends_on_field_name': dep_field_name or None,
                'options':               options,
                'sequence':              f.sequence,
                'scope_to_user_hha':     f.scope_to_user_hha,
                'auto_fill_from_hha':    f.auto_fill_from_hha,
                'placeholder':           f.placeholder or '',
                'is_multiselect':        f.is_multiselect,
                'is_searchable':         f.is_searchable,
                'is_visible':            f.is_visible,
                'include_all_option':    f.include_all_option,
                'hide_all_option':       f.hide_all_option,
                # ui_type drives React's renderer dispatch (was missing on this
                # API path; browser path already sends it). D1 placement + D2
                # remote-search config follow — additive for existing filters.
                'ui_type':               f.ui_type or 'default',
                'display_region':        f.display_region or 'filter_bar',
                'apply_behavior':        f.apply_behavior or 'manual',
                'search_page_size':      f.search_page_size or 50,
                'search_min_chars':      f.search_min_chars or 0,
                'control_width_px':      f.control_width_px or 0,
            })

        # ── Widgets (metadata only) ───────────────────────────────────────
        widgets_raw = request.env['dashboard.widget'].sudo().search(
            [('page_id', '=', page.id), ('is_active', '=', True)],
            order='sequence asc',
        )
        widgets_data = []
        for w in widgets_raw:
            tab_key = w.tab_id.key if w.tab_id else None
            # Typography overrides (only include non-default values)
            typo = w._get_typography_overrides()

            wdata = {
                'id':           w.id,
                'name':         w.name,
                'chart_type':   w.chart_type,
                'col_span':     w.width_pct or {'3': 25, '4': 33, '6': 50, '8': 67, '12': 100}.get(w.col_span, 50),
                'max_col_span': w.max_width_pct or 0,
                'row_span':     w.row_span or 1,
                'chart_height': w.chart_height,
                'tab_id':       w.tab_id.id if w.tab_id else None,
                'tab_key':      tab_key,
                'render_region': w.render_region or 'tab_content',
                'sequence':     w.sequence,
                'projection_consumer': w._is_projection_consumer(),
            }
            if typo:
                wdata.update(typo)
            widgets_data.append(wdata)

        # ── HHA selector (hha_provider apps only) ────────────────────────
        hha_selector = {'options': [], 'current_hha_id': 'all'}
        if app.access_mode == 'hha_provider' and accessible_provider_ids:
            providers = request.env['hha.provider'].sudo().browse(accessible_provider_ids)
            selector_options = []
            if len(providers) > 1:
                selector_options.append({
                    'id':       'all',
                    'label':    f'All {len(providers)} HHAs',
                    'selected': True,
                })
            for p in providers:
                display_name = p.hha_brand_name or p.hha_name
                ccn_label = f"{p.hha_ccn} - {display_name}" if p.hha_ccn else display_name
                selector_options.append({
                    'id':       p.id,
                    'label':    ccn_label,
                    'selected': len(providers) == 1,
                })
            hha_selector = {
                'options':        selector_options,
                'current_hha_id': 'all' if len(providers) > 1 else str(providers[0].id),
            }

        return _json_response({
            'page': {
                'id':   page.id,
                'key':  page.key,
                'name': page.name,
            },
            'app': {
                'id':            app.id,
                'key':           app.app_key,
                'name':          app.name,
                'primary_color': app.primary_color or '#0066cc',
                'tagline':       app.tagline or '',
            },
            'tabs':                tabs_data,
            'filters':             filters_data,
            'filter_dep_map':      filter_dep_map,
            'filter_dependencies': filter_dependencies,
            'widgets':             widgets_data,
            'hha_selector':        hha_selector,
            # Same rule as portal._build_page_config_json: key only when enabled.
            **({'pdf_export': _pdf_export_config(page)} if page.pdf_export_enabled else {}),
            **({'hide_filter_bar_buttons': True} if page.hide_filter_bar_buttons else {}),
        })

    # ------------------------------------------------------------------ #
    # GET /api/v1/widget/<widget_id>/data                                 #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/widget/<int:widget_id>/data',
        type='http',
        auth='none',
        methods=['GET', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_widget_data(self, widget_id, **kw):
        """Return computed data for a single widget.

        Query parameters should match the page's filter field names, e.g.:
            ?hha_state=Arkansas&hha_county=Pulaski&year=2024&hha_id=123

        The computation is identical to QWeb rendering — only the delivery
        format changes (JSON vs QWeb context).

        Response shape:
            {
              "widget_id": <int>,
              "chart_type": "<type>",
              "data": {
                "echart_option": {...}   // for ECharts widget types
                -- or --
                "formatted_value": "...", "label": "..."  // for kpi / status_kpi
                -- or --
                "cols": [...], "rows": [[...]]  // for table
                -- etc --
              }
            }
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        # ── Load widget ───────────────────────────────────────────────────
        widget = request.env['dashboard.widget'].sudo().browse(widget_id)
        if not widget.exists() or not widget.is_active:
            return _json_error(404, f'Widget {widget_id} not found or inactive')

        # ── Access control: widget must belong to the JWT's app ───────────
        if widget.page_id.app_id.id != app.id:
            return _json_error(403, 'Widget does not belong to your app')

        # ── Build portal_ctx from query params ────────────────────────────
        # ForgedProviderValueError must be caught BEFORE Exception so it
        # surfaces as 403, not 500 (the generic catch is below).
        from ..utils.access import ForgedProviderValueError
        try:
            portal_ctx = _build_portal_ctx(widget.page_id, user, app, kw,
                                           consumer=widget)
        except ForgedProviderValueError as exc:
            _logger.info('api_widget_data: forged provider value widget=%s: %s', widget_id, exc)
            return _json_error(403, str(exc))
        except Exception as exc:
            _logger.warning('api_widget_data: portal_ctx error widget=%s: %s', widget_id, exc)
            return _json_error(500, f'Context build error: {exc}')

        # ── Widget-level filters (declared params only; no-op otherwise) ──
        portal_ctx = _apply_widget_filters(widget, kw, portal_ctx)

        # ── Map choropleth drill params (validated) ───────────────────────
        # Normalise + inject the drill request into sql_params. The scope
        # option / widget decides via _effective_map_level whether the drill is
        # actually honored, and clears these if it falls back to state (defense
        # in depth). Only whitelisted, format-checked values are injected —
        # never raw request keys, and only for map widgets.
        if widget.chart_type in ('map', 'albers_choropleth'):
            _raw_lvl = (kw.get('_map_level') or '').strip().lower()
            if _raw_lvl in ('state', 'county'):
                portal_ctx['sql_params']['_map_level'] = _raw_lvl
                if _raw_lvl == 'county':
                    _dc = (kw.get('_drill_state_code') or '').strip().upper()
                    _df = (kw.get('_drill_state_fips') or '').strip()
                    if len(_dc) == 2 and _dc.isalpha():
                        portal_ctx['sql_params']['_drill_state_code'] = _dc
                    if len(_df) == 2 and _df.isdigit():
                        portal_ctx['sql_params']['_drill_state_fips'] = _df

        # ── Widget-scoped control override ───────────────────────────────
        # Shared resolver (also used by the PDF export). Non-strict = the
        # historical /data contract: no option id on a "Different SQL Per
        # Option" widget → the DEFAULT option (same rule as the page's first
        # paint); an invalid id silently falls back to the widget SQL below.
        _scope_option_id = kw.pop('_scope_option_id', None)
        _scope_opt, _scope_binding = _resolve_widget_scope(
            widget, _scope_option_id, kw, strict=False)

        if _scope_opt:
            # Query Mode: use the selected option's SQL instead of widget's
            try:
                raw_data = _scope_opt.execute_option_sql(portal_ctx)
                clean_data = _normalise_widget_data(raw_data)
                return _json_response({
                    'widget_id':  widget.id,
                    'chart_type': widget.chart_type,
                    'data':       clean_data,
                    '_scope_option_id': _scope_opt.id,
                })
            except (ValueError, TypeError):
                pass  # fall through to normal execution

        if _scope_binding:
            # Parameter Mode: inject scope param into sql_params
            portal_ctx['sql_params'][_scope_binding[0]] = _scope_binding[1]

        # ── Execute widget data logic ─────────────────────────────────────
        raw_data = widget.get_portal_data(portal_ctx)

        # ── Normalise for JSON (parse echart_json string → echart_option dict)
        clean_data = _normalise_widget_data(raw_data)

        return _json_response({
            'widget_id':  widget.id,
            'chart_type': widget.chart_type,
            'data':       clean_data,
        })

    # ------------------------------------------------------------------ #
    # GET/POST /api/v1/widget/<widget_id>/download                        #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/widget/<int:widget_id>/download',
        type='http',
        auth='none',
        methods=['GET', 'POST', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_widget_download(self, widget_id, **kw):
        """Download a widget's underlying data as a CSV or XLSX file.

        GET  — server SQL export. Query params match the page's filter
               param names (same contract as /data), plus:
                   _format          csv | xlsx           (required)
                   _scope_option_id active scope option  (optional)
                   _map_level / _drill_state_*           (map widgets)
               SQL priority: widget.download_sql > active query-mode scope
               option SQL > widget.query_sql (ORM widgets use read_group).

        POST — AG Grid filtered-rows export (table widgets WITHOUT a custom
               Download SQL only). Serializes the client-visible rows the
               grid holds after in-table filters/search/sort — this is NOT
               a database export; rows are client-provided and the gate,
               caps and formula guards are about enforcement consistency.
               Body: {"_format": "csv"|"xlsx",
                      "columns": [{"key": <colId>, "label": <header>}],
                      "rows":    [{<colId>: value, ...}, ...]}

        The button is client-side cosmetics — download_enabled is enforced
        HERE (403 when off), and the format must be one the admin allowed.
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        # ── Load widget + access control (mirrors api_widget_data) ────────
        widget = request.env['dashboard.widget'].sudo().browse(widget_id)
        if not widget.exists() or not widget.is_active:
            return _json_error(404, f'Widget {widget_id} not found or inactive')
        if widget.page_id.app_id.id != app.id:
            return _json_error(403, 'Widget does not belong to your app')
        if not widget.download_enabled:
            return _json_error(403, 'Download is not enabled for this widget')

        # ── Format: reserved param `_format` (GET) / body key (POST) ──────
        # Popped from kw BEFORE _build_portal_ctx so it can never collide
        # with an admin-created page filter.
        is_post = request.httprequest.method == 'POST'
        body = _get_request_json() if is_post else {}
        raw_fmt = body.get('_format') if is_post else kw.pop('_format', '')
        fmt = str(raw_fmt or '').strip().lower()
        if fmt not in ('csv', 'xlsx'):
            return _json_error(400, "Invalid or missing _format (expected 'csv' or 'xlsx')")
        allowed_fmt = widget.download_formats or 'csv'
        if allowed_fmt != 'both' and fmt != allowed_fmt:
            return _json_error(400, f"Format '{fmt}' is not enabled for this widget")

        # ── POST: AG Grid filtered-rows export ────────────────────────────
        if is_post:
            if widget.chart_type != 'table' or (widget.download_sql or '').strip():
                return _json_error(
                    400, 'Rows export is only available for table widgets '
                         'without a custom Download SQL')
            columns = body.get('columns') or []
            rows_in = body.get('rows') or []
            if not isinstance(columns, list) or not columns:
                return _json_error(400, 'columns must be a non-empty list')
            if len(columns) > _DOWNLOAD_MAX_COLUMNS:
                return _json_error(400, f'Too many columns (max {_DOWNLOAD_MAX_COLUMNS})')
            if not isinstance(rows_in, list):
                return _json_error(400, 'rows must be a list')
            if not all(isinstance(c, dict) and c.get('key') for c in columns):
                return _json_error(400, 'each column needs a non-empty key')
            if not all(isinstance(r, dict) for r in rows_in):
                return _json_error(400, 'each row must be an object keyed by column key')
            cap = min(widget.download_row_limit or DOWNLOAD_MAX_ROWS,
                      DOWNLOAD_MAX_ROWS)
            if len(rows_in) > cap:
                return _json_error(400, f'Too many rows (max {cap})')
            col_keys = [str(c['key']) for c in columns]
            col_labels = [str(c.get('label') or c['key']) for c in columns]
            matrix = [[r.get(k) for k in col_keys] for r in rows_in]
            payload = (_serialize_csv(col_labels, matrix) if fmt == 'csv'
                       else _serialize_xlsx(col_labels, matrix))
            return _download_response(
                payload, fmt, _download_filename(widget, fmt), truncated=False)

        # ── GET: server SQL export ─────────────────────────────────────────
        # Reserved params popped before ctx build (never filter values).
        _scope_option_id = kw.pop('_scope_option_id', None)

        from ..utils.access import ForgedProviderValueError
        try:
            portal_ctx = _build_portal_ctx(widget.page_id, user, app, kw,
                                           consumer=widget)
        except ForgedProviderValueError as exc:
            _logger.info('api_widget_download: forged provider value widget=%s: %s',
                         widget_id, exc)
            return _json_error(403, str(exc))
        except Exception as exc:
            _logger.warning('api_widget_download: portal_ctx error widget=%s: %s',
                            widget_id, exc)
            return _json_error(500, f'Context build error: {exc}')

        # ── Widget-level filters ("download what you see") ────────────────
        portal_ctx = _apply_widget_filters(widget, kw, portal_ctx)

        # ── Map choropleth drill params (same whitelist as /data) ─────────
        if widget.chart_type in ('map', 'albers_choropleth'):
            _raw_lvl = (kw.get('_map_level') or '').strip().lower()
            if _raw_lvl in ('state', 'county'):
                portal_ctx['sql_params']['_map_level'] = _raw_lvl
                if _raw_lvl == 'county':
                    _dc = (kw.get('_drill_state_code') or '').strip().upper()
                    _df = (kw.get('_drill_state_fips') or '').strip()
                    if len(_dc) == 2 and _dc.isalpha():
                        portal_ctx['sql_params']['_drill_state_code'] = _dc
                    if len(_df) == 2 and _df.isdigit():
                        portal_ctx['sql_params']['_drill_state_fips'] = _df

        # ── Widget-scoped control (same guards as /data) ───────────────────
        scope_opt = None
        # No option id → the default option (same rule as /data and the
        # page's first paint), so a download matches what is on screen.
        if widget.scope_query_mode == 'query' and not _scope_option_id:
            _default_opt = widget._default_query_scope_option()
            if _default_opt:
                _scope_option_id = _default_opt.id
        if widget.scope_query_mode == 'query' and _scope_option_id:
            # Query Mode: download the ACTIVE option's rows ("what you see").
            # The record is passed to get_download_data — never
            # execute_option_sql, which returns chart-formatted data.
            try:
                opt = request.env['dashboard.widget.scope.option'].sudo().browse(
                    int(_scope_option_id))
                if (opt.exists() and opt.widget_id.id == widget.id
                        and opt.is_active and opt.query_sql):
                    scope_opt = opt
            except (ValueError, TypeError):
                pass  # fall through to widget SQL

        if widget.scope_mode in ('dependent', 'independent'):
            # Parameter Mode: inject scope param into sql_params
            pname = ''
            if widget.scope_mode == 'dependent' and widget.scope_filter_id:
                pname = (widget.scope_filter_id.param_name
                         or widget.scope_filter_id.field_name or '')
            elif widget.scope_mode == 'independent':
                pname = widget.scope_param_name or ''
            if pname:
                scope_val = (kw.get(pname) or '').strip()
                if scope_val and scope_val.lower() not in ('', 'all'):
                    portal_ctx['sql_params'][pname] = scope_val

        # ── Execute + serialize ────────────────────────────────────────────
        try:
            cols, rows, truncated = widget.get_download_data(
                portal_ctx, scope_option=scope_opt)
        except ValueError as exc:
            return _json_error(400, str(exc))
        except Exception as exc:
            _logger.warning('api_widget_download: widget=%s error: %s',
                            widget_id, exc)
            return _json_error(
                500, 'Download failed — check the widget/download SQL configuration')
        if not cols:
            return _json_error(
                400, 'Download produced no columns — check the SQL configuration')

        payload = (_serialize_csv(cols, rows) if fmt == 'csv'
                   else _serialize_xlsx(cols, rows))
        return _download_response(
            payload, fmt, _download_filename(widget, fmt), truncated=truncated)

    # ------------------------------------------------------------------ #
    # GET /api/v1/widget/<widget_id>/detail                               #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/widget/<int:widget_id>/detail',
        type='http',
        auth='none',
        methods=['GET', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_widget_detail(self, widget_id, **kw):
        """Return detail data for one expanded row of a ranked_detail_list.

        Query parameters:
            row_key           — primary key value of the expanded master row
            _scope_option_id  — optional; Mode B scope option id. When set,
                                the option's ranked_detail_config overrides
                                the widget's.
            (plus standard page filter params)
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        _scope_option_id = kw.pop('_scope_option_id', None)
        row_key = kw.pop('row_key', '')
        # detail_type='drawer' → generic Detail Drawer for table widgets;
        # otherwise the legacy ranked_detail_list path.
        detail_type = kw.pop('detail_type', '')

        widget = request.env['dashboard.widget'].sudo().browse(widget_id)
        if not widget.exists() or not widget.is_active:
            return _json_error(404, f'Widget {widget_id} not found')
        if widget.page_id.app_id.id != app.id:
            return _json_error(403, 'Widget does not belong to your app')
        if detail_type == 'drawer':
            if not widget._get_detail_drawer_config().get('enabled'):
                return _json_error(400, 'Widget has no enabled Detail Drawer')
        elif widget.chart_type != 'ranked_detail_list':
            return _json_error(400, 'Widget is not a ranked_detail_list')

        if not row_key:
            return _json_error(400, 'row_key parameter is required')

        from ..utils.access import ForgedProviderValueError
        try:
            portal_ctx = _build_portal_ctx(widget.page_id, user, app, kw,
                                           consumer=widget)
        except ForgedProviderValueError as exc:
            return _json_error(403, str(exc))
        except Exception as exc:
            return _json_error(500, f'Context build error: {exc}')

        # ── Widget-level filters (detail SQL sees the same binds) ─────────
        portal_ctx = _apply_widget_filters(widget, kw, portal_ctx)

        # Detail Drawer: resolve all sql-backed sections in one request and
        # return section-keyed named-row-object results (portal context already
        # rebuilt above, so %(param)s / {where_clause} / %(row_key)s resolve
        # exactly like ranked-detail SQL, and tenant scoping holds).
        if detail_type == 'drawer':
            try:
                providers = _get_providers_for_user(user)
            except Exception:  # noqa: BLE001 — only provider-scoped types need them
                providers = None
            drawer_data = widget._execute_drawer_detail(
                row_key, portal_ctx, user=user, providers=providers)
            return _json_response({
                'widget_id': widget.id,
                'row_key': row_key,
                **drawer_data,
            })

        # Mode B: use option's detail_config instead of widget's
        override_config = None
        if _scope_option_id and widget.scope_query_mode == 'query':
            try:
                opt = request.env['dashboard.widget.scope.option'].sudo().browse(
                    int(_scope_option_id))
                if (opt.exists() and opt.widget_id.id == widget.id
                        and opt.is_active and opt.ranked_detail_config):
                    import json as _json_mod
                    try:
                        override_config = _json_mod.loads(
                            opt.ranked_detail_config or '{}') or {}
                    except (ValueError, TypeError):
                        override_config = None
            except (ValueError, TypeError):
                override_config = None

        detail_data = widget._execute_detail_sql(
            row_key, portal_ctx, override_config=override_config)

        return _json_response({
            'widget_id': widget.id,
            'row_key': row_key,
            **detail_data,
        })

    # ------------------------------------------------------------------ #
    # GET /api/v1/section/<section_id>/data                                #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/section/<int:section_id>/data',
        type='http',
        auth='none',
        methods=['GET', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_section_data(self, section_id, **kw):
        """Return computed data for a section with optional scope override.

        Query parameters should match the page's filter field names plus an
        optional scope param (e.g. ?hha_state=Texas&year=2024).

        Response shape:
            {
              "section_id": <int>,
              "section_type": "<type>",
              "data": { ... }
            }
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        section = request.env['dashboard.page.section'].sudo().browse(section_id)
        if not section.exists() or not section.is_active:
            return _json_error(404, f'Section {section_id} not found or inactive')

        if section.page_id.app_id.id != app.id:
            return _json_error(403, 'Section does not belong to your app')

        from ..utils.access import ForgedProviderValueError
        try:
            portal_ctx = _build_portal_ctx(section.page_id, user, app, kw,
                                           consumer=section)
        except ForgedProviderValueError as exc:
            _logger.info('api_section_data: forged provider value section=%s: %s', section_id, exc)
            return _json_error(403, str(exc))
        except Exception as exc:
            _logger.warning('api_section_data: portal_ctx error section=%s: %s', section_id, exc)
            return _json_error(500, f'Context build error: {exc}')

        # Extract scope override — the scope param is passed as a regular
        # query param alongside page filters.  The section's scope_param_name
        # (or linked filter's param_name) determines which param to override.
        scope_overrides = None
        if section.scope_mode == 'dependent' and section.scope_filter_id:
            pname = section.scope_filter_id.param_name or section.scope_filter_id.field_name
            if pname and kw.get(pname):
                scope_overrides = {pname: kw[pname]}
        elif section.scope_mode == 'independent' and section.scope_param_name:
            pname = section.scope_param_name
            if pname and kw.get(pname):
                scope_overrides = {pname: kw[pname]}

        data = section.get_portal_data(portal_ctx, scope_overrides=scope_overrides)

        return _json_response({
            'section_id':   section.id,
            'section_type': section.section_type,
            'data':         data,
        })

    # ------------------------------------------------------------------ #
    # GET /api/v1/filters/cascade                                         #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/filters/cascade',
        type='http',
        auth='none',
        methods=['GET', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_filters_cascade(self, **kw):
        """Return dynamic options for a cascade-dependent filter.

        Called by React when the parent filter value changes (e.g. State →
        County, County → Locations).

        Query parameters:
            filter_id     — ID of the dashboard.page.filter to refresh
            parent_value  — current value of the parent filter (e.g. 'Arkansas')

        Response:
            {"filter_id": <int>, "options": [{"value":"...", "label":"..."}, ...]}
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        filter_id_str = (kw.get('filter_id') or '').strip()
        parent_value  = (kw.get('parent_value') or '').strip() or None

        if not filter_id_str:
            return _json_error(400, 'filter_id is required')

        try:
            fid = int(filter_id_str)
        except ValueError:
            return _json_error(400, 'filter_id must be an integer')

        # ── Load filter ───────────────────────────────────────────────────
        f = request.env['dashboard.page.filter'].sudo().browse(fid)
        if not f.exists():
            return _json_error(404, f'Filter {fid} not found')

        # ── Access control: filter must belong to the JWT's app ───────────
        if f.page_id.app_id.id != app.id:
            return _json_error(403, 'Filter does not belong to your app')

        # ── Resolve provider_ids for scoped filters ───────────────────────
        accessible = _get_providers_for_user(user)
        provider_ids = None
        if f.scope_to_user_hha:
            provider_ids = accessible.ids or None

        # ── Forgery validation: parent_value must be in user's scope when
        # the parent filter is provider-scoped. Without this, a forged
        # parent_value flows into ``f.get_options(parent_value=...)`` and
        # the resulting SQL queries another tenant's options.
        from ..utils.access import (
            ForgedProviderValueError, assert_provider_url_values_authorised,
        )
        from .portal import _is_dashboard_admin
        is_superadmin = _is_dashboard_admin(user)
        parent = f.depends_on_filter_id
        if parent and parent_value:
            try:
                assert_provider_url_values_authorised(
                    {parent: parent_value},
                    f.page_id.filter_ids, app, accessible, is_superadmin,
                )
            except ForgedProviderValueError as exc:
                _logger.info('api_filters_cascade: forged parent_value filter=%s: %s', fid, exc)
                return _json_error(403, str(exc))

        # ── Fetch options ─────────────────────────────────────────────────
        try:
            options = f.get_options(
                parent_value=parent_value,
                provider_ids=provider_ids,
            )
        except Exception as exc:
            _logger.warning('api_filters_cascade filter=%s error: %s', fid, exc)
            return _json_error(500, f'Options fetch error: {exc}')

        return _json_response({
            'filter_id': fid,
            'options':   options,
        })

    # ------------------------------------------------------------------ #
    # GET /api/v1/filters/cascade/multi                                    #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/filters/cascade/multi',
        type='http',
        auth='none',
        methods=['GET', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_filters_cascade_multi(self, **kw):
        """Return dynamic options for a filter constrained by multiple sources.

        Called by React when any filter in a multi-directional dependency
        graph changes.

        Query parameters:
            filter_id    — ID of the target filter to refresh
            constraints  — JSON object: {"<source_filter_id>": "<value>", ...}

        Response:
            {"filter_id": <int>, "options": [{"value":"...", "label":"..."}, ...]}
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        filter_id_str = (kw.get('filter_id') or '').strip()
        constraints_json = (kw.get('constraints') or '').strip()
        all_values_json = (kw.get('all_values') or '').strip()

        if not filter_id_str:
            return _json_error(400, 'filter_id is required')

        try:
            fid = int(filter_id_str)
        except ValueError:
            return _json_error(400, 'filter_id must be an integer')

        # Parse constraints JSON
        constraint_values = None
        if constraints_json:
            try:
                raw = json.loads(constraints_json)
                if isinstance(raw, dict):
                    constraint_values = {
                        int(k): str(v) for k, v in raw.items()
                        if str(v).strip() and str(v).strip() != 'all'
                    }
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                return _json_error(400, f'Invalid constraints JSON: {exc}')

        # Parse all_values JSON (full filter state: {param_name: value})
        all_filter_values = None
        if all_values_json:
            try:
                raw_all = json.loads(all_values_json)
                if isinstance(raw_all, dict):
                    all_filter_values = {
                        str(k): str(v) for k, v in raw_all.items()
                        if str(v).strip() and str(v).strip() != 'all'
                    }
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                return _json_error(400, f'Invalid all_values JSON: {exc}')

        # ── Load filter ───────────────────────────────────────────────────
        f = request.env['dashboard.page.filter'].sudo().browse(fid)
        if not f.exists():
            return _json_error(404, f'Filter {fid} not found')

        # ── Access control ────────────────────────────────────────────────
        if f.page_id.app_id.id != app.id:
            return _json_error(403, 'Filter does not belong to your app')

        # ── Resolve provider_ids for scoped filters ───────────────────────
        accessible = _get_providers_for_user(user)
        provider_ids = None
        if f.scope_to_user_hha:
            provider_ids = accessible.ids or None

        # ── Forgery validation: client-supplied constraint_values
        # (keyed by source filter id) AND all_filter_values (keyed by
        # param_name) MUST not contain values forged for provider-scoped
        # filters. Without this, the cascade builds option SQL using
        # another tenant's CCN as a constraint.
        from ..utils.access import (
            ForgedProviderValueError, assert_provider_url_values_authorised,
        )
        from .portal import _is_dashboard_admin
        is_superadmin = _is_dashboard_admin(user)
        page_filters_for_validation = f.page_id.filter_ids
        try:
            if constraint_values:
                assert_provider_url_values_authorised(
                    constraint_values,
                    page_filters_for_validation, app, accessible, is_superadmin,
                )
            if all_filter_values:
                assert_provider_url_values_authorised(
                    all_filter_values,
                    page_filters_for_validation, app, accessible, is_superadmin,
                )
        except ForgedProviderValueError as exc:
            _logger.info('api_filters_cascade_multi: forged value filter=%s: %s', fid, exc)
            return _json_error(403, str(exc))

        # Phase T: a foreign tab's value must not constrain THIS target's
        # options (defense in depth for constraint_values — cross-tab edges
        # are already rejected at save — and the real gate for all_values).
        constraint_values = _drop_foreign_tab_values(
            f, page_filters_for_validation, constraint_values,
            keyed_by='filter_id')
        all_filter_values = _drop_foreign_tab_values(
            f, page_filters_for_validation, all_filter_values)

        # ── Strip stale downstream values from all_filter_values ─────────
        # When a source filter changes (e.g. Provider), its resets_target
        # edges mean the target values (State, County, City) are about to be
        # reset.  Their OLD values must NOT constrain sibling option queries.
        if all_filter_values and constraint_values:
            # 1. Strip the target filter's own param (it's being refreshed)
            target_param = f.param_name or f.field_name or ''
            if target_param and target_param in all_filter_values:
                all_filter_values = dict(all_filter_values)
                del all_filter_values[target_param]

            # 2. Strip params of all filters that are resets_target targets
            #    of any source filter in constraints (they're being reset too)
            source_ids = list(constraint_values.keys())
            if source_ids:
                reset_deps = request.env['dashboard.filter.dependency'].sudo().search([
                    ('source_filter_id', 'in', source_ids),
                    ('resets_target', '=', True),
                ])
                reset_params = set()
                for dep in reset_deps:
                    tp = dep.target_filter_id.param_name or dep.target_filter_id.field_name or ''
                    if tp:
                        reset_params.add(tp)
                if reset_params:
                    all_filter_values = {
                        k: v for k, v in all_filter_values.items()
                        if k not in reset_params
                    }

        # ── Fetch options ─────────────────────────────────────────────────
        # Held at DEBUG: constraint_values + all_filter_values can carry
        # CCN / state / county user-facing data; not appropriate for
        # long-retention production logs. The summary ``returned %d
        # options`` line below stays at INFO for ops visibility.
        _logger.debug(
            '[CASCADE-API] cascade/multi: target_filter=%s(id=%s), '
            'constraint_values=%s, all_filter_values=%s, provider_ids=%s',
            f.display_label, fid, constraint_values, all_filter_values, provider_ids,
        )
        try:
            options = f.get_options(
                constraint_values=constraint_values,
                provider_ids=provider_ids,
                all_filter_values=all_filter_values,
            )
        except Exception as exc:
            _logger.warning('api_filters_cascade_multi filter=%s error: %s', fid, exc)
            return _json_error(500, f'Options fetch error: {exc}')

        _logger.info('[CASCADE-API] cascade/multi: filter=%s returned %d options', fid, len(options))
        return _json_response({
            'filter_id': fid,
            'options':   options,
        })

    # ------------------------------------------------------------------ #
    # GET /api/v1/page/<page_id>/badges                                    #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/page/<int:page_id>/badges',
        type='http',
        auth='none',
        methods=['GET', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_page_badges(self, page_id, **kw):
        """Return badge values for a page, using current filter params.

        Called by React BadgeBar when filters change (Apply).
        Uses the same _build_portal_ctx() as widget/section endpoints.
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        page = request.env['dashboard.page'].sudo().browse(page_id)
        if not page.exists():
            return _json_error(404, f'Page {page_id} not found')
        if page.app_id.id != app.id:
            return _json_error(403, 'Page does not belong to your app')

        from ..utils.access import ForgedProviderValueError
        try:
            portal_ctx = _build_portal_ctx(page, user, app, kw,
                                           consumer=page)  # badges: global-only scope
        except ForgedProviderValueError as exc:
            _logger.info('api_page_badges: forged provider value page=%s: %s', page_id, exc)
            return _json_error(403, str(exc))
        except Exception as exc:
            _logger.warning('api_page_badges: portal_ctx error page=%s: %s', page_id, exc)
            return _json_error(500, f'Context build error: {exc}')

        active_badges = page.badge_ids.filtered(lambda b: b.is_active)
        badges = []
        for badge in active_badges:
            value = badge.execute_badge_sql(portal_ctx)
            badges.append({
                'id': badge.id,
                'icon': badge.icon or '',
                'value': value or '',
                'font_size': badge.font_size or 0,
                'text_color': badge.text_color or '',
                'icon_color': badge.icon_color or '',
                'is_link': badge.is_link,
                'placement': badge.placement or 'below_header_end',
                'badge_style': badge.badge_style or 'text',
                'sequence': badge.sequence,
            })

        return _json_response({'badges': badges})

    # ------------------------------------------------------------------ #
    # POST /api/v1/filters/resolve                                        #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/filters/resolve',
        type='http',
        auth='none',
        methods=['POST', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_filters_resolve(self, **kw):
        """Batch-resolve the full cascade DAG in a single round-trip.

        Instead of the frontend making N sequential HTTP calls (one per
        cascade tier), this endpoint accepts the changed filter + current
        state and walks the entire dependency graph server-side.

        Request body (JSON):
            {
              "page_id": <int>,
              "changed_filter_id": <int>,
              "changed_value": "<str>",
              "current_values": { "<param_name>": "<value>", ... }
            }

        Response:
            {
              "updated_filters": {
                "<filter_id>": {
                  "param_name": "<str>",
                  "options": [{"value":"...", "label":"..."}, ...],
                  "new_value": "<str>",
                  "value_changed": true|false
                },
                ...
              }
            }
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        # Parse JSON body
        try:
            body = json.loads(request.httprequest.get_data(as_text=True) or '{}')
        except json.JSONDecodeError as exc:
            return _json_error(400, f'Invalid JSON body: {exc}')

        page_id = body.get('page_id')
        changed_filter_id = body.get('changed_filter_id')
        changed_value = body.get('changed_value', '')
        current_values = body.get('current_values', {})

        if not page_id or not changed_filter_id:
            return _json_error(400, 'page_id and changed_filter_id are required')

        try:
            page_id = int(page_id)
            changed_filter_id = int(changed_filter_id)
        except (ValueError, TypeError):
            return _json_error(400, 'page_id and changed_filter_id must be integers')

        # ── Load page and validate access ──────────────────────────────────
        page = request.env['dashboard.page'].sudo().browse(page_id)
        if not page.exists() or page.app_id.id != app.id:
            return _json_error(404, 'Page not found or access denied')

        # Normalise ``current_values`` to a string-valued dict BEFORE
        # validation. Two coercions:
        #   1. dict(): handles arrays of [key, value] pairs (a previous
        #      version of this fix gated on ``isinstance(..., dict)`` and
        #      array-of-pairs payloads bypassed validation).
        #   2. str() on values: JSON can deliver ints / lists / objects
        #      in fields the contract expects as strings. Without this,
        #      ``values_in_user_scope`` would call ``.strip()`` on an
        #      int and raise AttributeError → 500. Coerce up-front.
        # Malformed shapes (non-dict, non-pair-iterable) return 400.
        if current_values:
            try:
                current_values = (
                    current_values if isinstance(current_values, dict)
                    else dict(current_values)
                )
            except (TypeError, ValueError) as exc:
                return _json_error(400,
                                   f'Invalid current_values: must be a dict '
                                   f'or sequence of [key, value] pairs ({exc})')
            current_values = {
                k: ('' if v is None else str(v))
                for k, v in current_values.items()
            }
        else:
            current_values = {}

        # Stringify changed_value too — same JSON coercion concern.
        if changed_value is None:
            changed_value = ''
        elif not isinstance(changed_value, str):
            changed_value = str(changed_value)

        # ── Forgery validation: ``changed_value`` (bound to
        # ``changed_filter_id``) and every entry in ``current_values``
        # MUST not be forged for provider-scoped filters. The cascade
        # walker uses these as constraints when fetching options for
        # downstream filters — without validation, a forged provider
        # value silently builds option SQL against another tenant.
        from ..utils.access import (
            ForgedProviderValueError, assert_provider_url_values_authorised,
        )
        from .portal import _is_dashboard_admin
        is_superadmin = _is_dashboard_admin(user)
        accessible = _get_providers_for_user(user)
        try:
            if changed_value:
                assert_provider_url_values_authorised(
                    {changed_filter_id: changed_value},
                    page.filter_ids, app, accessible, is_superadmin,
                )
            if current_values:
                assert_provider_url_values_authorised(
                    current_values,
                    page.filter_ids, app, accessible, is_superadmin,
                )
        except ForgedProviderValueError as exc:
            _logger.info('api_filters_resolve: forged value page=%s: %s', page_id, exc)
            return _json_error(403, str(exc))

        # ── Load all dependencies for this page ────────────────────────────
        deps = request.env['dashboard.filter.dependency'].sudo().search([
            ('page_id', '=', page_id),
        ])

        # Build adjacency: source_id → [(target_id, edge)]
        source_to_targets = {}
        target_to_sources = {}
        filters_on_page = {}

        page_filters = page.filter_ids
        for f in page_filters:
            filters_on_page[f.id] = f

        for dep in deps:
            sid = dep.source_filter_id.id
            tid = dep.target_filter_id.id
            source_to_targets.setdefault(sid, []).append({
                'target_id': tid,
                'propagation': dep.propagation,
                'resets_target': dep.resets_target,
            })
            target_to_sources.setdefault(tid, []).append({
                'source_id': sid,
                'source_param': dep.source_param,
            })

        # ── Update snapshot with changed value ──────────────────────────────
        changed_filter = filters_on_page.get(changed_filter_id)
        if not changed_filter:
            return _json_error(404, f'Filter {changed_filter_id} not found on page')

        snapshot = dict(current_values)
        changed_param = changed_filter.param_name or changed_filter.field_name
        snapshot[changed_param] = changed_value
        # The values the client actually holds, captured BEFORE the pre-clear
        # below blanks reset targets in ``snapshot``. A reset branch must
        # report ``value_changed`` against THIS, not the pre-cleared snapshot:
        # comparing against the snapshot made every reset read '' → '' →
        # "unchanged", and the client (which applies ``new_value`` only when
        # ``value_changed`` is true) kept the stale value selected.
        original_values = dict(snapshot)

        # Pre-clear ALL reachable filters with resets_target=True, not just
        # direct targets.  In bidirectional/cyclic graphs, a filter reachable
        # through a chain of edges would otherwise contribute stale constraint
        # values (e.g., switching from a CA to TX provider would still see
        # County=LA and City=Burbank when refreshing State's options).
        to_clear = set()
        clear_seen = {changed_filter_id}
        clear_stack = [changed_filter_id]
        while clear_stack:
            node_id = clear_stack.pop()
            for edge in source_to_targets.get(node_id, []):
                tid = edge['target_id']
                if tid in clear_seen:
                    continue
                clear_seen.add(tid)
                if edge['resets_target']:
                    to_clear.add(tid)
                clear_stack.append(tid)  # keep walking even if this edge doesn't reset

        for tid in to_clear:
            tf = filters_on_page.get(tid)
            if tf:
                tp = tf.param_name or tf.field_name
                if tp and snapshot.get(tp):
                    snapshot[tp] = ''

        # ── Walk DAG using BFS (Kahn's-inspired) ───────────────────────────
        updated_filters = {}
        visited = {changed_filter_id}
        queue = [changed_filter_id]  # BFS queue

        _logger.info(
            '[RESOLVE] START: page=%s, changed=%s(id=%s), value="%s"',
            page_id, changed_param, changed_filter_id, changed_value,
        )

        while queue:
            current_id = queue.pop(0)
            targets = source_to_targets.get(current_id, [])

            for edge in targets:
                tid = edge['target_id']
                if tid in visited:
                    continue  # cycle/revisit prevention

                target_filter = filters_on_page.get(tid)
                if not target_filter:
                    continue

                target_param = target_filter.param_name or target_filter.field_name

                # Check optional propagation: skip if target has value
                if edge['propagation'] == 'optional':
                    current_target_val = snapshot.get(target_param, '')
                    if current_target_val and current_target_val != 'all':
                        continue

                visited.add(tid)

                # Build constraints from ALL sources of this target
                sources = target_to_sources.get(tid, [])
                constraint_values = {}
                for src in sources:
                    src_param = src['source_param']
                    val = snapshot.get(src_param, '')
                    if val and val != 'all':
                        constraint_values[src['source_id']] = val

                # Build all_filter_values from snapshot — Phase T: scoped
                # per TARGET (foreign-tab values must not constrain it).
                all_filter_values = _drop_foreign_tab_values(
                    target_filter, page_filters,
                    {k: v for k, v in snapshot.items() if v and v != 'all'})

                # Resolve provider_ids for scoped filters
                provider_ids = None
                if target_filter.scope_to_user_hha:
                    accessible = _get_providers_for_user(user)
                    provider_ids = accessible.ids or None

                # ── Remote-autocomplete target: NEVER enumerate the roster. ──
                # resets_target=True → clear the value (no options). Otherwise
                # re-hydrate the current value under the NEW constraints: keep
                # it (with just its hydrated label as options) if still
                # valid/authorised, else clear. A transient hydrate error keeps
                # the current selection rather than dropping it on a blip.
                if target_filter.ui_type == 'remote_autocomplete':
                    old_value = snapshot.get(target_param, '')
                    options = []
                    new_value = old_value
                    value_changed = False
                    if edge['resets_target']:
                        new_value = ''
                        value_changed = (
                            new_value != original_values.get(target_param, ''))
                    elif old_value:
                        # search/hydrate key constraints on the filter RECORD
                        # (not the int id get_options' constraint_values uses).
                        rec_constraints = {}
                        for src in target_to_sources.get(tid, []):
                            src_rec = filters_on_page.get(src['source_id'])
                            sval = snapshot.get(src['source_param'], '')
                            if src_rec and sval and sval != 'all':
                                rec_constraints[src_rec] = sval
                        try:
                            hydrated = target_filter.hydrate_options(
                                [old_value],
                                constraints=rec_constraints,
                                provider_ids=provider_ids,
                                all_filter_values=all_filter_values,
                            )
                            if hydrated:
                                options = hydrated          # keep value + label
                            else:
                                new_value = ''              # no longer valid
                                value_changed = True
                        except Exception as exc:
                            # Can't confirm the selection is still in scope under
                            # the new constraints → fail CLOSED (clear it) rather
                            # than keep an unverified patient across a
                            # Provider/constraint change.
                            _logger.warning(
                                '[RESOLVE] remote hydrate error filter=%s(id=%s): %s → clearing',
                                target_param, tid, exc.__class__.__name__,
                            )
                            new_value = ''
                            value_changed = (old_value != '')
                            options = []
                    snapshot[target_param] = new_value
                    updated_filters[str(tid)] = {
                        'param_name':    target_param,
                        'options':       options,
                        'new_value':     new_value,
                        'value_changed': value_changed,
                    }
                    queue.append(tid)
                    continue

                # Fetch options
                try:
                    options = target_filter.get_options(
                        constraint_values=constraint_values,
                        provider_ids=provider_ids,
                        all_filter_values=all_filter_values,
                    )
                except Exception as exc:
                    _logger.warning(
                        '[RESOLVE] filter=%s(id=%s) get_options error: %s',
                        target_param, tid, exc,
                    )
                    options = []

                # Determine new value (same logic as FilterBar.jsx)
                old_value = snapshot.get(target_param, '')
                new_value = old_value
                value_changed = False

                if edge['resets_target']:
                    if len(options) == 1 and not target_filter.include_all_option:
                        new_value = options[0]['value']
                    elif (target_filter.is_multiselect
                          and len(options) > 1
                          and not target_filter.include_all_option):
                        # Multi-select with 2+ options → select ALL as CSV.
                        # Capped: a giant all-options CSV (e.g. 635 plan IDs)
                        # resets to '' instead — same "All" semantics, sane URLs.
                        new_value = ','.join(
                            o['value'] for o in options if o.get('value')
                        )
                        if len(new_value) > AUTO_SELECT_ALL_MAX_CHARS:
                            new_value = ''
                    else:
                        new_value = ''
                    # Against the client's value, not the pre-cleared snapshot.
                    value_changed = (
                        new_value != original_values.get(target_param, ''))
                else:
                    # Keep value if still valid
                    if old_value and options:
                        valid_values = {o['value'] for o in options}
                        if target_filter.is_multiselect and ',' in old_value:
                            kept = [v for v in old_value.split(',')
                                    if v.strip() in valid_values]
                            pruned = ','.join(kept)
                            if pruned != old_value:
                                new_value = pruned
                                value_changed = True
                        else:
                            if old_value not in valid_values:
                                new_value = ''
                                value_changed = True

                snapshot[target_param] = new_value

                # NOTE: Per-target child pre-clear removed — the upfront
                # full graph walk above already cleared all reachable targets
                # with resets_target=True before the BFS loop started.

                updated_filters[str(tid)] = {
                    'param_name': target_param,
                    'options': options,
                    'new_value': new_value,
                    'value_changed': value_changed,
                }

                # Enqueue this target so its children get processed next
                queue.append(tid)

        _logger.info(
            '[RESOLVE] END: updated %d filters: %s',
            len(updated_filters),
            [f'{v["param_name"]}={v["new_value"]}' for v in updated_filters.values()],
        )

        return _json_response({'updated_filters': updated_filters})

    # ------------------------------------------------------------------ #
    # POST /api/v1/filters/<id>/search  (remote_autocomplete)            #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/filters/<int:filter_id>/search',
        type='http',
        auth='none',
        methods=['POST', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_filter_search(self, filter_id, **kw):
        """Server-side PAGED search / hydration for a remote_autocomplete filter.

        POST body — two mutually-exclusive shapes:
          Search:    {"query","limit","offset","current_values"}
                     → {"options":[{value,label}], "has_more": bool}
          Hydration: {"values":[...], "current_values"}
                     → {"options":[{value,label}]}   (single-select: >1 → 400)

        POST (not GET) so the typed term never enters a URL / access log. Every
        response is no-store + Vary: Authorization; the raw query is never logged.
        """
        if request.httprequest.method == 'OPTIONS':
            return _remote_search_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _remote_search_response({'error': str(exc), 'status': 401}, status=401)

        try:
            body = json.loads(request.httprequest.get_data(as_text=True) or '{}')
        except json.JSONDecodeError:
            return _remote_search_response({'error': 'Invalid JSON body', 'status': 400}, status=400)
        if not isinstance(body, dict):
            return _remote_search_response({'error': 'Body must be a JSON object', 'status': 400}, status=400)

        # ── Load + validate the filter (belongs to app, active, remote, visible) ──
        f = request.env['dashboard.page.filter'].sudo().browse(filter_id)
        if (not f.exists() or not f.is_active
                or f.page_id.app_id.id != app.id or not f.page_id.is_active):
            return _remote_search_response({'error': 'Filter not found', 'status': 404}, status=404)
        if f.ui_type != 'remote_autocomplete' or not f.is_visible:
            return _remote_search_response(
                {'error': 'Filter is not a remote search', 'status': 400}, status=400)

        page = f.page_id

        # ── Scope: provider_ids for scoped filters (model fails closed) ──────
        accessible = _get_providers_for_user(user)
        provider_ids = (accessible.ids or None) if f.scope_to_user_hha else None

        # ── Body shape: search XOR hydration (mutually exclusive) ─────────
        is_hydration = 'values' in body
        if is_hydration and any(k in body for k in ('query', 'limit', 'offset')):
            return _remote_search_response(
                {'error': 'Provide either a search (query/limit/offset) or a '
                          'hydration (values), not both', 'status': 400}, status=400)

        # ── current_values → constraints (dependency + same-source siblings) ──
        raw_cv = body.get('current_values')
        if raw_cv is None:
            raw_cv = {}
        if not isinstance(raw_cv, dict):
            try:
                raw_cv = dict(raw_cv)
            except (TypeError, ValueError):
                return _remote_search_response(
                    {'error': 'current_values must be an object', 'status': 400}, status=400)
        # Every current_values key MUST be a param of an ACTIVE filter on THIS
        # page — reject unknown/cross-page params (surfaces stale clients / config
        # drift) rather than silently changing query semantics. The remote
        # filter's OWN param is accepted but never constrains itself.
        own_param = f.param_name or f.field_name or ''
        valid_params = {
            (pf.param_name or pf.field_name or '')
            for pf in page.filter_ids if pf.is_active
        }
        current_values = {}
        for k, v in raw_cv.items():
            k = str(k)
            if k not in valid_params:
                return _remote_search_response(
                    {'error': f"Unknown current_values param '{k}'", 'status': 400}, status=400)
            if k == own_param:
                continue
            current_values[k] = '' if v is None else str(v)

        # Forgery validation for provider-scoped values (same as the cascade).
        from ..utils.access import (
            ForgedProviderValueError, assert_provider_url_values_authorised,
        )
        from .portal import _is_dashboard_admin
        is_superadmin = _is_dashboard_admin(user)
        try:
            if current_values:
                assert_provider_url_values_authorised(
                    current_values, page.filter_ids, app, accessible, is_superadmin)
        except ForgedProviderValueError as exc:
            return _remote_search_response({'error': str(exc), 'status': 403}, status=403)

        # Phase T: values from a DIFFERENT tab's filters must not constrain
        # this filter's remote search. (Unknown params were already rejected
        # above; dependency edges below are same-scope by the save-time
        # constraint — this scopes the same-source sibling constraints.)
        current_values = _drop_foreign_tab_values(
            f, page.filter_ids, current_values)

        # Record-keyed dependency constraints (search/hydrate → _build_schema_where).
        deps = request.env['dashboard.filter.dependency'].sudo().search([
            ('page_id', '=', page.id), ('target_filter_id', '=', f.id),
        ])
        constraints = {}
        for d in deps:
            src = d.source_filter_id
            src_param = (d.source_param or src.param_name or src.field_name or '') if src else ''
            val = current_values.get(src_param, '')
            if src and val and val != 'all':
                constraints[src] = val
        all_filter_values = {k: v for k, v in current_values.items() if v and v != 'all'}

        # ── Validate the shape's own inputs (reject malformed types — the
        #    values flow straight into a PG/Snowflake/ClickHouse query) ──────
        if is_hydration:
            values = body.get('values')
            if not isinstance(values, list):
                return _remote_search_response(
                    {'error': 'values must be a list', 'status': 400}, status=400)
            values = [str(v) for v in values if str(v).strip()]
            if len(values) > 1:      # single-select this phase
                return _remote_search_response(
                    {'error': 'Only one value may be hydrated', 'status': 400}, status=400)
            if any(len(v) > _REMOTE_SEARCH_MAX_QUERY_LEN for v in values):
                return _remote_search_response(
                    {'error': 'value too long', 'status': 400}, status=400)
        else:
            query = body.get('query', '')
            if not isinstance(query, str):
                return _remote_search_response(
                    {'error': 'query must be a string', 'status': 400}, status=400)
            if len(query) > _REMOTE_SEARCH_MAX_QUERY_LEN:
                return _remote_search_response(
                    {'error': 'query too long', 'status': 400}, status=400)
            limit = body.get('limit')
            if limit is not None:
                try:
                    limit = int(limit)
                except (ValueError, TypeError):
                    return _remote_search_response(
                        {'error': 'limit must be an integer', 'status': 400}, status=400)
                if limit < 0:
                    return _remote_search_response(
                        {'error': 'limit must be >= 0', 'status': 400}, status=400)
            raw_off = body.get('offset', 0)
            if raw_off is None:
                raw_off = 0
            try:
                offset = int(raw_off)
            except (ValueError, TypeError):
                return _remote_search_response(
                    {'error': 'offset must be an integer', 'status': 400}, status=400)
            if offset < 0 or offset > _REMOTE_SEARCH_MAX_OFFSET:
                return _remote_search_response(
                    {'error': 'offset out of range', 'status': 400}, status=400)

        # ── Execute (only the model call can raise here) ──────────────────
        try:
            if is_hydration:
                opts = f.hydrate_options(
                    values, constraints=constraints, provider_ids=provider_ids,
                    all_filter_values=all_filter_values)
                return _remote_search_response({'options': opts})
            res = f.search_options_page(
                query=query, limit=limit, offset=offset,
                constraints=constraints, provider_ids=provider_ids,
                all_filter_values=all_filter_values)
            return _remote_search_response(res)
        except Exception as exc:
            # Model already sanitises (UserError). Never leak SQL / the raw query.
            _logger.warning('api_filter_search: filter=%s error (%s)',
                            filter_id, exc.__class__.__name__)
            return _remote_search_response(
                {'error': 'Search is temporarily unavailable.', 'status': 503}, status=503)

    # ------------------------------------------------------------------ #
    # POST /api/v1/filter-state/save                                      #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/filter-state/save',
        type='http',
        auth='none',
        methods=['POST', 'OPTIONS'],
        csrf=False,
    )
    def api_filter_state_save(self, **kw):
        """Save filter state and return a short permalink key.

        Request body (JSON):
            {
              "page_id": <int>,
              "filter_config": { "<param_name>": "<value>", ... }
            }

        Response:
            { "key": "a3f8b2c1d4e5" }
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        try:
            body = json.loads(request.httprequest.get_data(as_text=True) or '{}')
        except json.JSONDecodeError as exc:
            return _json_error(400, f'Invalid JSON body: {exc}')

        page_id = body.get('page_id')
        filter_config = body.get('filter_config', {})

        if not page_id:
            return _json_error(400, 'page_id is required')
        if not isinstance(filter_config, dict):
            return _json_error(400, 'filter_config must be a JSON object')

        try:
            page_id = int(page_id)
        except (ValueError, TypeError):
            return _json_error(400, 'page_id must be an integer')

        # Validate page belongs to user's app
        page = request.env['dashboard.page'].sudo().browse(page_id)
        if not page.exists() or page.app_id.id != app.id:
            return _json_error(404, 'Page not found or access denied')

        key = request.env['dashboard.filter.state'].sudo().save_state(
            app_id=app.id,
            page_id=page_id,
            filter_config=filter_config,
            user_id=user.id,
        )

        return _json_response({'key': key})

    # ------------------------------------------------------------------ #
    # GET /api/v1/filter-state/load                                       #
    # ------------------------------------------------------------------ #
    @http.route(
        '/api/v1/filter-state/load',
        type='http',
        auth='none',
        methods=['GET', 'OPTIONS'],
        csrf=False,
        readonly=True,
    )
    def api_filter_state_load(self, **kw):
        """Load filter state by permalink key.

        Query parameters:
            key — the permalink token

        Response:
            { "filter_config": { "<param_name>": "<value>", ... } }
            or { "filter_config": {} } if not found/expired.
        """
        if request.httprequest.method == 'OPTIONS':
            return _json_response({})

        try:
            user, app = _get_api_user()
        except ValueError as exc:
            return _json_error(401, str(exc))

        key = (kw.get('key') or '').strip()
        if not key:
            return _json_error(400, 'key is required')

        # Scope by app_id to prevent cross-app state leakage
        config = request.env['dashboard.filter.state'].sudo().load_state(
            key, app_id=app.id)

        return _json_response({'filter_config': config})
