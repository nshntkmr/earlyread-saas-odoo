# -*- coding: utf-8 -*-
"""/api/v1/filters/resolve: ``value_changed`` on ``resets_target`` edges.

Regression (Dec 2026): the "pre-clear reachable reset targets" step blanks
every reset target in the server snapshot BEFORE the BFS, and the reset
branch then compared its new value against that blanked snapshot. A reset to
'' therefore read '' → '' = "unchanged", and the client (which only applies
``new_value`` when ``value_changed`` is true) kept the stale value selected.
These tests pin ``value_changed`` to the value the CLIENT sent.

``get_options`` is patched on the filter class (the patch is visible to the
in-process test server thread), so no Schema Source table is needed.

Run (scratch DB only):
    odoo-bin --test-enable -u posterra_portal --test-tags posterra_cascade_reset \\
             --stop-after-init -d <scratch_db>
"""
import json
from unittest.mock import patch

from odoo.tests import HttpCase, tagged


def _opts(*values):
    return [{'value': v, 'label': v} for v in values]


@tagged('post_install', '-at_install', 'posterra_cascade_reset')
class TestCascadeResolveReset(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Group = cls.env['res.groups'].sudo()
        IMD = cls.env['ir.model.data'].sudo()
        portal_group = cls.env.ref('base.group_portal')
        # A fresh scratch DB has no JWT secret; the read-only resolve route
        # would otherwise try to create one on every request (logged INSERT
        # errors in a read-only transaction).
        ICP = cls.env['ir.config_parameter'].sudo()
        if not ICP.get_param('posterra_portal.jwt_secret'):
            ICP.set_param('posterra_portal.jwt_secret', 'casc-reset-test-secret')

        cls.grp = Group.create({
            'name': 'Cascade Reset Users', 'implied_ids': [(4, portal_group.id)]})
        IMD.create({'module': 'posterra_portal', 'name': 'group_cascade_reset',
                    'model': 'res.groups', 'res_id': cls.grp.id, 'noupdate': True})
        cls.app = cls.env['saas.app'].sudo().create({
            'name': 'Cascade Reset App', 'app_key': 'cascreset',
            'access_mode': 'group',
            'access_group_xmlid': 'posterra_portal.group_cascade_reset',
            'is_active': True})
        cls.pwd = 'pa$$word123!'
        cls.user = cls.env['res.users'].sudo().create({
            'name': 'Cascade Reset User', 'login': 'casc_reset@test.local',
            'email': 'casc_reset@test.local', 'password': cls.pwd,
            'group_ids': [(4, portal_group.id), (4, cls.grp.id)]})
        cls.user.partner_id.sudo().portal_app_ids = [(6, 0, [cls.app.id])]

        cls.nav = cls.env['dashboard.nav.section'].sudo().create(
            {'name': 'Cascade Reset Nav', 'key': 'casc_reset_nav'})
        cls.page = cls.env['dashboard.page'].sudo().create({
            'name': 'Cascade Reset Page', 'key': 'casc_reset_page',
            'app_id': cls.app.id, 'nav_section_id': cls.nav.id,
            'portal_type': 'all', 'is_active': True})
        Filter = cls.env['dashboard.page.filter'].sudo()
        cls.role = Filter.create({
            'page_id': cls.page.id, 'label': 'Role', 'param_name': 'role',
            'field_name': 'role', 'is_active': True})
        cls.provider = Filter.create({
            'page_id': cls.page.id, 'label': 'Provider', 'param_name': 'npi',
            'field_name': 'npi', 'is_active': True})
        cls.clinic = Filter.create({
            'page_id': cls.page.id, 'label': 'Clinic', 'param_name': 'clinic',
            'field_name': 'clinic', 'is_multiselect': True, 'is_active': True})
        Dep = cls.env['dashboard.filter.dependency'].sudo()
        cls.dep_provider = Dep.create({
            'page_id': cls.page.id, 'source_filter_id': cls.role.id,
            'target_filter_id': cls.provider.id, 'source_param': 'role',
            'target_param': 'npi', 'propagation': 'required',
            'resets_target': True})
        cls.dep_clinic = Dep.create({
            'page_id': cls.page.id, 'source_filter_id': cls.role.id,
            'target_filter_id': cls.clinic.id, 'source_param': 'role',
            'target_param': 'clinic', 'propagation': 'required',
            'resets_target': True})

        # remote_autocomplete reset target (never enumerated on cascade).
        Source = cls.env['dashboard.schema.source'].sudo()
        cls.source = Source.create(
            {'name': 'casc_reset_src', 'table_name': 'casc_reset_patient_dim'})
        Col = cls.env['dashboard.schema.column'].sudo()
        cls.col_eid = Col.create({'source_id': cls.source.id, 'column_name': 'eid',
                                  'display_name': 'EID', 'data_type': 'text'})
        cls.col_name = Col.create({'source_id': cls.source.id,
                                   'column_name': 'patient_name',
                                   'display_name': 'Name', 'data_type': 'text'})
        cls.patient = Filter.create({
            'page_id': cls.page.id, 'label': 'Find patient', 'param_name': 'EID',
            'ui_type': 'remote_autocomplete', 'schema_source_id': cls.source.id,
            'schema_column_id': cls.col_eid.id, 'display_template_source': 'schema',
            'display_template': '{patient_name}',
            'search_column_ids': [(6, 0, [cls.col_eid.id, cls.col_name.id])],
            'search_page_size': 50, 'search_min_chars': 2, 'is_active': True,
            'is_visible': True})
        cls.dep_patient = Dep.create({
            'page_id': cls.page.id, 'source_filter_id': cls.role.id,
            'target_filter_id': cls.patient.id, 'source_param': 'role',
            'target_param': 'EID', 'propagation': 'required',
            'resets_target': True})

    # ── helpers ──────────────────────────────────────────────────────────────
    def _token(self):
        resp = self.url_open('/api/v1/auth/login', data=json.dumps({
            'login': self.user.login, 'password': self.pwd,
            'app_key': self.app.app_key}),
            headers={'Content-Type': 'application/json'})
        return resp.json()['access_token']

    def _resolve(self, current_values, options_by_filter):
        """Change Role → MD; ``options_by_filter`` = {filter_id: [values]}."""
        token = self._token()

        def fake_get_options(rec, *args, **kwargs):
            return _opts(*options_by_filter.get(rec.id, ()))

        with patch.object(type(self.provider), 'get_options',
                          autospec=True, side_effect=fake_get_options):
            resp = self.url_open('/api/v1/filters/resolve', data=json.dumps({
                'page_id': self.page.id, 'changed_filter_id': self.role.id,
                'changed_value': 'MD',
                'current_values': dict(current_values, role='MD'),
            }), headers={'Content-Type': 'application/json',
                         'Authorization': f'Bearer {token}'})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()['updated_filters']

    def _set_resets(self, value):
        (self.dep_provider | self.dep_clinic).sudo().write(
            {'resets_target': value})

    # ── resets_target=True ───────────────────────────────────────────────────
    def test_reset_stale_value_reports_change(self):
        """DPM provider NPI no longer valid for MD → '' AND value_changed."""
        self._set_resets(True)
        upd = self._resolve(
            {'npi': '1111111111', 'clinic': ''},
            {self.provider.id: ['2222222222', '3333333333']})
        p = upd[str(self.provider.id)]
        self.assertEqual(p['new_value'], '')
        self.assertTrue(p['value_changed'])

    def test_reset_single_option_auto_select_reports_change(self):
        self._set_resets(True)
        upd = self._resolve(
            {'npi': '1111111111', 'clinic': ''},
            {self.provider.id: ['2222222222']})
        p = upd[str(self.provider.id)]
        self.assertEqual(p['new_value'], '2222222222')
        self.assertTrue(p['value_changed'])

    def test_reset_single_option_same_as_held_is_unchanged(self):
        self._set_resets(True)
        upd = self._resolve(
            {'npi': '2222222222', 'clinic': ''},
            {self.provider.id: ['2222222222']})
        p = upd[str(self.provider.id)]
        self.assertEqual(p['new_value'], '2222222222')
        self.assertFalse(p['value_changed'])

    def test_reset_empty_target_stays_unchanged(self):
        self._set_resets(True)
        upd = self._resolve(
            {'npi': '', 'clinic': ''},
            {self.provider.id: ['2222222222', '3333333333']})
        p = upd[str(self.provider.id)]
        self.assertEqual(p['new_value'], '')
        self.assertFalse(p['value_changed'])

    def test_reset_multiselect_all_csv_reports_change(self):
        self._set_resets(True)
        upd = self._resolve(
            {'npi': '', 'clinic': 'OLD1'},
            {self.clinic.id: ['C1', 'C2']})
        c = upd[str(self.clinic.id)]
        self.assertEqual(c['new_value'], 'C1,C2')
        self.assertTrue(c['value_changed'])

    def test_reset_remote_autocomplete_reports_change(self):
        self._set_resets(True)
        upd = self._resolve({'npi': '', 'clinic': '', 'EID': 'E1'}, {})
        r = upd[str(self.patient.id)]
        self.assertEqual(r['new_value'], '')
        self.assertEqual(r['options'], [])
        self.assertTrue(r['value_changed'])

    # ── resets_target=False (unchanged behaviour) ────────────────────────────
    def test_keep_valid_value_unchanged(self):
        self._set_resets(False)
        try:
            upd = self._resolve(
                {'npi': '2222222222', 'clinic': ''},
                {self.provider.id: ['2222222222', '3333333333']})
        finally:
            self._set_resets(True)
        p = upd[str(self.provider.id)]
        self.assertEqual(p['new_value'], '2222222222')
        self.assertFalse(p['value_changed'])

    def test_keep_invalid_value_cleared(self):
        self._set_resets(False)
        try:
            upd = self._resolve(
                {'npi': '1111111111', 'clinic': ''},
                {self.provider.id: ['2222222222', '3333333333']})
        finally:
            self._set_resets(True)
        p = upd[str(self.provider.id)]
        self.assertEqual(p['new_value'], '')
        self.assertTrue(p['value_changed'])
