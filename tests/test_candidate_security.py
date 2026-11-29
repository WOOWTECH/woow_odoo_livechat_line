"""Private remediation regressions using synthetic LINE identities only."""
import base64
from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user, tagged

from ..controllers import webhook


@tagged('post_install', '-at_install', 'line_candidate', 'line_ci')
class TestCandidateLivechatSecurity(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.employee = new_test_user(cls.env, login='candidate_chat_employee', groups='base.group_user')
        cls.operator = new_test_user(cls.env, login='candidate_chat_operator',
                                    groups='base.group_user,im_livechat.im_livechat_group_user')
        cls.manager = new_test_user(cls.env, login='candidate_chat_manager',
                                   groups='base.group_user,im_livechat.im_livechat_group_manager,woow_line_base.group_line_manager')
        cls.livechat = cls.env['im_livechat.channel'].sudo().create({
            'name': 'Candidate livechat', 'line_enabled': True,
            'line_channel_id': 'candidate-channel', 'line_channel_secret': 'candidate-dummy',
        })
        cls.channel = cls.env['discuss.channel'].sudo().create({
            'name': 'Candidate LINE', 'line_user_id': 'U' + 'd' * 32,
            'livechat_channel_id': cls.livechat.id,
            'channel_member_ids': [(0, 0, {'partner_id': cls.manager.partner_id.id})],
        })
        cls.guest = cls.env['mail.guest'].sudo().create({
            'name': 'Candidate guest', 'line_user_id': 'U' + 'e' * 32,
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Candidate target'})
        cls.env['ir.config_parameter'].sudo().set_param('web.base.url', 'https://candidate.example.invalid')

    def test_context_defaults_cannot_set_any_protected_field(self):
        Channel = self.env['discuss.channel'].with_user(self.employee)
        examples = {
            'line_user_id': 'U' + 'a' * 32, 'line_display_name': 'forged',
            'line_picture_url': 'https://example.invalid/avatar',
            'line_processed_message_ids': '[]', 'line_reply_token': 'candidate-dummy',
            'line_reply_token_at': '2026-01-01 00:00:00',
        }
        api = type(self.env['line.api.service'])
        with patch.object(api, '_push_message_raw') as push:
            for name, value in examples.items():
                context = {'default_' + name: value, 'default_livechat_channel_id': self.livechat.id}
                with self.subTest(field=name), self.assertRaises(AccessError):
                    Channel.with_context(**context).create({'name': 'forged context'})
            with self.assertRaises(AccessError):
                self.channel.with_user(self.employee).copy(default={'name': 'forged copy'})
        push.assert_not_called()

    def test_manager_and_sudo_defaults_and_plain_employee_create_work(self):
        plain = self.env['discuss.channel'].with_user(self.employee).create({'name': 'Candidate plain'})
        self.assertFalse(plain.line_user_id)
        for Channel in (self.env['discuss.channel'].with_user(self.manager), self.env['discuss.channel'].sudo()):
            channel = Channel.with_context(default_line_user_id='U' + 'f' * 32).create({'name': 'trusted default'})
            self.assertEqual(channel.line_user_id, 'U' + 'f' * 32)

    def test_operator_cannot_create_or_invoke_binding_wizard(self):
        Wizard = self.env['line.guest.link.partner.wizard']
        vals = {'guest_id': self.guest.id, 'partner_id': self.partner.id}
        with self.assertRaises(AccessError):
            Wizard.with_user(self.operator).create(vals)
        # A legacy wizard or transient created by trusted code must still be guarded.
        wizard = Wizard.sudo().create(vals)
        for user in (self.employee, self.operator):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                wizard.with_user(user).action_link()
            with self.assertRaises(AccessError):
                self.guest.with_user(user).action_link_to_partner()
        self.assertFalse(self.guest.line_partner_id)
        self.assertFalse(self.env['line.user'].search([('line_user_id', '=', self.guest.line_user_id)]))

    def test_line_manager_can_bind_guest(self):
        wizard = self.env['line.guest.link.partner.wizard'].with_user(self.manager).create({
            'guest_id': self.guest.id, 'partner_id': self.partner.id})
        self.assertEqual(wizard.action_link()['type'], 'ir.actions.act_window_close')
        self.assertEqual(self.guest.line_partner_id, self.partner)
        self.assertEqual(self.env['line.user'].search(
            [('line_user_id', '=', self.guest.line_user_id)]).partner_id, self.partner)

    def _incoming(self, payload, content_type, filename='guest.html', message_type='file'):
        request_stub = SimpleNamespace(env=self.env)
        api = type(self.env['line.api.service'])
        with patch.object(webhook, 'request', request_stub), \
                patch.object(api, 'get_access_token', return_value='candidate-dummy'), \
                patch.object(api, 'get_content', return_value=(payload, content_type)):
            webhook.LineWebhookController()._create_message(
                {'id': 'candidate-media', 'fileName': filename}, message_type,
                self.channel, self.guest, self.livechat)
        message = self.env['mail.message'].search([
            ('model', '=', 'discuss.channel'), ('res_id', '=', self.channel.id),
            ('attachment_ids', '!=', False)], order='id desc', limit=1)
        self.assertEqual(len(message.attachment_ids), 1)
        return message.attachment_ids

    def test_guest_html_svg_and_unknown_stored_with_inert_mimetype(self):
        for payload, header, filename in (
            (b'<html><script>alert(1)</script></html>', 'text/html', 'guest.html'),
            (b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>', 'image/svg+xml', 'guest.svg'),
            (b'<html><script>alert(1)</script></html>', 'application/octet-stream', 'guest.html'),
            (b'<svg onload="alert(1)"/>', None, 'guest.svg'),
            (b'<html><script>alert(1)</script></html>', 'application/xhtml+xml', 'guest.xhtml'),
        ):
            with self.subTest(header=header):
                attachment = self._incoming(payload, header, filename)
                self.assertEqual(attachment.mimetype, 'text/plain')
                self.assertEqual(base64.b64decode(attachment.datas), payload)

    def test_pdf_and_png_keep_normal_storage_type(self):
        png = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nSIAAAAASUVORK5CYII=')
        self.assertEqual(self._incoming(b'%PDF-1.4\n', 'application/pdf', 'normal.pdf').mimetype, 'application/pdf')
        self.assertEqual(self._incoming(png, 'image/png', 'normal.png', 'image').mimetype, 'image/png')

    def _outgoing_message(self, channel=None):
        return self.env['mail.message'].with_context(from_line_webhook=True).create({
            'model': 'discuss.channel', 'res_id': (channel or self.channel).id,
            'message_type': 'comment', 'body': '<p>normal reply</p>',
        })

    def test_foreign_attachments_never_get_tokens_or_urls_but_local_files_send(self):
        other = self.env['discuss.channel'].sudo().create({'name': 'Other candidate conversation'})
        other_message = self._outgoing_message(other)
        message = self._outgoing_message()
        fixtures = (
            ('discuss.channel', other.id, 'foreign-channel.pdf'),
            ('res.partner', self.partner.id, 'foreign-record.pdf'),
            ('mail.message', other_message.id, 'foreign-message.pdf'),
            (False, 0, 'unattached.pdf'),
            ('discuss.channel', self.channel.id, 'local-channel.pdf'),
            ('mail.message', message.id, 'local-message.pdf'),
        )
        attachments = self.env['ir.attachment'].sudo().create([{
            'name': name, 'res_model': model, 'res_id': res_id,
            'mimetype': 'application/pdf', 'datas': base64.b64encode(b'%PDF-test'),
        } for model, res_id, name in fixtures])
        message.attachment_ids = [(6, 0, attachments.ids)]
        api = type(self.env['line.api.service'])
        captured = []

        def push(_api, token, uid, messages):
            captured.extend(messages)
            return True, 200, '{}'

        with patch.object(api, 'get_access_token', return_value='candidate-dummy'), \
                patch.object(api, '_push_message_raw', push):
            self.channel._notify_line_user(message)
        outgoing = str(captured)
        for attachment in attachments[:4]:
            self.assertFalse(attachment.access_token)
            self.assertNotIn(attachment.name, outgoing)
            self.assertNotIn('/web/content/%s?' % attachment.id, outgoing)
        for attachment in attachments[4:]:
            self.assertTrue(attachment.access_token)
            self.assertIn(attachment.name, outgoing)
            self.assertIn('/web/content/%s?' % attachment.id, outgoing)
        self.assertTrue(any(item['type'] == 'text' for item in captured))
