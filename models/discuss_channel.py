# Part of Odoo. See LICENSE file for full copyright and licensing details.

import json
import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from ..tools.line_text import html_to_line_text, split_line_text

_logger = logging.getLogger(__name__)

class DiscussChannel(models.Model):
    """Extend Discuss channel to add LINE user association."""
    _inherit = 'discuss.channel'

    line_user_id = fields.Char(
        string='LINE User ID',
        index=True,
        help='LINE User ID associated with this conversation.',
    )
    line_display_name = fields.Char(
        string='LINE Display Name',
        help='Display name from LINE profile.',
    )
    line_picture_url = fields.Char(
        string='LINE Picture URL',
        help='Profile picture URL from LINE.',
    )
    line_processed_message_ids = fields.Text(
        default='[]',
        help='JSON list of recently processed LINE message.id values for '
             'this conversation, most-recent last. Used to make webhook '
             'redelivery idempotent — see _line_try_claim_message.',
    )
    # Reply token of the customer's latest LINE event (message or postback)
    # and when Odoo received it. LINE does not count reply messages toward the
    # official account's monthly message quota (push messages are counted), so
    # the first reply within the token's lifetime goes out as a free reply.
    # Written and consumed with plain SQL (_line_store_reply_token /
    # _line_claim_reply_token) so a busy conversation does not trigger
    # discuss.channel write side effects on every incoming message.
    line_reply_token = fields.Char(copy=False, groups='base.group_system')
    line_reply_token_at = fields.Datetime(copy=False, groups='base.group_system')

    # The fields that make a channel "a LINE conversation". Whoever can set
    # them can make Odoo push messages to any LINE user id through the
    # official account (see _notify_line_user, which uses sudo() for the
    # credentials). Core gives every internal user create/write on
    # discuss.channel, so only trusted code (sudo, e.g. the webhook) and
    # Live Chat managers may set them.
    _LINE_PROTECTED_FIELDS = frozenset((
        'line_user_id', 'line_display_name', 'line_picture_url',
        'line_processed_message_ids', 'line_reply_token', 'line_reply_token_at',
    ))

    # The Live Chat channel of a LINE conversation decides which official
    # account's credentials _notify_line_user reads (with sudo()) to reply.
    # Once a conversation is bound to a LINE user, only trusted code and Live
    # Chat managers may point it at another channel; conversations without a
    # LINE user are not affected. A conversation can only be created already
    # bound by setting line_user_id, which _LINE_PROTECTED_FIELDS guards for
    # explicit values, context defaults and merged (personal) defaults alike.
    _LINE_BOUND_FIELDS = frozenset(('livechat_channel_id',))

    def _line_is_trusted_writer(self):
        return self.env.su or self.env.user.has_group('im_livechat.im_livechat_group_manager')

    def _line_check_protected_fields(self, vals_list):
        if self._line_is_trusted_writer():
            return
        for vals in vals_list:
            if self._LINE_PROTECTED_FIELDS & set(vals):
                raise AccessError(_('Only Live Chat managers can change LINE conversation fields.'))

    def _line_check_bound_fields(self, vals):
        """Refuse moving a LINE conversation to another Live Chat channel.

        Writing the value a conversation already has is allowed.
        """
        names = self._LINE_BOUND_FIELDS & set(vals)
        if not names or self._line_is_trusted_writer():
            return
        for name in names:
            value = vals[name]
            new_id = value.id if isinstance(value, models.BaseModel) else (value or False)
            if any(channel.line_user_id and channel[name].id != new_id for channel in self.sudo()):
                raise AccessError(_('Only Live Chat managers can move a LINE conversation to another Live Chat channel.'))

    @api.model_create_multi
    def create(self, vals_list):
        defaults = {field: self.env.context['default_' + field]
                    for field in self._LINE_PROTECTED_FIELDS
                    if 'default_' + field in self.env.context}
        self._line_check_protected_fields([defaults] + vals_list)
        return super().create(vals_list)

    def _add_missing_default_values(self, values):
        # Validate the exact values the ORM will create, after default_get has
        # merged context, personal ir.default and model defaults. Checking only
        # create's explicit vals/context leaves the personal-default RPC open.
        values = super()._add_missing_default_values(values)
        protected_values = {
            name: value for name, value in values.items()
            if name in self._LINE_PROTECTED_FIELDS
            if value not in (False, None, '')
            # The model's empty deduplication history is a harmless default.
            if not (name == 'line_processed_message_ids' and value == '[]')
        }
        self._line_check_protected_fields([protected_values])
        return values

    def _create_attachments_for_post(self, values_list, extra_list):
        # Odoo 18 core ignores info['mimetype'] in the attachment triple.
        # Restrict the hook to LINE conversations; never trust a context flag.
        if self.sudo().line_user_id:
            allowed = {
                'image/jpeg', 'image/png', 'image/gif', 'video/mp4',
                'audio/m4a', 'audio/x-m4a', 'audio/mp4', 'audio/mpeg', 'application/pdf',
            }
            values_list = [dict(values) for values in values_list]
            for values, extra in zip(values_list, extra_list):
                info = extra[3] or {}
                mimetype = (info.get('mimetype') or self.env['ir.attachment']._compute_mimetype(values)).lower().strip()
                # Preserve ordinary media uploads; downgrade sniffed HTML/SVG.
                if mimetype not in allowed:
                    mimetype = 'text/plain'
                values['mimetype'] = mimetype
        return super()._create_attachments_for_post(values_list, extra_list)

    def write(self, vals):
        self._line_check_protected_fields([vals])
        self._line_check_bound_fields(vals)
        return super().write(vals)

    # Bounded so this column does not grow forever on a long-lived
    # conversation; LINE redelivers shortly after the original attempt, so
    # remembering this many recent ids is far more than redelivery needs.
    _LINE_PROCESSED_IDS_LIMIT = 200

    def _line_try_claim_message(self, line_message_id):
        """Atomically check whether `line_message_id` was already processed
        for this channel, and if not, record it.

        LINE redelivers webhook events on network hiccups (and via the
        "Webhook redelivery" console toggle) using the same message.id. A
        plain read-then-write dedup check races: two concurrent deliveries
        of the same event can both read "not seen yet" before either
        writes, and both go on to create a message. Locking this channel's
        row with SELECT ... FOR UPDATE serializes concurrent calls: the
        second call blocks until the first transaction's write commits,
        then correctly observes the id as already claimed.

        Args:
            line_message_id: str, LINE's message.id for this event.

        Returns:
            bool: True if this call claimed the id (caller should process
            the message), False if it was already processed (caller
            should skip it — this is a redelivery).
        """
        self.ensure_one()
        self.env.cr.execute(
            'SELECT line_processed_message_ids FROM discuss_channel '
            'WHERE id = %s FOR UPDATE',
            (self.id,),
        )
        row = self.env.cr.fetchone()
        raw = row[0] if row else None
        processed = json.loads(raw) if raw else []
        if line_message_id in processed:
            return False
        processed.append(line_message_id)
        processed = processed[-self._LINE_PROCESSED_IDS_LIMIT:]
        self.env.cr.execute(
            'UPDATE discuss_channel SET line_processed_message_ids = %s WHERE id = %s',
            (json.dumps(processed), self.id),
        )
        return True

    # LINE: "Reply tokens must be used within one minute after receiving the
    # webhook" (Messaging API reference, Send reply message). Keep a margin.
    _LINE_REPLY_TOKEN_TTL_DEFAULT = 50
    _LINE_REPLY_TOKEN_TTL_PARAM = 'woow_odoo_livechat_line.reply_token_ttl'

    def _line_reply_token_ttl(self):
        """Seconds a stored reply token may still be used; 0 disables replies."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            self._LINE_REPLY_TOKEN_TTL_PARAM, self._LINE_REPLY_TOKEN_TTL_DEFAULT)
        try:
            return max(0, min(int(raw), 55))
        except (TypeError, ValueError):
            return self._LINE_REPLY_TOKEN_TTL_DEFAULT

    def _line_store_reply_token(self, reply_token):
        """Remember the reply token of an incoming LINE event (overwrites the
        previous one; only the newest event can still be replied to)."""
        self.ensure_one()
        if not reply_token or not isinstance(reply_token, str) or len(reply_token) > 255:
            return
        self.env.cr.execute(
            "UPDATE discuss_channel SET line_reply_token = %s, "
            "line_reply_token_at = (clock_timestamp() AT TIME ZONE 'UTC') WHERE id = %s",
            (reply_token, self.id),
        )
        self.invalidate_recordset(['line_reply_token', 'line_reply_token_at'])

    def _line_claim_reply_token(self):
        """Atomically take the stored reply token if it is still fresh.

        The token is cleared whether or not it is fresh: a reply token can be
        used once, so two Odoo messages posted at the same time must not both
        try it (the row lock serialises concurrent claims).

        Returns:
            str or None: the token to use for a free reply, or None to push.
        """
        self.ensure_one()
        ttl = self._line_reply_token_ttl()
        self.env.cr.execute(
            "WITH old AS ("
            "  SELECT id, line_reply_token AS token, "
            "         EXTRACT(EPOCH FROM (clock_timestamp() AT TIME ZONE 'UTC') - line_reply_token_at) AS age "
            "  FROM discuss_channel WHERE id = %s AND line_reply_token IS NOT NULL FOR UPDATE"
            ") UPDATE discuss_channel c SET line_reply_token = NULL, line_reply_token_at = NULL "
            "FROM old WHERE c.id = old.id RETURNING old.token, old.age",
            (self.id,),
        )
        row = self.env.cr.fetchone()
        self.invalidate_recordset(['line_reply_token', 'line_reply_token_at'])
        if not row or ttl <= 0:
            return None
        token, age = row
        if age is None or age < 0 or age > ttl:
            return None
        return token

    # Every monthly-limit notice names this product, in any language, and no
    # other notice does: it is how a recent one is recognised (also those
    # posted before 18.0.2.0.9, when the text was Chinese only).
    _LINE_MONTHLY_LIMIT_MARK = 'LINE Official Account Manager'

    def _line_notice_env(self):
        """Environment that writes the notices posted for the staff.

        A staff member who is sending gets them in their own language. A cron,
        a webhook or OdooBot has no language of its own: then the site rule
        applies, the one of woow_line_base when it has one, else
        _line_site_lang (Traditional Chinese on a zh_TW site, as before the
        source text became English).
        """
        user = self.env.user
        lang = user.lang if user._is_internal() and not user._is_superuser() else None
        if not lang:
            rule = getattr(self.env['line.api.service'], '_line_message_lang', None)
            lang = rule() if rule else self._line_site_lang()
        return self.with_context(lang=lang).env

    def _line_site_lang(self):
        """The site language, for a woow_line_base that has no rule of its own.

        The company's language unless it is English (often just the default of
        a new database), then Traditional Chinese, then whatever the company
        has. Only active languages count.
        """
        active = {code for code, _name in self.env['res.lang'].sudo().get_installed()}
        company_lang = self.env.company.sudo().partner_id.lang
        candidates = (
            company_lang if company_lang and not company_lang.startswith('en') else None,
            'zh_TW',
            company_lang,
        )
        return next((code for code in candidates if code and code in active), 'en_US')

    def _line_monthly_limit_notice(self):
        return self._line_notice_env()._(
            "This month's message quota of the LINE Official Account is used up (HTTP 429), "
            "so this push message cannot be sent. Replies sent within 1 minute after the customer "
            "writes or taps the menu are not affected (replies do not count towards the quota); "
            "other messages have to wait until the quota resets next month, or upgrade the plan "
            "in LINE Official Account Manager."
        )
    # One monthly-limit notice per conversation per this many hours, so an
    # exhausted quota does not flood the channel with identical warnings.
    _LINE_MONTHLY_LIMIT_NOTICE_HOURS = 6

    @staticmethod
    def _line_is_monthly_limit(status_code, resp_text):
        return status_code == 429 and 'monthly limit' in str(resp_text or '').lower()

    def _post_line_monthly_limit_notice(self):
        self.ensure_one()
        since = fields.Datetime.subtract(fields.Datetime.now(), hours=self._LINE_MONTHLY_LIMIT_NOTICE_HOURS)
        recent = self.env['mail.message'].sudo().search_count([
            ('model', '=', 'discuss.channel'), ('res_id', '=', self.id),
            ('date', '>=', since), ('body', 'ilike', self._LINE_MONTHLY_LIMIT_MARK),
        ])
        if not recent:
            self._post_line_delivery_failure(self._line_monthly_limit_notice())

    def _post_line_delivery_failure(self, reason):
        """Post a visible warning in the channel when a reply failed to reach LINE.

        Without this, the operator sees their message posted normally in
        Discuss and assumes it reached the customer, with no signal that it
        didn't (access token failure, blocked/unfollowed user, LINE API
        error, ...). Uses from_line_webhook=True so this system notice
        doesn't itself get treated as an operator reply and relayed back
        out to LINE (see mail_message.py's create() override).

        Args:
            reason: str, human-readable failure reason to show operators.
        """
        self.ensure_one()
        try:
            self.with_context(from_line_webhook=True).message_post(
                body=self._line_notice_env()._(
                    "⚠️ This message did not reach LINE: %(reason)s", reason=reason),
                message_type='comment',
                subtype_xmlid='mail.mt_comment',
            )
        except Exception:
            _logger.exception('LINE: Failed to post delivery-failure notice to channel %s', self.id)

    def _notify_line_user(self, message):
        """Send message to LINE user.

        Args:
            message: mail.message record.
        """
        self.ensure_one()
        if not self.line_user_id or not self.livechat_channel_id:
            return

        # sudo(): line_channel_id/line_channel_secret are restricted to
        # im_livechat.im_livechat_group_manager (see B-1). This method runs
        # for any operator replying in Discuss (typically Live Chat / User,
        # not a manager), so without sudo() here get_access_token() below
        # would always receive empty credentials and every reply would
        # silently fail to reach LINE.
        livechat_channel = self.livechat_channel_id.sudo()
        if not livechat_channel.line_enabled:
            return

        line_api = self.env['line.api.service']

        # Get access token
        access_token = line_api.get_access_token(
            channel_id=livechat_channel.line_channel_id,
            channel_secret=livechat_channel.line_channel_secret,
        )
        if not access_token:
            _logger.error('LINE: Failed to get access token for channel %s', livechat_channel.id)
            self._post_line_delivery_failure(self._line_notice_env()._(
                "The LINE access token could not be obtained. Check that the LINE Channel ID / Secret are correct."))
            return

        # Build messages
        messages = []

        # Process text content
        body = message.body or ''
        text = self._line_html_to_text(body)
        # LINE rejects a text message over 5,000 characters: send long
        # replies as several messages (pushed 5 per request below).
        for chunk in split_line_text(text):
            messages.append(line_api.build_text_message(chunk))

        # Get base URL for attachments
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')

        # mail.message attachment_ids is RPC controlled. Verify the parent
        # before generating a public download token or using sudo credentials.
        for attachment in message.attachment_ids:
            belongs_to_channel = (
                attachment.res_model == 'discuss.channel' and attachment.res_id == self.id)
            if attachment.res_model == 'mail.message':
                owner = self.env['mail.message'].sudo().browse(attachment.res_id).exists()
                belongs_to_channel = bool(owner and owner.model == 'discuss.channel'
                                          and owner.res_id == self.id)
            if not belongs_to_channel:
                _logger.warning('LINE: Skipping attachment outside conversation id=%s', attachment.id)
                continue
            mimetype = attachment.mimetype or ''

            # Ensure attachment has access_token for public URL access
            # Odoo doesn't auto-generate access_token, we need to call generate_access_token()
            if not attachment.access_token:
                attachment.sudo().generate_access_token()
                _logger.info('LINE: Generated access_token for attachment id=%s', attachment.id)

            att_token = attachment.access_token
            _logger.info('LINE: Processing attachment id=%s, mimetype=%s', attachment.id, mimetype)

            if mimetype.startswith('image/'):
                # Image message - use /web/image/ endpoint for better compatibility
                image_url = f'{base_url}/web/image/{attachment.id}?access_token={att_token}'
                image_url = self._ensure_https_url(image_url)
                if image_url:
                    _logger.info('LINE: Sending image attachment id=%s', attachment.id)
                    messages.append(line_api.build_image_message(image_url))
                else:
                    _logger.warning('LINE: Cannot send image - URL must be HTTPS')
                    # Fallback: send as text link
                    messages.append(line_api.build_text_message(
                        f'Image: {attachment.name}\n{base_url}/web/image/{attachment.id}'
                    ))

            elif mimetype.startswith('video/'):
                # Video message - needs preview image
                video_url = f'{base_url}/web/content/{attachment.id}?access_token={att_token}'
                video_url = self._ensure_https_url(video_url)
                if video_url:
                    # Use a default preview - use first frame or static image
                    preview_url = f'{base_url}/woow_odoo_livechat_line/static/img/video_preview.png'
                    preview_url = self._ensure_https_url(preview_url) or video_url
                    _logger.info('LINE: Sending video attachment id=%s', attachment.id)
                    messages.append(line_api.build_video_message(video_url, preview_url))
                else:
                    _logger.warning('LINE: Cannot send video - URL must be HTTPS')
                    messages.append(line_api.build_text_message(
                        f'Video: {attachment.name}\n{base_url}/web/content/{attachment.id}'
                    ))

            elif mimetype.startswith('audio/'):
                # Audio message - estimate duration (LINE requires it)
                audio_url = f'{base_url}/web/content/{attachment.id}?access_token={att_token}'
                audio_url = self._ensure_https_url(audio_url)
                if audio_url:
                    duration_ms = 60000  # Default 60 seconds
                    _logger.info('LINE: Sending audio attachment id=%s', attachment.id)
                    messages.append(line_api.build_audio_message(audio_url, duration_ms))
                else:
                    _logger.warning('LINE: Cannot send audio - URL must be HTTPS')
                    messages.append(line_api.build_text_message(
                        f'Audio: {attachment.name}\n{base_url}/web/content/{attachment.id}'
                    ))

            else:
                # Other files - send as Flex Message card (similar to LINE official style)
                file_url = f'{base_url}/web/content/{attachment.id}?access_token={att_token}&download=true'
                file_url = self._ensure_https_url(file_url)

                _logger.info('LINE: Sending file attachment id=%s as Flex Message card', attachment.id)
                messages.append(line_api.build_file_message(
                    attachment.name,
                    file_url,
                    attachment.file_size
                ))

        # Send messages to LINE (max 5 messages per request). The first batch
        # goes out as a free reply when the customer wrote or tapped the menu
        # within the reply token's lifetime; everything else is a push, which
        # counts toward the official account's monthly message quota.
        if messages:
            reply_token = self._line_claim_reply_token()
            can_reply = hasattr(line_api, '_reply_raw')
            for i in range(0, len(messages), 5):
                batch = messages[i:i + 5]
                if i == 0 and reply_token and can_reply:
                    replied, reply_status = line_api._reply_raw(access_token, reply_token, batch)
                    if replied:
                        _logger.info('LINE: Replied with %s messages to user %s (reply token, not counted)',
                                     len(batch), self.line_user_id)
                        continue
                    if not reply_status:
                        # No response: LINE may or may not have delivered the
                        # reply, so pushing again could show it twice.
                        _logger.error('LINE: Reply to user %s got no response', self.line_user_id)
                        self._post_line_delivery_failure(self._line_notice_env()._(
                            "The LINE API did not answer (network error); the customer may not have received it."))
                        continue
                    _logger.info('LINE: Reply token rejected (HTTP %s) for user %s, pushing instead',
                                 reply_status, self.line_user_id)
                # Call _push_message_raw() directly instead of the public
                # push_message() wrapper: same HTTP request, but it also
                # gives us the status code so the failure notice below can
                # say something more useful than "it failed".
                success, status_code, resp_text = line_api._push_message_raw(
                    access_token, self.line_user_id, batch,
                )
                if success:
                    _logger.info('LINE: Sent %s messages to user %s', len(batch), self.line_user_id)
                elif self._line_is_monthly_limit(status_code, resp_text):
                    _logger.error('LINE: Monthly message limit reached, push to user %s refused', self.line_user_id)
                    self._post_line_monthly_limit_notice()
                else:
                    _logger.error('LINE: Failed to send messages to user %s', self.line_user_id)
                    notice_env = self._line_notice_env()
                    self._post_line_delivery_failure(
                        notice_env._("The LINE API returned an error (HTTP %(status)s).", status=status_code)
                        if status_code
                        else notice_env._("The LINE API did not answer (network error).")
                    )

    def _line_html_to_text(self, body):
        """Convert a mail.message HTML body into LINE plain text.

        See tools/line_text.py: line breaks for <br> and blocks, list
        bullets/numbers, one line per table row (cells joined by "｜"),
        external link addresses kept next to their text, entities
        unescaped once.

        Args:
            body: str, HTML body from mail.message.

        Returns:
            str: plain text suitable for a LINE text message.
        """
        return html_to_line_text(body)

    def _ensure_https_url(self, url):
        """Ensure URL uses HTTPS protocol.

        LINE Messaging API requires HTTPS URLs for media content.

        Args:
            url: URL to check.

        Returns:
            str: HTTPS URL or None if conversion not possible.
        """
        if not url:
            return None
        if url.startswith('https://'):
            return url
        if url.startswith('http://'):
            # Try to convert to HTTPS
            return 'https://' + url[7:]
        return None
