# -*- coding: utf-8 -*-

import base64
import json
import logging
import mimetypes
import os
import re
import time as _time

import odoo.exceptions

from odoo.addons.portal.controllers.portal import CustomerPortal
from odoo.addons.web.controllers.utils import ensure_db
from odoo.http import request, route
from werkzeug.exceptions import Forbidden, NotFound

from ..utils.app_resolver import get_app_from_host, build_app_url
from ..utils.widget_filters import (
    apply_widget_filter_values, default_values as _wf_default_values,
)

_logger = logging.getLogger(__name__)


# ── Admin check helper ────────────────────────────────────────────────────────

def _is_dashboard_admin(user):
    """Check if user is a dashboard admin. Fault-tolerant for missing groups."""
    if user.has_group('base.group_system'):
        return True
    try:
        return user.has_group('dashboard_builder.group_dashboard_builder_admin')
    except (ValueError, Exception):
        return False


# ── Phase 7: React shell helpers ──────────────────────────────────────────────

_REACT_DIST_URL = '/posterra_portal/static/src/react/dist/'


def _react_dist_assets():
    """Resolve the React bundle's hashed entry JS + CSS from Vite's manifest.

    The dist files are served with a week-long Cache-Control, so filenames
    must change when content changes or browsers keep running stale
    bundles across deploys. A ``?v=`` query on a FIXED entry name is NOT
    safe here: Vite's lazy chunks import shared code (React) from the
    entry by its bare filename, so ``portal.js?v=N`` and a cached
    ``portal.js`` load as two separate module graphs — two React
    instances, hook error #321, widget-tree crash. Content-hashed
    filenames (vite.config.js) keep one graph; this helper reads
    ``dist/.vite/manifest.json`` to find them.

    Returns {'js': <url>, 'css': [<url>, ...]}. Falls back to the legacy
    fixed names if the manifest is missing (dist built pre-hashing).
    """
    dist_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'static', 'src', 'react', 'dist',
    )
    for rel in (('.vite', 'manifest.json'), ('manifest.json',)):
        manifest_path = os.path.join(dist_dir, *rel)
        try:
            with open(manifest_path, encoding='utf-8') as fh:
                manifest = json.load(fh)
        except (OSError, ValueError):
            continue
        entry = manifest.get('src/main.jsx') or next(
            (m for m in manifest.values() if isinstance(m, dict) and m.get('isEntry')),
            None,
        )
        if entry and entry.get('file'):
            return {
                'js':  _REACT_DIST_URL + entry['file'],
                'css': [_REACT_DIST_URL + c for c in entry.get('css', [])],
            }
    # Legacy dist (built before hashed filenames) — fixed names.
    return {
        'js':  _REACT_DIST_URL + 'portal.js',
        'css': [_REACT_DIST_URL + 'main.css'],
    }

def _make_portal_access_token(user, app):
    """Generate a short-lived JWT for the current Odoo session user.

    Embeds the token in the QWeb shell so React can call the JSON API
    (Phase 6) for filter-driven widget refetches without a separate login.

    TTL is per-app: when the app has an idle timeout, the token lifetime
    is capped at the timeout so an abandoned tab's token lapses inside
    the idle window (see _access_token_ttl in auth_api.py).
    """
    from .auth_api import _make_token, _access_token_ttl
    now = int(_time.time())
    return _make_token({
        'type':    'access',
        'user_id': user.id,
        'app_id':  app.id,
        'app_key': app.app_key,
        'exp':     now + _access_token_ttl(app),
        'iat':     now,
    })


# ── Per-app idle timeout — server-side activity stamps ───────────────────────
#
# The client NEVER sends a timestamp. The server stamps its own clock into
# the Odoo session on the requests that (by client design) only occur when
# the user is genuinely active: dashboard render, login, and the activity-
# gated session-refresh. The gap between stamps is the server's authoritative
# idle measure.

def _stamp_portal_activity(app):
    """Record 'user was active on this app now' in the Odoo session.

    Stamped unconditionally — even when the app's timeout is 0 — so
    sessions already have stamps if an admin enables the timeout later.
    """
    stamps = dict(request.session.get('pp_last_activity') or {})
    stamps[app.app_key] = _time.time()
    # Reassign (not mutate in place) so the session is marked dirty.
    request.session['pp_last_activity'] = stamps


def _portal_session_is_stale(app):
    """True if the app's idle timeout is enabled AND exceeded.

    Compares two server-generated timestamps — no client clock involved,
    so there is no grace window: the check is exactly ``> timeout``.

    Missing stamp returns False (not stale); the CALL SITES decide what
    a missing stamp means:
      - app_dashboard / login → fresh session, initialize the stamp
      - session_refresh_token (idle-enabled app) → fail closed
        (pre-rollout tab running old JS — see the endpoint)
    """
    timeout_mins = app.session_idle_timeout_mins or 0
    if timeout_mins <= 0:
        return False
    last = (request.session.get('pp_last_activity') or {}).get(app.app_key)
    return bool(last) and (_time.time() - last) > timeout_mins * 60


def _build_page_config_json(app, page, tabs, page_filters, filter_options,
                             filter_dep_map_json, current_tab_key,
                             filter_values=None):
    """Serialise page configuration as JSON for the data-page-config attribute."""
    # Build filter dependency graph (new multi-directional system).
    env = page.env
    dep_records = env['dashboard.filter.dependency'].sudo().search(
        [('page_id', '=', page.id)], order='sequence asc',
    )
    filter_dependencies = []
    for d in dep_records:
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

    return json.dumps({
        'app': {
            'id':            app.id,
            'key':           app.app_key,
            'name':          app.name,
            'primary_color': app.primary_color or '#0066cc',
            'tagline':       app.tagline or '',
            'access_mode':   app.access_mode,
            # Per-app idle timeout (minutes, 0 = disabled). Drives the
            # React idle watcher + warning modal.
            'idle_timeout_mins': app.session_idle_timeout_mins or 0,
        },
        # For user-scoped localStorage keys (pp_activity_<app>_<uid>) —
        # prevents shared-workstation contamination across logins.
        # request.env.user, NOT app.env.user — app is a sudo'd record, so
        # its env user is the superuser, not the logged-in portal user.
        'user_id': request.env.user.id,
        'page': {
            'id':   page.id,
            'key':  page.key,
            'name': page.name,
        },
        'tabs': [
            {'id': t.id, 'key': t.key, 'name': t.name, 'sequence': t.sequence}
            for t in tabs
        ],
        'current_tab_key': current_tab_key or '',
        'filters': [
            {
                'id':                    pf.id,
                'field_name':            pf.field_name or pf.param_name or '',
                'param_name':            pf.param_name or pf.field_name or '',
                # Phase T: present ONLY for tab-scoped filters, so pages
                # without them keep a byte-identical page_config.
                **({'tab_key': pf.tab_id.key} if pf.tab_id else {}),
                # display_label = label override → field description → field_name
                'name':                  pf.display_label or pf.field_name or '',
                'default_value':         (filter_values or {}).get(pf.id, pf.default_value or ''),
                'depends_on_filter_id':  pf.depends_on_filter_id.id if pf.depends_on_filter_id else None,
                # Use param_name for cascade matching (React uses param_name as state key)
                'depends_on_field_name': (
                    pf.depends_on_filter_id.param_name
                    or pf.depends_on_filter_id.field_name
                ) if pf.depends_on_filter_id else None,
                'scope_to_user_hha':     pf.scope_to_user_hha,
                'include_all_option':    pf.include_all_option,
                'hide_all_option':       pf.hide_all_option,
                'is_provider_selector': pf.is_provider_selector,
                'is_visible':            pf.is_visible,
                'is_multiselect':        pf.is_multiselect,
                'is_searchable':         pf.is_searchable,
                # ui_type drives FilterBar's renderer dispatch — 'default'
                # falls through to the existing dropdown / multi-select /
                # searchable behaviour; specialised values like
                # 'hha_comparison' route to dedicated React components.
                'ui_type':               pf.ui_type or 'default',
                # D1 placement + D2 remote-search config (additive; existing
                # filters get filter_bar/manual and unused search fields).
                'display_region':        pf.display_region or 'filter_bar',
                'apply_behavior':        pf.apply_behavior or 'manual',
                'placeholder':           pf.placeholder or '',
                'search_page_size':      pf.search_page_size or 50,
                'search_min_chars':      pf.search_min_chars or 0,
                'control_width_px':      pf.control_width_px or 0,
                # remote_autocomplete carries NO roster — server search only.
                'options':               filter_options.get(pf.id, []),
                'sequence':              pf.sequence,
            }
            for pf in page_filters
        ],
        'filter_dep_map': json.loads(filter_dep_map_json or '{}'),
        'filter_dependencies': filter_dependencies,
        # PDF export: present ONLY when enabled, so every other page keeps a
        # byte-identical page_config.
        **({'pdf_export': _pdf_export_config(page)} if page.pdf_export_enabled else {}),
        # Opt-in: key present ONLY when on, so every other page_config is
        # byte-identical. FilterBar still keeps the buttons when any bar
        # filter is manual.
        **({'hide_filter_bar_buttons': True} if page.hide_filter_bar_buttons else {}),
    }, default=str)


def _pdf_export_config(page):
    """Client config for the Export PDF button (pages with export enabled)."""
    from ..services.pdf_export.cell_format import safe_color
    from ..services.pdf_export.limits import KEYNOTE_MAX_CHARS
    return {
        'enabled': True,
        'orientation': page.pdf_orientation or 'landscape',
        'keynote_enabled': bool(page.pdf_keynote_enabled),
        'keynote_max_chars': KEYNOTE_MAX_CHARS,
        # Tabs that show the button. Same rule as dashboard.page.pdf_tab_allowed
        # (enforced again on export): not restricted → every tab; restricted →
        # only the listed (active) tabs, possibly none.
        'tab_restricted': bool(page.pdf_tab_ids),
        'tab_keys': page.pdf_tab_ids.filtered('is_active').mapped('key'),
        'button': {
            'bg_color': safe_color(page.pdf_button_bg_color),
            'text_color': safe_color(page.pdf_button_text_color),
        },
    }


_HEX_COLOR_RE = re.compile(r'^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$')


def _safe_hex(value):
    """Admin-typed colour → hex string or '' (never an arbitrary CSS value)."""
    value = (value or '').strip()
    return value if _HEX_COLOR_RE.match(value) else ''


def _extract_vc_field(widget, field, default=''):
    """Extract a field from widget.visual_config JSON, with fallback."""
    try:
        vc = json.loads(widget.visual_config or '{}') or {}
        return vc.get(field, default)
    except (json.JSONDecodeError, TypeError, AttributeError):
        return default


def _build_initial_widgets_json(widgets, widget_data):
    """Serialise initial widget data as JSON for the data-initial-widgets attribute.

    Normalises echart_json string → echart_option dict so React's EChartWidget
    can call setOption() directly without a JSON.parse() call.
    """
    result = {}
    for w in widgets:
        wd = dict(widget_data.get(w.id, {}))
        # Normalise echart_json string → echart_option dict
        if 'echart_json' in wd and isinstance(wd.get('echart_json'), str):
            try:
                wd['echart_option'] = json.loads(wd.pop('echart_json'))
            except Exception:
                wd.pop('echart_json', None)
        # Use SQL-resolved annotations when available (from _interpolate_annotations),
        # falling back to the static admin-configured values.
        resolved_subtitle = wd.pop('_resolved_subtitle', '') or w.subtitle or ''
        resolved_footnote = wd.pop('_resolved_footnote', '') or w.footnote or ''
        resolved_info_text = wd.pop('_resolved_info_text', '') or w.info_text or ''
        resolved_annotation_text = wd.pop('_resolved_annotation_text', '') or w.annotation_text or ''
        # Badge colour: a %(column)s template is resolved by
        # _interpolate_annotations (validated hex or '' = classic grey). When
        # it could not run (widget error / no data) the raw template must not
        # reach React as a "colour", so it is sent blank. The field default
        # #6b7280 is sent blank too (see the comment on annotation_color).
        resolved_annotation_color = wd.pop('_resolved_annotation_color', None)
        raw_annotation_color = w.annotation_color or ''
        if resolved_annotation_color is not None:
            annotation_color = resolved_annotation_color
        elif '%(' in raw_annotation_color or raw_annotation_color.lower() == '#6b7280':
            annotation_color = ''
        else:
            annotation_color = raw_annotation_color

        result[str(w.id)] = {
            'id':           w.id,
            'chart_type':   w.chart_type,
            'tab_key':      w.tab_id.key if w.tab_id else None,
            'render_region': w.render_region or 'tab_content',
            'col_span':     w.width_pct or {'3': 25, '4': 33, '6': 50, '8': 67, '12': 100}.get(w.col_span, 50),
            'max_col_span': w.max_width_pct or 0,
            'row_span':     w.row_span or 1,
            'height':       w.chart_height,
            'name':         w.name,
            'sequence':     w.sequence,
            'projection_consumer': w._is_projection_consumer(),
            'display_mode': w.display_mode or 'standard',
            'display_density': _extract_vc_field(w, 'display_density', 'standard'),
            'card_padding': _extract_vc_field(w, 'card_padding', 'standard'),
            'icon_name':    w.icon_name or 'none',
            'icon_position': w.icon_position or 'title',
            'title_icon_color': w._resolve_title_icon_color(),
            'title_icon_color_mode': w.title_icon_color or 'default',
            'title_text_color': w._resolve_title_text_color(),
            # Annotations (SQL-interpolated when %(col)s syntax used)
            'subtitle':           resolved_subtitle,
            'footnote':           resolved_footnote,
            # Optional text colours (blank = default muted grey, unchanged)
            'subtitle_color':     _safe_hex(w.subtitle_color),
            'footnote_color':     _safe_hex(w.footnote_color),
            'info_text':          resolved_info_text,
            'annotation_type':    w.annotation_type or 'none',
            'annotation_text':    resolved_annotation_text,
            'annotation_position': w.annotation_position or 'top_right',
            # Header badge colour. The field defaults to '#6b7280', which every
            # existing badge carries without anyone choosing it → sent as ''
            # so those badges keep their classic grey look; only an explicitly
            # chosen colour reaches React.
            'annotation_color':   annotation_color,
            # Widget-level click action (for charts — bar / line / scatter / etc.)
            # Tables use per-column click actions inside table_column_config
            # which is serialized as part of `data` below. These four fields are
            # the widget-wide equivalent — clicking ANY data point in the chart
            # triggers them. React's WidgetGrid.handleWidgetClick reads them
            # from the widget object (w.click_action, w.action_page_key, …)
            # to decide where to navigate.
            'click_action':         w.click_action or 'none',
            'action_page_key':      w.action_page_key or '',
            'action_tab_key':       w.action_tab_key or '',
            'action_pass_value_as': w.action_pass_value_as or '',
            'action_url_template':  w.action_url_template or '',
            'data':         wd,
        }

        # ── Scope config ──
        _scope = {'mode': w.scope_mode or 'none'}
        if w.scope_mode in ('dependent', 'independent'):
            _scope['ui'] = w.scope_ui or 'dropdown'
            _scope['query_mode'] = w.scope_query_mode or 'parameter'
            _scope['label'] = w.scope_label or ''
            _scope['default_value'] = w.scope_default_value or ''
            _scope['param_name'] = ''
            if w.scope_mode == 'dependent' and w.scope_filter_id:
                pf = w.scope_filter_id
                _scope['param_name'] = pf.param_name or pf.field_name or ''
                _scope['filter_param'] = _scope['param_name']
                _scope['filter_id'] = pf.id
                _scope['options'] = []  # React reads from pageConfig.filters
            elif w.scope_mode == 'independent':
                _scope['param_name'] = w.scope_param_name or ''
                if w.scope_query_mode == 'query':
                    active_opts = w.scope_option_ids.filtered('is_active').sorted('sequence')
                    _scope['options'] = [{
                        'id': o.id,
                        'value': o.value or '',
                        'label': o.label or '',
                        'icon': o.icon or '',
                        'color': o.color or '',
                        'icon_color': o.icon_color or '',
                        'has_sql': bool(o.query_sql),
                        'click_action': o.click_action or 'none',
                        'action_page_key': o.action_page_key or '',
                        'action_tab_key': o.action_tab_key or '',
                        'action_pass_value_as': o.action_pass_value_as or '',
                        'action_url_template': o.action_url_template or '',
                        # Per-option geo metadata (map choropleth drill gating)
                        'default_geo_level': o.default_geo_level or 'state',
                        'allowed_geo_levels': o.allowed_geo_levels or 'state',
                        'supports_drill': bool(o.supports_drill),
                    } for o in active_opts]
                else:
                    _scope['options'] = w.get_scope_options()
            # Auto-default to first option for query-mode widgets
            if (w.scope_query_mode == 'query'
                    and not _scope.get('default_value')
                    and _scope.get('options')):
                _scope['default_value'] = _scope['options'][0].get('value', '')
        result[str(w.id)]['scope'] = _scope

        # ── Widget-level filters — key present ONLY when configured, so
        # every existing widget's payload stays byte-identical. ──
        _wf = w.get_widget_filters_payload()
        if _wf:
            result[str(w.id)]['widget_filters'] = _wf

        # ── Stable map-control flags ──
        # Read from the MERGED visual_config (definition then instance), never
        # from runtime data (absent during loading/error). Choropleth maps
        # relocate their scope control into the map body so the tabs persist
        # through loading/error; other widgets keep header controls.
        _mvc = {}
        try:
            if w.definition_id and w.definition_id.visual_config:
                _mvc.update(json.loads(w.definition_id.visual_config) or {})
            if w.visual_config:
                _mvc.update(json.loads(w.visual_config) or {})
        except (json.JSONDecodeError, TypeError):
            pass
        _is_choro = (
            w.chart_type == 'albers_choropleth'
            or (w.chart_type == 'map'
                and (_mvc.get('marker_mode') or 'points') == 'choropleth'))
        result[str(w.id)]['is_choropleth'] = _is_choro
        result[str(w.id)]['map_controls_placement'] = (
            'body'
            if (_is_choro and _scope.get('mode') in ('dependent', 'independent'))
            else 'header'
        )

        # ── Search config ──
        result[str(w.id)]['search'] = (
            {'placeholder': w.search_placeholder or 'Search...'}
            if w.search_enabled else None
        )

        # ── Download config ──
        # UI-relevant keys only. download_sql / schema source / row limit are
        # server-side — the client only needs to know WHETHER a custom SQL
        # exists (it decides grid-POST vs server-GET path from that flag).
        result[str(w.id)]['download'] = (
            {
                'formats':    w.download_formats or 'csv',
                'position':   w.download_icon_position or 'header_right',
                'icon_color': w.download_icon_color or '',
                'custom_sql': bool((w.download_sql or '').strip()),
            }
            if w.download_enabled else None
        )

    return json.dumps(result, default=str)


def _build_initial_sections_json(page_sections, section_data):
    """Serialise section config + initial data as JSON for React."""
    result = {}
    for sec in page_sections:
        sd = section_data.get(sec.id, {})
        # Build scope config
        scope = {'mode': sec.scope_mode or 'none'}
        if sec.scope_mode == 'dependent' and sec.scope_filter_id:
            pf = sec.scope_filter_id
            scope['filter_param'] = pf.param_name or pf.field_name or ''
            scope['filter_id'] = pf.id
            scope['label'] = sec.scope_label or pf.display_label or pf.field_name or ''
            scope['default_value'] = sec.scope_default_value or ''
            scope['param_name'] = pf.param_name or pf.field_name or ''
            scope['options'] = []  # React reads from pageConfig.filters
        elif sec.scope_mode == 'independent':
            scope['label'] = sec.scope_label or sec.scope_value_column or ''
            scope['default_value'] = sec.scope_default_value or ''
            scope['param_name'] = sec.scope_param_name or ''
            scope['options'] = sec.get_scope_options()
        result[str(sec.id)] = {
            'id':           sec.id,
            'name':         sec.name,
            'icon':         sec.icon or 'fa-star-o',
            'section_type': sec.section_type,
            'tab_key':      sec.tab_id.key if sec.tab_id else '',
            'action_label': sec.action_label or '',
            'subtitle':     sec.subtitle or '',
            'description':  sec.description or '',
            'footnote':     sec.footnote or '',
            'max_rows':     sec.max_rows or 0,
            'sequence':     sec.sequence,
            'scope':        scope,
            'data':         sd,
        }
    return json.dumps(result, default=str)


def _get_providers_for_user(user):
    """Find HHA providers for a portal user.

    Stage 1 — Direct assignment:
        If the user's partner has hha_provider_id set, return that provider.
        Admin sets it via Contacts form → HHA Provider field or
        HHA Provider form → Associated Users tab.

    Stage 2 — Scope Group:
        If no direct assignment, check for a scope group on the partner.
        The scope group contains a pre-resolved Many2many of providers
        determined by column + value matching (configured by admin).

    Returns a recordset of hha.provider records (may be empty).
    """
    partner = user.partner_id.sudo()
    if partner.hha_provider_id:
        # Stage 1: admin explicitly assigned this user to a single provider
        return request.env['hha.provider'].sudo().browse(partner.hha_provider_id.id)
    # Stage 2: scope group → multiple providers
    if partner.hha_scope_group_id and partner.hha_scope_group_id.provider_ids:
        return partner.hha_scope_group_id.sudo().provider_ids
    return request.env['hha.provider'].browse()  # empty recordset


class PosterraPortal(CustomerPortal):

    # ------------------------------------------------------------------ #
    # APP LOGO                                                           #
    # Serves saas.app.logo through the same app-access gate as the       #
    # dashboard. Portal users may be authorised for a group-mode app     #
    # without the generic saas.app ACL needed by /web/image, so the      #
    # dashboard uses this endpoint for uploaded app logos.               #
    # ------------------------------------------------------------------ #
    @route('/posterra/app/<int:app_id>/logo', type='http', auth='user',
           methods=['GET'], website=False)
    def app_logo(self, app_id, **kw):
        app = request.env['saas.app'].sudo().browse(app_id)
        if not app.exists() or not app.is_active or not app.logo:
            raise NotFound()

        from ..utils.access import user_can_access_app
        user = request.env.user
        if not _is_dashboard_admin(user) and not user_can_access_app(user, app):
            raise Forbidden()

        try:
            encoded = app.logo.encode('ascii') if isinstance(app.logo, str) else app.logo
            content = base64.b64decode(encoded or b'')
        except Exception:
            _logger.warning('app_logo: failed to decode logo for app %s', app.app_key)
            raise NotFound()

        stripped = content.lstrip()
        content_type = mimetypes.guess_type(app.logo_filename or '')[0]
        if not content_type and (
                stripped.startswith(b'<svg') or stripped.startswith(b'<?xml')):
            content_type = 'image/svg+xml'
        content_type = content_type or 'image/png'
        return request.make_response(content, headers=[
            ('Content-Type', content_type),
            ('Cache-Control', 'private, max-age=3600'),
            ('X-Content-Type-Options', 'nosniff'),
        ])

    # ------------------------------------------------------------------ #
    # SESSION-BASED TOKEN REFRESH                                         #
    # Called by React when the JWT is about to expire or after a 401.     #
    # Uses the Odoo session cookie (auth='user') — no refresh token       #
    # needed. Returns a fresh access token (per-app TTL). Doubles as the  #
    # server-side ACTIVITY STAMP for the per-app idle timeout: the React  #
    # client only calls this when real user activity occurred (activity   #
    # gate inside refreshToken()), and the server refuses + kills the     #
    # session when its own stamp gap exceeds the app's timeout.           #
    # ------------------------------------------------------------------ #
    @route('/api/v1/auth/session-refresh', type='http', auth='user',
           methods=['POST'], csrf=False)
    def session_refresh_token(self, **kw):
        """Issue a fresh JWT access token for the current session user.

        The Odoo session cookie authenticates the request, so no
        refresh token is required.  React calls this proactively
        before the current token expires (and as a 401 fallback).
        """
        from .auth_api import _json_response, _json_error, _access_token_ttl

        # ── 1. Active-user check ──────────────────────────────────────
        user = request.env.user
        if not user or user._is_public():
            return _json_error(401, 'Not authenticated')
        # Reject deactivated users — applies BEFORE any app/superadmin
        # logic. Odoo auth='user' may not invalidate cached sessions
        # immediately on archive; the explicit check ensures revocation
        # takes effect regardless of session-store state.
        if not user.active:
            return _json_error(401, 'User account is deactivated')

        # ── 2. Resolve the requested app — app_key is REQUIRED ───────
        # The portal SPA (TokenManager.jsx) is the only caller and always
        # sends app_key. The legacy auto-detect fallback was removed with
        # the idle-timeout work: auto-detecting an app the caller never
        # named makes the missing-stamp fail-closed rule ambiguous.
        from ..utils.access import user_can_access_app

        app_key = (kw.get('app_key') or '').strip()
        if not app_key:
            return _json_error(400, 'app_key is required')
        app = request.env['saas.app'].sudo().search(
            [('app_key', '=', app_key), ('is_active', '=', True)], limit=1,
        )
        if not app:
            return _json_error(404, f'App {app_key!r} not found')

        # ── 3. Idle-stale check — BEFORE authorization ────────────────
        # "Revoked while stale" must still kill the session (an access
        # check first would return 403 with the Odoo session alive).
        # A stamp for this app only exists if this session loaded its
        # dashboard, so this cannot be triggered for apps the user
        # never used.
        if _portal_session_is_stale(app):
            request.session.logout(keep_db=True)
            return _json_error(401, 'Session expired due to inactivity')

        # ── 4. Authorization ──────────────────────────────────────────
        is_superadmin = _is_dashboard_admin(user)
        if not is_superadmin and not user_can_access_app(user, app):
            _logger.info(
                'session_refresh: user %r requested app_key=%r but lacks access',
                user.login, app_key,
            )
            return _json_error(403, f'No access to app {app_key!r}')

        idle_enabled = (app.session_idle_timeout_mins or 0) > 0

        # ── 5. Missing-stamp fail-closed (idle-enabled apps only) ─────
        # AFTER authorization (otherwise ?app_key=<other idle app> is a
        # logout oracle for any logged-in user). A missing stamp here
        # means the session predates the idle rollout — an old tab
        # running pre-idle JS that would silent-refresh forever. Every
        # legitimate portal tab loaded app_dashboard first (that's where
        # the SPA and boot token come from), so its stamp exists.
        if idle_enabled:
            has_stamp = bool(
                (request.session.get('pp_last_activity') or {}).get(app.app_key)
            )
            if not has_stamp:
                request.session.logout(keep_db=True)
                return _json_error(401, 'Session expired')

        # ── 6. Same-origin header check (idle-enabled apps only) ─────
        # This csrf=False endpoint doubles as the activity-stamp path;
        # require the custom header React sends (custom headers are
        # same-origin-safe: cross-origin senders trigger a CORS
        # preflight Odoo won't approve). Checked LAST so pre-rollout
        # tabs (no header) are caught by step 5's logout first.
        if idle_enabled:
            xrw = request.httprequest.headers.get('X-Requested-With', '')
            if xrw != 'XMLHttpRequest':
                return _json_error(403, 'Missing required request header')

        # ── 7. Stamp activity + issue token ───────────────────────────
        # A refresh only arrives when the client saw real user activity
        # (the activity gate lives inside React's refreshToken()), so
        # the server may record its own clock as the activity stamp.
        _stamp_portal_activity(app)
        token = _make_portal_access_token(user, app)
        return _json_response({
            'access_token': token,
            'token_type':   'Bearer',
            'expires_in':   _access_token_ttl(app),
        })

    # ------------------------------------------------------------------ #
    # AJAX: return filtered options for a dependent filter                #
    # Called by the cascade JS when a parent filter changes so the child  #
    # dropdown is rebuilt dynamically without a full page reload.         #
    # ------------------------------------------------------------------ #
    @route('/posterra/filter_options', type='jsonrpc', auth='user', methods=['POST'])
    def posterra_filter_options(self, filter_id, parent_value=None, **kw):
        """Return {options: [{value, label}, ...]} for a given filter record.

        parent_value is the currently-selected value of the parent filter
        (e.g. 'Illinois').  Passed to get_options() which applies a domain
        filter when the parent and child share the same model.

        When the filter has scope_to_user_hha=True, provider_ids is resolved
        server-side from the current user's email domain — no client-supplied
        IDs are needed (and client-supplied values cannot be trusted).
        """
        try:
            f = request.env['dashboard.page.filter'].sudo().browse(int(filter_id))
            if not f.exists():
                return {'options': [], 'error': 'Filter not found'}

            # Resolve the accessible HHA IDs for the current user so that
            # HHA-scoped filters (scope_to_user_hha=True) query only the user's
            # own providers.  This runs server-side and is not controllable by
            # the browser — the client only sends parent_value.
            provider_ids = None
            if f.scope_to_user_hha:
                accessible = _get_providers_for_user(request.env.user)
                provider_ids = accessible.ids or None
                _logger.debug(
                    'posterra_filter_options filter=%s scope=hha providers=%d',
                    filter_id, len(provider_ids) if provider_ids else 0,
                )

            options = f.get_options(
                parent_value=parent_value or None,
                provider_ids=provider_ids,
            )
            return {'options': options}
        except Exception as exc:
            _logger.warning('posterra_filter_options id=%s error: %s', filter_id, exc)
            return {'options': [], 'error': str(exc)}

    @route()
    def home(self, **kw):
        """Override Odoo's /my and /my/home: bounce users to their app subdomain.

        Anyone landing on the legacy /my route (e.g. a stale Odoo redirect
        after /web/login) is rerouted to the correct app's subdomain via
        ``build_app_url``. Priority mirrors ``main.PosterraHome``:
          1. Group-based apps (e.g. MSSP) — checked in saas.app order
          2. HHA-provider apps (e.g. Posterra) — requires provider match
          3. No match → standard Odoo /my page
        """
        user = request.env.user

        # Check group-based apps first so those users are never matched as HHA
        group_apps = request.env['saas.app'].sudo().search(
            [('access_mode', '=', 'group'), ('is_active', '=', True)],
            order='id asc',
        )
        for app in group_apps:
            if app.access_group_xmlid and user.has_group(app.access_group_xmlid):
                return request.redirect(build_app_url(app, '/'))

        # HHA flow: direct assignment (Stage 1) or scope group (Stage 2)
        providers = _get_providers_for_user(user)
        if providers:
            hha_app = request.env['saas.app'].sudo().search(
                [('access_mode', '=', 'hha_provider'), ('is_active', '=', True)],
                limit=1,
            )
            if hha_app:
                return request.redirect(build_app_url(hha_app, '/'))

        return super().home(**kw)

    # ------------------------------------------------------------------ #
    # GENERIC DASHBOARD ROUTE — subdomain-resolved                        #
    # The app comes from the request's host header (posterra.example.com  #
    # → app_key='posterra'), not from a URL prefix. URLs are clean:      #
    #   /                                  → app default page            #
    #   /<page_key>                        → specific page               #
    #   /<page_key>/<tab_key>              → specific tab                #
    # The old /my/<app_key>/... routes have been removed entirely.       #
    # ------------------------------------------------------------------ #
    @route([
        '/',
        '/<string:page_key>',
        '/<string:page_key>/<string:tab_key>',
    ], type='http', auth='user', website=True)
    def app_dashboard(self, page_key=None, tab_key=None, **kw):
        """Generic portal dashboard for any registered saas.app.

        1. Resolve the app from the request's host (subdomain).
        2. Check access (HHA provider or security group).
        3. Load pages scoped to this app via app_id.
        4. Run the full filter / widget / section pipeline.
        5. Render posterra_portal.dashboard with an 'app' value in context.
        """

        # ── 1. Resolve app from host subdomain ────────────────────────
        app = get_app_from_host()
        if not app:
            # Bare host or unknown subdomain — surface a 404 rather than
            # silently routing into another app. Admins can hit /web for
            # the Odoo backend on the bare host.
            return request.not_found()
        app_key = app.app_key  # downstream code still uses this name

        # Stash tenant_id on the request so query executors (CH and
        # future external backends) can read it without re-resolving the
        # app. Posterra's tenant boundary is the saas.app.
        # tenant_id is the stable string ``app_key`` (DNS-validated by
        # _check_app_key_valid). ClickHouse row policies key on this via
        # ``getSetting('SQL_tenant_id')``. Survives PG rebuilds — fresh
        # Azure deploys keep the same tenant tags in CH.
        request.tenant_id = app.app_key

        # ── 2. Access check ────────────────────────────────────────────
        # Reject deactivated users up-front — an archived user
        # (active=False) is the standard revocation handle and must not
        # render the dashboard, even if they're a superadmin. Odoo
        # auth='user' verifies the session but doesn't always invalidate
        # cached sessions on archive, so we re-check defensively here.
        user = request.env.user
        if not user or user._is_public() or not user.active:
            return request.redirect('/login')

        # ── 2b. Idle-timeout stale check ──────────────────────────────
        # BEFORE the authorization check (a user whose app access was
        # revoked while idle-stale must still get their session killed,
        # not a redirect with a live session) and BEFORE any render-time
        # activity stamp (a stale session reloading the dashboard URL
        # directly must not be revived by the stamp below).
        if _portal_session_is_stale(app):
            request.session.logout(keep_db=True)
            return request.redirect('/login')

        # System admins and dashboard builder admins bypass app-access
        # checks (cross-app debugging) but must still be active.
        is_superadmin = _is_dashboard_admin(user)

        # Single source of truth for authorisation: portal_app_ids
        # membership AND the per-mode data-scope precondition. See
        # posterra_portal/utils/access.py for the full contract. The
        # earlier per-mode logic here did NOT check portal_app_ids and
        # let any user with a provider link access any HHA app — exactly
        # the bypass P0-2 closes.
        from ..utils.access import user_can_access_app
        if not is_superadmin and not user_can_access_app(user, app):
            return request.redirect('/login')

        # Resolve provider scope for downstream filter handling. This is
        # the user's *data scope* now that authorisation has succeeded —
        # NOT a second access check.
        providers = request.env['hha.provider'].sudo().browse()  # empty default
        if app.access_mode == 'hha_provider':
            providers = _get_providers_for_user(request.env.user)

        # ── 4. Pages scoped to this app ────────────────────────────────
        pages = request.env['dashboard.page'].sudo().search(
            [('app_id', '=', app.id), ('is_active', '=', True)],
            order='sequence asc',
        )

        # ── 5. Sidebar nav sections ────────────────────────────────────
        nav_sections = request.env['dashboard.nav.section'].sudo().search(
            [('is_active', '=', True)], order='sequence asc'
        )
        sections_with_pages = []
        for ns in nav_sections:
            ns_pages = pages.filtered(lambda p: p.nav_section_id.id == ns.id)
            if ns_pages:
                sections_with_pages.append({'section': ns, 'pages': ns_pages})

        # ── 6. Current page / tab ──────────────────────────────────────
        effective_page_key = page_key or app.default_page_key or 'overview'
        matched = pages.filtered(lambda p: p.key == effective_page_key)
        if matched:
            current_page = matched[0]
        else:
            current_page = pages[0] if pages else None
            effective_page_key = current_page.key if current_page else effective_page_key

        tabs = (
            current_page.tab_ids.filtered(lambda t: t.is_active).sorted('sequence')
            if current_page else request.env['dashboard.page.tab']
        )
        current_tab_key = tab_key or (tabs[0].key if tabs else None)
        if current_tab_key and tabs:
            if current_tab_key not in tabs.mapped('key'):
                current_tab_key = tabs[0].key

        current_tab_name = ''
        for tab in tabs:
            if tab.key == current_tab_key:
                current_tab_name = tab.name
                break

        # ── 7. Page filters ───────────────────────────────────────────
        # Search by current_page.id (not page_id.key) so two pages with
        # the same key in different apps cannot mix. Combined with the
        # _sql_constraints UNIQUE(app_id, key) on dashboard.page, the
        # tenant boundary at the page level is now DB-enforced.
        page_filters = (
            request.env['dashboard.page.filter'].sudo().search([
                ('page_id', '=', current_page.id),
                ('is_active', '=', True),
            ], order='sequence asc')
            if current_page
            else request.env['dashboard.page.filter']
        )

        # ── 7b. Permalink resolution ─────────────────────────────────
        # If ?state=<key> is in the URL, load the saved filter config
        # and merge into kw (URL params override permalink values).
        # Scoped by app_id to prevent cross-app state injection.
        permalink_key = kw.pop('state', None)
        if permalink_key:
            saved_config = request.env['dashboard.filter.state'].sudo().load_state(
                permalink_key.strip(), app_id=app.id)
            if saved_config:
                # Permalink values are defaults; explicit URL params take priority
                for k, v in saved_config.items():
                    if k not in kw:
                        kw[k] = v

        # ── 8. Provider resolution (generic — reads param from filter config) ──
        # Now that page_filters are loaded, we can dynamically discover which
        # URL param and field the Provider filter uses (no hardcoded field names).
        selected_provider = None
        org_display_name = ''
        current_hha_id = ''

        # Find the Provider filter for this page (admin marks it via is_provider_selector)
        provider_filter = page_filters.filtered(
            lambda f: f.is_provider_selector
        ) if (app.access_mode == 'hha_provider' and providers) else None

        matched_providers = None  # All providers matching URL param (for multi-select auto-fill)
        if app.access_mode == 'hha_provider' and providers:
            if len(providers) == 1:
                selected_provider = providers[0]
                matched_providers = providers
            elif provider_filter:
                pf = provider_filter[0]
                pf_param = pf.param_name or pf.field_name or ''
                # For matching against hha.provider ORM records, prefer:
                # 1. field_name (ORM field), 2. schema_column_name (DB column
                #    which often matches ORM field name), 3. param_name (URL key)
                pf_field = pf.field_name or pf.schema_column_name or pf.param_name or ''
                pf_value = (kw.get(pf_param) or '').strip()

                if pf_value and pf_value != 'all' and pf_field:
                    # Split CSV for multi-select (e.g. "047114,077163")
                    val_list = [v.strip() for v in pf_value.split(',') if v.strip()]

                    if pf_field == 'id':
                        try:
                            id_set = {int(v) for v in val_list}
                            matched_providers = providers.filtered(
                                lambda p, ids=id_set: p.id in ids)
                        except (ValueError, TypeError):
                            pass
                    else:
                        val_set = set(val_list)
                        matched_providers = providers.filtered(
                            lambda p, fld=pf_field, vals=val_set:
                                str(getattr(p, fld, '')) in vals)

                    # Single match → use as selected_provider (existing behavior)
                    if matched_providers and len(matched_providers) == 1:
                        selected_provider = matched_providers[0]

            org_display_name = (
                providers[0].hha_dba or providers[0].hha_name or ''
            ).upper()

            # Derive current_hha_id from whichever param the Provider filter uses
            pf_param_name = (
                (provider_filter[0].param_name or provider_filter[0].field_name or '')
                if provider_filter else ''
            )
            current_hha_id = (kw.get(pf_param_name) or '').strip() if pf_param_name else ''
            if not current_hha_id and len(providers) == 1:
                current_hha_id = str(providers[0].id)

        # ── 9. Geo data (hha_provider apps only) ─────────────────────
        provider_geo_data = {}
        provider_map = {}

        if app.access_mode == 'hha_provider' and providers:
            geo_provider_ids = (
                matched_providers.ids if matched_providers
                else ([selected_provider.id] if selected_provider else providers.ids)
            )
            geo_records = request.env['hha.provider'].sudo().browse(geo_provider_ids).read(
                ['id', 'hha_state', 'hha_county', 'hha_city']
            )
            for rec in geo_records:
                state  = (rec.get('hha_state')  or '').strip()
                county = (rec.get('hha_county') or '').strip()
                city   = (rec.get('hha_city')   or '').strip()
                if not state:
                    continue
                if state not in provider_geo_data:
                    provider_geo_data[state] = {}
                if county not in provider_geo_data[state]:
                    provider_geo_data[state][county] = []
                if city and city not in provider_geo_data[state][county]:
                    provider_geo_data[state][county].append(city)
            for state_data in provider_geo_data.values():
                for county_key in state_data:
                    state_data[county_key] = sorted(state_data[county_key])

            all_provider_records = request.env['hha.provider'].sudo().browse(
                providers.ids
            ).read(['id', 'hha_state', 'hha_county', 'hha_city'])
            for rec in all_provider_records:
                provider_map[str(rec['id'])] = {
                    'state':  (rec.get('hha_state')  or '').strip(),
                    'county': (rec.get('hha_county') or '').strip(),
                    'city':   (rec.get('hha_city')   or '').strip(),
                }

        # Auto-fill from selected HHA (hha_provider apps only)
        # Use the actual ORM field_name for getattr, but store under param_name
        # (or field_name) so the key matches URL params and SQL placeholders.
        # Supports multi-provider: auto-fill only when ALL matched providers
        # share the same value for a field; otherwise leave as "All".
        hha_auto_fill = {}
        auto_fill_source = matched_providers if matched_providers else (
            providers[:1] if selected_provider else None
        )
        if auto_fill_source:
            for f in page_filters:
                if f.auto_fill_from_hha:
                    actual_field = f.field_name or f.param_name or f.schema_column_name or ''
                    param_key = f.param_name or f.field_name or ''
                    if actual_field and param_key:
                        values = set()
                        for p in auto_fill_source:
                            if hasattr(p, actual_field):
                                val = str(getattr(p, actual_field, '') or '').strip()
                                if val:
                                    values.add(val)
                        if len(values) == 1:
                            # All providers share same value → auto-fill
                            hha_auto_fill[param_key] = values.pop()
                        # else: different values or empty → leave as "All"

        # Forgery validation. Two opt-ins trigger:
        #   1. scope_to_user_hha=True — admin explicitly opted into
        #      user-scope enforcement.
        #   2. is_provider_selector=True AND access_mode='hha_provider' —
        #      the provider selector is the multi-tenant boundary in
        #      HHA apps. Validate even when admin forgets to flip
        #      scope_to_user_hha. Group-mode apps don't enforce here
        #      because they have no per-user HHA scope.
        # Superadmins bypass. Raises 403 — explicit failure, not silent
        # clamping. (Mirror of widget_api._build_portal_ctx logic.)
        from ..utils.access import values_in_user_scope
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
                    _logger.info(
                        'app_dashboard: forged provider value for filter %r '
                        'by user %r on app %r',
                        eff_param, request.env.user.login, app.app_key,
                    )
                    raise Forbidden(
                        f'Provider value not in your accessible set '
                        f'for filter {eff_param!r}'
                    )
                auto_val = hha_auto_fill.get(eff_param, '')
                # For auto-fill filters, prefer the server-derived value
                # over any stale URL value that may have leaked from the client.
                if f.auto_fill_from_hha and auto_val:
                    filter_values[f.id] = auto_val
                elif url_val or auto_val:
                    filter_values[f.id] = url_val or auto_val
                elif (f.default_strategy or 'static') != 'static':
                    # Dynamic default — needs options; defer to second pass
                    filter_values[f.id] = '__DEFERRED__'
                else:
                    filter_values[f.id] = f.default_value or ''
            else:
                if (f.default_strategy or 'static') != 'static':
                    filter_values[f.id] = '__DEFERRED__'
                else:
                    filter_values[f.id] = f.default_value or ''

        # Geo context is NOT extracted separately — filter values already flow
        # through filter_values_by_name / sql_params to widgets and annotations
        # via their param_name (e.g. %(hha_state)s). No special geo handling needed.

        accessible_provider_ids = providers.ids if providers else []

        # Load dependency graph for constraint-aware option building
        dep_records = request.env['dashboard.filter.dependency'].sudo().search(
            [('page_id', '=', current_page.id)], order='sequence asc',
        )

        # ── Early-resolve deferred defaults for ROOT filters (no parents) ────
        # Root filters have no parent dependencies, so their options need no
        # constraints.  Resolve them first so child filters can use their
        # real values as constraints instead of the '__DEFERRED__' sentinel.
        #
        # NOTE: In bidirectional (cyclic) dependency graphs, ALL filters are
        # targets, so this loop resolves zero filters.  This is correct — on
        # first login all constraints are '__DEFERRED__' (skipped by the main
        # filter_options loop below), so every filter gets unfiltered options,
        # and compute_default_value() runs in the post-loop phase.
        filters_that_are_targets = set()
        for d in dep_records:
            filters_that_are_targets.add(d.target_filter_id.id)

        filter_options = {}
        for f in page_filters:
            if filter_values.get(f.id) == '__DEFERRED__' and f.id not in filters_that_are_targets:
                pids = accessible_provider_ids if f.scope_to_user_hha else None
                root_opts = f.get_options(provider_ids=pids)
                filter_options[f.id] = root_opts
                filter_values[f.id] = f.compute_default_value(root_opts)

        for f in page_filters:
            # remote_autocomplete NEVER preloads its roster — the whole point of
            # the type. get_options() already returns [] for it; skip the call
            # entirely so no 30-50K-row SELECT runs on page load.
            if f.ui_type == 'remote_autocomplete':
                filter_options[f.id] = []
                continue
            if f.manual_options or (f.model_id and f.field_id) or (f.schema_source_id and f.schema_column_id):
                # Build constraint_values from incoming dependencies (new system)
                constraint_values = {}
                for d in dep_records:
                    if d.target_filter_id.id == f.id:
                        src_val = filter_values.get(d.source_filter_id.id) or ''
                        if src_val and src_val != '__DEFERRED__':
                            constraint_values[d.source_filter_id.id] = src_val
                # Fall back to legacy depends_on_filter_id if no new deps
                if not constraint_values and f.depends_on_filter_id:
                    parent_val = filter_values.get(f.depends_on_filter_id.id) or None
                    if parent_val and parent_val != '__DEFERRED__':
                        constraint_values[f.depends_on_filter_id.id] = parent_val
                pids = accessible_provider_ids if f.scope_to_user_hha else None
                filter_options[f.id] = f.get_options(
                    constraint_values=constraint_values or None,
                    provider_ids=pids,
                )

        # Auto-select filters with exactly 1 cascaded option (no "All" option).
        # Handles: multi-CCN URLs where all providers share the same state,
        # or any cascade scenario where only one value is valid.
        for f in page_filters:
            if not f.include_all_option and f.id in filter_options:
                opts = filter_options[f.id]
                fval = filter_values.get(f.id, '')
                if not fval and len(opts) == 1:
                    filter_values[f.id] = opts[0]['value']

        # ── Resolve deferred dynamic defaults (need filter_options) ──────
        for f in page_filters:
            if filter_values.get(f.id) == '__DEFERRED__':
                opts = filter_options.get(f.id, [])
                filter_values[f.id] = f.compute_default_value(opts)

        filter_dep_map = {}
        for f in page_filters:
            child_key = f.param_name or f.field_name or ''
            dep = f.depends_on_filter_id
            parent_key = (dep.param_name or dep.field_name or '') if dep else ''
            if child_key and parent_key:
                filter_dep_map[child_key] = parent_key
        filter_dep_map_json = json.dumps(filter_dep_map)

        # ── 9. Widgets ─────────────────────────────────────────────────
        filter_values_by_name = {}
        for f in page_filters:
            key = f.param_name or f.field_name
            if key:
                filter_values_by_name[key] = filter_values.get(f.id, '')

        # Convert multi-select params from CSV strings to tuples for psycopg2.
        from ..utils.sql_params import build_sql_params
        multiselect_params = {
            (f.param_name or f.field_name)
            for f in page_filters if f.is_multiselect
        }
        sql_params = build_sql_params(filter_values_by_name, multiselect_params)

        # Inject user's selected HHA identity for widgets that want a YOU
        # comparison (e.g. ranked_detail_list with YOU indicator). Null when
        # multi-HHA user has no single provider resolved — the SQL CASE expr
        # returns 0 for all rows in that case (correct fallback).
        sql_params['selected_hha_ccn'] = (
            selected_provider.hha_ccn if selected_provider else None)
        sql_params['selected_hha_id'] = (
            selected_provider.id if selected_provider else None)

        portal_ctx = {
            'selected_hha':          selected_provider,
            'filter_values_by_name': filter_values_by_name,
            'sql_params':            sql_params,
            '_filter_defs':          page_filters.to_filter_defs(),
        }

        # ── Phase T: scoped execution bundles ──────────────────────────
        # Consumer table (plan v8, binding): page-level section / badge /
        # page_summary widget / global widget → GLOBAL filters only; tab
        # widget / tab section → global + SAME-tab. Partitioning divides
        # ONLY configured page-filter params; trusted system keys
        # (selected_hha_*) are injected after partitioning into every
        # bundle. With zero tab-scoped filters every consumer receives
        # portal_ctx ITSELF — identical objects, byte-identical behavior.
        _has_tab_filters = any(f.tab_id for f in page_filters)
        _scoped_ctx_cache = {}

        def _ctx_for_tab(tab):
            """Scoped bundle for a consumer assigned to ``tab`` (a
            dashboard.page.tab record or falsy = global consumer)."""
            if not _has_tab_filters:
                return portal_ctx
            cache_key = tab.id if tab else 0
            cached = _scoped_ctx_cache.get(cache_key)
            if cached is not None:
                return cached
            scoped = page_filters.filtered(
                lambda f: not f.tab_id or (tab and f.tab_id.id == tab.id))
            keys = {(f.param_name or f.field_name)
                    for f in scoped if (f.param_name or f.field_name)}
            fvbn = {k: v for k, v in filter_values_by_name.items()
                    if k in keys}
            ms = {(f.param_name or f.field_name)
                  for f in scoped if f.is_multiselect}
            sp = build_sql_params(fvbn, ms)
            # Trusted system keys ride EVERY bundle (post-partition).
            sp['selected_hha_ccn'] = sql_params['selected_hha_ccn']
            sp['selected_hha_id'] = sql_params['selected_hha_id']
            ctx = dict(portal_ctx)
            ctx['filter_values_by_name'] = fvbn
            ctx['sql_params'] = sp
            ctx['_filter_defs'] = scoped.to_filter_defs()
            _scoped_ctx_cache[cache_key] = ctx
            return ctx

        def _ctx_for_widget(w):
            if w.render_region == 'page_summary':
                return _ctx_for_tab(None)   # tab-independent → global only
            return _ctx_for_tab(w.tab_id or None)

        def _ctx_for_widget_with_filters(w):
            """Initial render: bind the widget's OWN filter defaults into a
            COPY of its scoped ctx (the API path binds request values). A
            widget with no widget filters gets the shared ctx unchanged —
            identical objects, identical behaviour."""
            ctx = _ctx_for_widget(w)
            declared = w.get_widget_filter_declarations()
            if not declared:
                return ctx
            return apply_widget_filter_values(
                ctx, declared, _wf_default_values(declared))

        # Load ALL widgets for the page (all tabs). Execute SQL only for
        # current-tab widgets. Other-tab widgets get deferred metadata —
        # React lazy-loads them via per-widget API when the tab is clicked.
        # Search by current_page.id, not page key — see filters comment.
        widgets = request.env['dashboard.widget'].sudo().search([
            ('page_id', '=', current_page.id if current_page else 0),
            ('is_active', '=', True),
        ], order='sequence asc') if current_page else request.env['dashboard.widget']
        widget_data = {}
        for w in widgets:
            w_tab_key = w.tab_id.key if w.tab_id else None
            # page_summary widgets are tab-independent → always eager (never deferred).
            if not w_tab_key or w_tab_key == current_tab_key or w.render_region == 'page_summary':
                # Current tab or no-tab widget → execute SQL, full data.
                #
                # For scope widgets in "Different SQL Per Option" mode
                # (scope_mode='independent' + scope_query_mode='query'), route
                # the initial render through the default scope option's
                # execute_option_sql so the first paint uses the per-tab
                # config (query, table_column_config, x/y columns) the admin
                # actually configured for that tab.  Without this, the initial
                # paint uses widget-level config (typically empty for scope
                # widgets) while subsequent scope-tab clicks use the option's
                # config — producing a visible inconsistency on first load
                # (e.g. for table widgets: all SQL columns appear as auto-
                # generated headers, then the "correct" subset appears after
                # the first user click).
                #
                # Fallbacks preserve existing behaviour:
                #   - no active options  → use widget.get_portal_data
                #   - no option SQL      → use widget.get_portal_data
                #   - non-query mode     → use widget.get_portal_data
                portal_data = None
                if (w.scope_mode == 'independent'
                        and w.scope_query_mode == 'query'):
                    active_opts = (
                        w.scope_option_ids
                         .filtered('is_active')
                         .sorted('sequence'))
                    if active_opts:
                        default_val = w.scope_default_value or ''
                        default_opt = (
                            active_opts.filtered(lambda o: o.value == default_val)
                            if default_val else active_opts.browse()
                        )
                        default_opt = default_opt[:1] or active_opts[:1]
                        if default_opt and (default_opt.query_sql or '').strip():
                            portal_data = default_opt.execute_option_sql(
                                _ctx_for_widget_with_filters(w))
                if portal_data is None:
                    portal_data = w.get_portal_data(_ctx_for_widget_with_filters(w))
                widget_data[w.id] = portal_data
            else:
                # Other tab → deferred metadata only (no SQL execution)
                widget_data[w.id] = {'_deferred': True}

        # ── 10. Page sections ──────────────────────────────────────────
        # Search by current_page.id, not page key — see filters comment.
        page_sections = request.env['dashboard.page.section'].sudo().search([
            ('page_id', '=', current_page.id if current_page else 0),
            ('is_active', '=', True),
        ], order='sequence asc') if current_page else request.env['dashboard.page.section']
        # Tab-level sections get global + same-tab params; page-level global only.
        section_data = {
            sec.id: sec.get_portal_data(_ctx_for_tab(sec.tab_id or None))
            for sec in page_sections
        }

        # ── 10b. Page header badges ───────────────────────────────────
        # SQL-driven badges for the page header. Passed to React via
        # data-initial-badges so they refresh on filter Apply (not QWeb).
        initial_badges = []
        has_page_header_start_badges = False
        has_page_header_end_badges = False
        # 'page_header_strip' = a row of badges UNDER the subtitle (opt-in;
        # renders as an extra grid row only when a badge is placed there).
        has_page_header_strip = False
        if current_page:
            active_badges = current_page.badge_ids.filtered(lambda b: b.is_active)
            for badge in active_badges:
                # Badges are global-only consumers (plan v8 consumer table).
                value = badge.execute_badge_sql(_ctx_for_tab(None))
                placement = badge.placement or 'below_header_end'
                if placement == 'page_header_start':
                    has_page_header_start_badges = True
                elif placement == 'page_header_end':
                    has_page_header_end_badges = True
                elif placement == 'page_header_strip':
                    has_page_header_strip = True
                initial_badges.append({
                    'id': badge.id,
                    'icon': badge.icon or '',
                    'value': value or '',
                    'font_size': badge.font_size or 0,
                    'text_color': badge.text_color or '',
                    'icon_color': badge.icon_color or '',
                    'is_link': badge.is_link,
                    'placement': placement,
                    'badge_style': badge.badge_style or 'text',
                    'sequence': badge.sequence,
                })
        initial_badges_json = json.dumps(initial_badges)
        has_page_header_badges = has_page_header_start_badges or has_page_header_end_badges

        # ── 10c. Page header filters (D1) ─────────────────────────────
        # Filters placed in the header via display_region. Only VISIBLE +
        # active filters count — a hidden (SQL-context) filter must not shift
        # the header layout. The combined gates below drive the SAME QWeb
        # header slots that badges use (React portals both into them), so a
        # header renders when EITHER a badge or a filter is placed there.
        has_page_header_start_filters = False
        has_page_header_end_filters = False
        for f in page_filters:
            if not f.is_visible:
                continue
            region = f.display_region or 'filter_bar'
            if region == 'page_header_start':
                has_page_header_start_filters = True
            elif region == 'page_header_end':
                has_page_header_end_filters = True
        has_page_header_start = has_page_header_start_badges or has_page_header_start_filters
        # The Export PDF button lives in the header END slot, so a PDF-enabled
        # page needs that slot even without end badges/filters.
        has_page_header_end = (has_page_header_end_badges or has_page_header_end_filters
                               or bool(current_page and current_page.pdf_export_enabled))
        # The strip row needs the grid layout too (it is a third grid row).
        has_page_header_actions = has_page_header_start or has_page_header_end or has_page_header_strip
        # Subtitle look (page-level opt-in; plain = unchanged markup)
        subtitle_style = (current_page and current_page.subtitle_style) or 'plain'
        subtitle_color = _safe_hex(current_page and current_page.subtitle_color)
        subtitle_accent_color = _safe_hex(current_page and current_page.subtitle_accent_color)

        # ── 11. Phase 7 — React shell data ─────────────────────────────
        # Build JSON blobs and a fresh JWT for the React app-root div.
        # These are embedded as data-* attributes; React reads them on mount.
        # Stamp server-side activity: a full dashboard render IS activity.
        # (The idle-stale check in step 2b already ran, so a stale session
        # never reaches this stamp.)
        _stamp_portal_activity(app)
        from .auth_api import _access_token_ttl
        token_expires_in = _access_token_ttl(app)
        portal_access_token = _make_portal_access_token(request.env.user, app)
        page_config_json = _build_page_config_json(
            app, current_page, tabs, page_filters, filter_options,
            filter_dep_map_json, current_tab_key,
            filter_values=filter_values,
        )
        initial_widget_data_json = _build_initial_widgets_json(widgets, widget_data)
        initial_sections_json = _build_initial_sections_json(page_sections, section_data)

        # ── 12. Render ─────────────────────────────────────────────────
        values = self._prepare_portal_layout_values()
        values.update({
            'app':        app,
            'page_name':  'posterra',
            'portal_type': app.access_mode,   # kept for backward compat with template conditions
            'page_title': app.name + ' — ' + (current_page.name if current_page else 'Dashboard'),
            # Provider context
            'providers':           providers,
            'provider_count':      len(providers),
            'selected_provider':   selected_provider,
            'org_display_name':    org_display_name,
            'current_hha_id':      current_hha_id,
            # Navigation
            'sections_with_pages': sections_with_pages,
            'pages':               pages,
            'current_page':        current_page,
            'current_page_key':    effective_page_key,
            'tabs':                tabs,
            'current_tab_key':     current_tab_key,
            'current_tab_name':    current_tab_name,
            # Context filters
            'page_filters':        page_filters,
            'filter_values':       filter_values,
            'filter_options':      filter_options,
            'filter_dep_map_json': filter_dep_map_json,
            'accessible_provider_ids_json': json.dumps(accessible_provider_ids),
            # Geo data
            'provider_geo_data_json': json.dumps(provider_geo_data),
            'provider_map_json':      json.dumps(provider_map),
            # Widgets
            'widgets':      widgets,
            'widget_data':  widget_data,
            # Page sections
            'page_sections': page_sections,
            'section_data':  section_data,
            # Page header badges (React-rendered)
            'initial_badges_json': initial_badges_json,
            # Opt-in page-header annotation slots — drive the QWeb
            # --with-actions modifier + portal-target divs. Template-context
            # only; no page-config records are touched.
            'has_page_header_start_badges': has_page_header_start_badges,
            'has_page_header_end_badges':   has_page_header_end_badges,
            'has_page_header_badges':       has_page_header_badges,
            # D1: header-placed filters share the badge slots. Combined gates
            # fire when EITHER a badge or a filter occupies the slot.
            'has_page_header_start_filters': has_page_header_start_filters,
            'has_page_header_end_filters':   has_page_header_end_filters,
            'has_page_header_start':         has_page_header_start,
            'has_page_header_end':           has_page_header_end,
            'has_page_header_actions':       has_page_header_actions,
            'has_page_header_strip':         has_page_header_strip,
            'subtitle_style':                subtitle_style,
            'subtitle_color':                subtitle_color,
            'subtitle_accent_color':         subtitle_accent_color,
            # Sidebar theme (admin-configurable per app)
            'sidebar_theme': app.sidebar_theme or 'dark',
            # Phase 7 — React shell data (embedded as data-* on #app-root)
            'portal_access_token':      portal_access_token,
            'token_expires_in':         token_expires_in,
            'react_assets':             _react_dist_assets(),
            'page_config_json':         page_config_json,
            'initial_widget_data_json': initial_widget_data_json,
            'initial_sections_json':    initial_sections_json,
            # is_admin removed — admin controls are in Odoo backend, not portal
        })
        return request.render('posterra_portal.dashboard', values)

    # ------------------------------------------------------------------ #
    # WHITE-LABEL LOGIN — subdomain-resolved                              #
    # Branded login page at /login on each app subdomain                  #
    # (e.g. posterra.example.com/login). The app comes from the host;    #
    # branding (logo, colours, tagline) is loaded from the saas.app.    #
    # ------------------------------------------------------------------ #
    @route(['/login'], type='http', auth='none',
           methods=['GET', 'POST'], readonly=False, website=True)
    def posterra_login(self, redirect=None, **kw):
        """Branded login page for any registered saas.app.

        GET  — render the login form (unauthenticated).
        POST — authenticate; on success redirect to the right dashboard.
        """
        ensure_db()

        # Set up a public env so request.env is usable even before login
        if request.env.uid is None:
            if request.session.uid is None:
                request.env['ir.http']._auth_method_public()
            else:
                request.update_env(user=request.session.uid)

        # Resolve app from the request's host subdomain
        app = get_app_from_host()
        if not app:
            # Bare host hitting /login — fall back to Odoo's standard login.
            # Real users always land here via an app subdomain.
            return request.redirect('/web/login')
        app_key = app.app_key

        # Already authenticated → send to the dashboard root for this app
        if request.session.uid:
            target = redirect or '/'
            return request.redirect(target)

        login_url = '/login'
        values = {
            'app':       app,
            'login_url': login_url,
            'redirect':  redirect or '',
            'login_val': '',
            'error':     None,
            'message':   None,
        }

        if request.httprequest.method == 'POST':
            login_val = kw.get('login', '').strip()
            password  = kw.get('password', '')
            values['login_val'] = login_val
            try:
                credential = {
                    'login':    login_val,
                    'password': password,
                    'type':     'password',
                }
                request.session.authenticate(request.env, credential)
                # Fresh login = fresh activity for this app's idle clock.
                _stamp_portal_activity(app)
                # Redirect to the explicit redirect param, or to this app's
                # dashboard root. Same-origin since the user is already on
                # the right subdomain.
                target = redirect or '/'
                return request.redirect(target)
            except odoo.exceptions.AccessDenied as e:
                if e.args == odoo.exceptions.AccessDenied().args:
                    values['error'] = 'Wrong email or password'
                else:
                    values['error'] = e.args[0]

        response = request.render('posterra_portal.login', values)
        response.headers['Cache-Control'] = 'no-cache'
        response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        return response
