"""A LINE conversation stays on the Live Chat channel it was bound to.

The Live Chat channel decides which official account's credentials are used
to reply. Synthetic identities and credentials only; no request leaves Odoo.
"""
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install', 'line_ci')
class TestLineConversationChannelGuard(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.operator = new_test_user(cls.env, login='line_move_operator',
                                     groups='base.group_user,im_livechat.im_livechat_group_user')
        cls.manager = new_test_user(cls.env, login='line_move_manager',
                                    groups='base.group_user,im_livechat.im_livechat_group_manager')
        Livechat = cls.env['im_livechat.channel'].sudo()
        cls.home = Livechat.create({
            'name': 'Move guard home', 'line_enabled': True,
            'line_channel_id': 'move-guard-home', 'line_channel_secret': 'synthetic-only',
        })
        cls.other = Livechat.create({
            'name': 'Move guard other', 'line_enabled': True,
            'line_channel_id': 'move-guard-other', 'line_channel_secret': 'synthetic-only',
        })
        cls.conversation = cls._livechat_session('Move guard LINE', 'U' + '7' * 32)
        cls.plain = cls._livechat_session('Move guard plain', False)

    @classmethod
    def _livechat_session(cls, name, line_user_id):
        return cls.env['discuss.channel'].sudo().create({
            'name': name, 'channel_type': 'livechat',
            'livechat_channel_id': cls.home.id, 'livechat_active': True,
            'livechat_operator_id': cls.operator.partner_id.id,
            'line_user_id': line_user_id,
            # Both are members, so core record rules let both write the session;
            # what differs is only the LINE guard.
            'channel_member_ids': [(0, 0, {'partner_id': cls.operator.partner_id.id}),
                                   (0, 0, {'partner_id': cls.manager.partner_id.id})],
        })

    def _no_line_requests(self):
        from odoo.addons.woow_line_base.models import line_api_service
        return patch.object(line_api_service, 'http_requests')

    def test_operator_can_edit_the_conversation(self):
        self.assertFalse(self.operator.has_group('im_livechat.im_livechat_group_manager'))
        with self._no_line_requests() as http:
            self.conversation.with_user(self.operator).write({'description': 'Operator note'})
        self.assertEqual(self.conversation.description, 'Operator note')
        self.assertEqual(http.mock_calls, [])

    def test_operator_cannot_move_a_line_conversation(self):
        Conversation = self.conversation.with_user(self.operator)
        attempts = (
            {'livechat_channel_id': self.other.id},
            {'livechat_channel_id': False},
            {'livechat_channel_id': self.other.id, 'description': 'Moved'},
        )
        with self._no_line_requests() as http:
            for vals in attempts:
                with self.subTest(vals=vals), self.assertRaises(AccessError), self.cr.savepoint():
                    Conversation.write(vals)
            with self.assertRaises(AccessError), self.cr.savepoint():
                (self.plain | self.conversation).with_user(self.operator).write(
                    {'livechat_channel_id': self.other.id})
        self.assertEqual(http.mock_calls, [], 'A refused move must not reach LINE')
        self.assertEqual(self.conversation.livechat_channel_id, self.home)
        self.assertFalse(self.conversation.description)
        self.assertEqual(self.plain.livechat_channel_id, self.home)

    def test_unchanged_channel_and_unbound_sessions_still_work(self):
        with self._no_line_requests() as http:
            self.conversation.with_user(self.operator).write({'livechat_channel_id': self.home.id})
            self.plain.with_user(self.operator).write({'livechat_channel_id': self.other.id})
        self.assertEqual(http.mock_calls, [])
        self.assertEqual(self.conversation.livechat_channel_id, self.home)
        self.assertEqual(self.plain.livechat_channel_id, self.other)

    def test_managers_and_trusted_code_can_move_a_line_conversation(self):
        self.conversation.with_user(self.manager).write({'livechat_channel_id': self.other.id})
        self.assertEqual(self.conversation.livechat_channel_id, self.other)
        self.conversation.sudo().write({'livechat_channel_id': self.home.id})
        self.assertEqual(self.conversation.livechat_channel_id, self.home)
