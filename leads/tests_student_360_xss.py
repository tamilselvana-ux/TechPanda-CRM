from __future__ import annotations

"""
Student 360 drawer stored XSS: a lead name and an inbound WhatsApp message containing
<img src=x onerror=alert(1)> must reach the drawer as TEXT. The 360 JSON carries the raw value (data);
student-360-drawer.js escapes every value it puts into HTML (escapeHtml / textContent).
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from accounts.models import User, UserRole
from leads.models import Lead

PAYLOAD = '<img src=x onerror=alert(1)>'
DRAWER_JS = Path(settings.BASE_DIR) / 'static' / 'js' / 'student-360-drawer.js'

# Runs the real drawer script in Node with a tiny fake DOM and prints the HTML it produced.
NODE_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
const els = {};
const el = (id) => (els[id] = els[id] || { id, style: {}, innerHTML: '', textContent: '', className: '', href: '' });
const ctx = {
  console, setTimeout, parseInt, String, JSON,
  document: { getElementById: el, querySelectorAll: () => [], addEventListener: () => {} },
  window: { location: {} }, event: null,
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
ctx.renderDrawerHeader(data.student);
ctx.renderDrawerTimeline(data.timeline, 'timeline');
process.stdout.write(JSON.stringify({ html: el('drawerTimelineItems').innerHTML, name: el('drawerStudentName').textContent }));
"""


class Student360XssTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='x360_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.lead = Lead.objects.create(name=f'Evil {PAYLOAD}', phone='9840095001', source='WhatsApp')
        from chat.models import Conversation, Message
        conv = Conversation.objects.create(customer_name=PAYLOAD, phone_number='919840095001')
        Message.objects.create(conversation=conv, sender='customer', message_text=f'hello {PAYLOAD} there')
        self.client.force_login(self.admin)

    def data(self):
        resp = self.client.get(reverse('lead_360_data_drawer', args=[self.lead.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_json_carries_raw_text_not_markup_entities(self):
        data = self.data()
        self.assertEqual(data['student']['name'], f'Evil {PAYLOAD}')               # data, escaped by the client
        wa = [e for e in data['timeline'] if e['type'] == 'whatsapp']
        self.assertTrue(wa, 'WhatsApp message missing from the 360 timeline')
        self.assertIn(PAYLOAD, wa[0]['notes'])
        for item in data['timeline']:                                              # no HTML entities from the server
            for key in ('title', 'description', 'notes'):
                self.assertNotIn('&bull;', str(item.get(key, '')))

    def test_every_timeline_value_is_escaped_in_the_script(self):
        js = DRAWER_JS.read_text(encoding='utf-8')
        self.assertIn('function escapeHtml(', js)
        block = js[js.index('itemsContainer.innerHTML = filtered.map'):js.index("}).join('');")]
        for expr in re.findall(r'\$\{([^}]*)\}', block):
            expr = expr.strip()
            ok = expr.startswith('escapeHtml(') or expr in ('color', 'bg', 'audio') or expr.startswith(('item.notes ?', 'audio ?'))
            self.assertTrue(ok, f'unescaped value in drawer HTML: ${{{expr}}}')
        self.assertNotIn('${item.', block.replace('${item.notes ?', ''))
        self.assertIn('escapeHtml(err.message', js)

    @skipUnless(shutil.which('node'), 'Node.js not installed')
    def test_drawer_renders_payload_as_text(self):
        out = subprocess.run(['node', '-e', NODE_HARNESS, str(DRAWER_JS)], input=json.dumps(self.data()),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout)
        self.assertNotIn('<img', res['html'])
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;', res['html'])
        self.assertEqual(res['name'], f'Evil {PAYLOAD}')                           # textContent: shown as text

    @skipUnless(shutil.which('node'), 'Node.js not installed')
    def test_unsafe_color_and_recording_url_dropped(self):
        data = {'student': {'name': 'x', 'id': 1}, 'timeline': [{
            'type': 'call', 'title': 't', 'display_time': '', 'description': '', 'notes': 'n',
            'color': 'red;background:url(javascript:alert(1))', 'bg_color': '#fff',
            'recording_url': 'javascript:alert(1)'}]}
        out = subprocess.run(['node', '-e', NODE_HARNESS, str(DRAWER_JS)], input=json.dumps(data),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        html = json.loads(out.stdout)['html']
        self.assertNotIn('javascript:', html)
        self.assertNotIn('<audio', html)
        self.assertIn('background: #2563eb', html)
