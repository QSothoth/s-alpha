import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import wxpusher_notify as wn


class WxPusherNotifyTests(unittest.TestCase):
    FAKE_SPT = 'SPT_' + 'test' + '0000'

    def test_load_spt_prefers_env_over_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / 'wxpusher.env'
            env_file.write_text('CUSTODY_WXPUSHER_SPT=SPT_from_file\n', encoding='utf-8')
            with mock.patch.dict(os.environ, {'CUSTODY_WXPUSHER_SPT': self.FAKE_SPT}, clear=False):
                self.assertEqual(wn.load_spt(env_file), self.FAKE_SPT)

    def test_load_spt_reads_private_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / 'wxpusher.env'
            env_file.write_text(
                f'# comment\nexport CUSTODY_WXPUSHER_SPT="{self.FAKE_SPT}"\n',
                encoding='utf-8',
            )
            with mock.patch.dict(os.environ, {'CUSTODY_WXPUSHER_SPT': ''}, clear=False):
                self.assertEqual(wn.load_spt(env_file), self.FAKE_SPT)

    def test_send_wxpusher_posts_json_body(self):
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({'code': 1000, 'msg': 'ok', 'data': []}).encode('utf-8')

        def fake_urlopen(req, timeout=10):
            captured['url'] = req.full_url
            captured['method'] = req.get_method()
            captured['body'] = json.loads(req.data.decode('utf-8'))
            captured['timeout'] = timeout
            return FakeResp()

        with mock.patch('urllib.request.urlopen', side_effect=fake_urlopen):
            res = wn.send_wxpusher('title', '**hello**', content_type='markdown', spt=self.FAKE_SPT)

        self.assertEqual(res['code'], 1000)
        self.assertEqual(captured['url'], wn.SIMPLE_PUSH_URL)
        self.assertEqual(captured['method'], 'POST')
        self.assertEqual(captured['body']['summary'], 'title')
        self.assertEqual(captured['body']['content'], '**hello**')
        self.assertEqual(captured['body']['contentType'], 3)
        self.assertEqual(captured['body']['spt'], self.FAKE_SPT)

    def test_error_message_redacts_spt(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({'code': 1001, 'msg': f'bad token {self.FAKE_SPT}'}).encode('utf-8')

        fake_resp = FakeResp()
        fake_resp.FAKE_SPT = self.FAKE_SPT
        with mock.patch('urllib.request.urlopen', return_value=fake_resp):
            with self.assertRaises(RuntimeError) as ctx:
                wn.send_wxpusher('t', 'b', spt=self.FAKE_SPT)
        self.assertNotIn(self.FAKE_SPT, str(ctx.exception))
        self.assertIn('[REDACTED_SPT]', str(ctx.exception))

    def test_cli_does_not_accept_spt_flag(self):
        parser = wn.build_parser()
        option_strings = {opt for action in parser._actions for opt in action.option_strings}
        self.assertNotIn('--spt', option_strings)

    def test_cli_stdin_mode(self):
        with mock.patch.object(wn, 'send_wxpusher', return_value={'code': 1000, 'msg': '处理成功'}) as send_mock:
            buf = io.BytesIO()
            latin1_stdout = io.TextIOWrapper(buf, encoding='latin-1')
            with mock.patch('sys.stdin', io.StringIO('line1\nline2\n')):
                with mock.patch('sys.stdout', latin1_stdout):
                    rc = wn.main(['--summary', 'alert', '--stdin'])
            latin1_stdout.flush()
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue().decode('latin-1'))['msg'], '处理成功')
        send_mock.assert_called_once_with('alert', 'line1\nline2', content_type='markdown', timeout=10.0)

    def test_cli_recovers_utf8_under_latin1_locale(self):
        utf8_summary = '🟡⚡【样式测试】中文标题'
        utf8_body = '### 中文正文\n- 测试项'
        mojibake_summary = utf8_summary.encode('utf-8').decode('iso8859-1')
        stdin_wrapper = io.TextIOWrapper(io.BytesIO(utf8_body.encode('utf-8')), encoding='iso8859-1')
        with mock.patch.object(wn, 'send_wxpusher', return_value={'code': 1000, 'msg': 'ok'}) as send_mock:
            with mock.patch('sys.getfilesystemencoding', return_value='iso8859-1'):
                with mock.patch('os.fsencode', side_effect=lambda s: s.encode('iso8859-1')):
                    with mock.patch('sys.stdin', stdin_wrapper):
                        with mock.patch('sys.stdout', new_callable=io.StringIO):
                            rc = wn.main(['--summary', mojibake_summary, '--stdin'])
        self.assertEqual(rc, 0)
        send_mock.assert_called_once_with(utf8_summary, utf8_body, content_type='markdown', timeout=10.0)


if __name__ == '__main__':
    unittest.main()
