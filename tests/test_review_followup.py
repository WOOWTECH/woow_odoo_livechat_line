"""B1: unprivileged personal defaults must not create LINE identities."""
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install', 'line_candidate', 'line_review_followup', 'line_ci')
class TestReviewPersonalDefaults(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.employee = new_test_user(cls.env, login='line_defaults_employee', groups='base.group_user')
        cls.operator = new_test_user(cls.env, login='line_defaults_operator',
                                    groups='base.group_user,im_livechat.im_livechat_group_user')
        cls.livechat = cls.env['im_livechat.channel'].sudo().create({
            'name': 'Review defaults livechat', 'line_enabled': True,
            'line_channel_id': 'review-defaults-channel', 'line_channel_secret': 'synthetic-only',
        })

    def _assert_personal_defaults_rejected(self, user):
        from odoo.addons.woow_line_base.models import line_api_service
        self.assertFalse(user.has_group('base.group_system'))
        self.assertFalse(user.has_group('im_livechat.im_livechat_group_manager'))
        defaults = self.env['ir.default'].with_user(user)
        Channel = self.env['discuss.channel'].with_user(user)
        examples = {
            'line_user_id': 'U' + '1' * 32,
            'line_display_name': 'Injected identity',
            'line_picture_url': 'https://example.invalid/injected',
            'line_processed_message_ids': '["injected"]',
        }
        with patch.object(line_api_service, 'http_requests') as http:
            for field, value in examples.items():
                with self.subTest(field=field):
                    field_id = self.env['ir.model.fields']._get('discuss.channel', field).id
                    # Exercise the actual public API as this ordinary user,
                    # without sudo and without context defaults.
                    self.assertTrue(defaults.set('discuss.channel', field, value, user_id=True))
                    try:
                        before = self.env['discuss.channel'].sudo().search_count([])
                        with self.assertRaises(AccessError), self.cr.savepoint():
                            Channel.create({
                                'name': 'Review injected channel',
                                'livechat_channel_id': self.livechat.id,
                            })
                        self.assertEqual(self.env['discuss.channel'].sudo().search_count([]), before)
                    finally:
                        defaults.search([('field_id', '=', field_id), ('user_id', '=', user.id)]).unlink()
            self.assertEqual(http.mock_calls, [], 'Denied creation must not call remote APIs')

    def test_employee_personal_identity_defaults_are_rejected(self):
        self._assert_personal_defaults_rejected(self.employee)

    def test_operator_personal_identity_defaults_are_rejected(self):
        self._assert_personal_defaults_rejected(self.operator)

    def test_model_empty_processed_ids_and_plain_creation_still_work(self):
        from odoo.addons.woow_line_base.models import line_api_service
        with patch.object(line_api_service, 'http_requests') as http:
            for user in (self.employee, self.operator):
                with self.subTest(role=user.id):
                    Channel = self.env['discuss.channel'].with_user(user)
                    self.assertEqual(Channel.default_get(['line_processed_message_ids']),
                                     {'line_processed_message_ids': '[]'})
                    channel = Channel.create({
                        'name': 'Review ordinary channel', 'livechat_channel_id': self.livechat.id,
                    })
                    self.assertFalse(channel.line_user_id)
                    self.assertFalse(channel.line_display_name)
                    self.assertFalse(channel.line_picture_url)
                    self.assertEqual(channel.line_processed_message_ids, '[]')
                    channel.message_post(body='Ordinary internal message', message_type='comment')
            self.assertEqual(http.mock_calls, [], 'Ordinary channels must not send to LINE')
