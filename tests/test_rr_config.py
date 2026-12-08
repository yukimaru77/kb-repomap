import argparse, json, os, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
import kb_api, kb_decrypt

class RRConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.config=self.root/'rr.json'; self.key=self.root/'client.key'; self.key.write_text('test-key\n')
    def write_config(self, **extra):
        self.config.write_text(json.dumps({'base_url':'https://rr.invalid/v1','key_file':'client.key',**extra}))
        return {'KB_RR_CONFIG':str(self.config)}
    def test_json_and_explicit_fields(self):
        self.assertEqual(kb_api.rr_configuration(self.write_config()),('https://rr.invalid/v1','test-key'))
        self.assertEqual(kb_api.rr_configuration({'KB_RR_BASE_URL':'http://127.0.0.1:18473/_pool/rr','KB_RR_KEY_FILE':str(self.key)})[0],'http://127.0.0.1:18473/_pool/rr')
    def test_missing_config_and_invalid_shape_fail(self):
        with self.assertRaises(ValueError): kb_api.rr_configuration({})
        for payload in ([], {'base_url':1}, {'key_file':[]}, {'private_http':'false'}):
            self.config.write_text(json.dumps(payload))
            with self.assertRaises(ValueError): kb_api.rr_configuration({'KB_RR_CONFIG':str(self.config)})
    def test_private_http_validation(self):
        env=self.write_config(base_url='http://private.invalid:18473/rr',private_http=True)
        self.assertEqual(kb_api.rr_configuration(env)[0],'http://private.invalid:18473/rr')
        with self.assertRaisesRegex(ValueError,'remote HTTP'): kb_api.rr_configuration({**env,'KB_RR_PRIVATE_HTTP':'0'})
    def test_decrypt_namespace_uses_current_names(self):
        self.write_config(); args=argparse.Namespace(rr_config=str(self.config),rr_base_url=None,rr_key_file=None,rr_private_http=False)
        with mock.patch.dict(os.environ,{},clear=True):
            kb_decrypt.apply_rr({},args); self.assertEqual(kb_api.rr_configuration()[0],'https://rr.invalid/v1')

class AccountCountTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); (self.root/'admin.key').write_text('admin-key\n')
        self.accounts=[]; self.authorizations=[]
        test=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self):
                test.authorizations.append(self.headers.get('Authorization'))
                data=json.dumps(test.accounts).encode()
                self.send_response(200); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler); thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        self.addCleanup(thread.join,5); self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        self.config=self.root/'rr.json'
        self.config.write_text(json.dumps({'base_url':'https://rr.invalid/v1','key_file':'client.key',
            'status_url':f'http://127.0.0.1:{server.server_port}/_pool/status','status_key_file':'admin.key'}))
        self.env={'KB_RR_CONFIG':str(self.config)}
    def test_counts_only_enabled_accounts_the_endpoint_allows(self):
        self.accounts=[{'disabled':False,'quota':{'allowed':True}},{'disabled':True,'quota':{'allowed':True}},
                       {'disabled':False,'quota':{'allowed':False}},{'disabled':False}]

        count=kb_api.rr_account_count(self.env)

        self.assertEqual(count,2)
        self.assertEqual(self.authorizations,['Bearer admin-key'])
    def test_no_usable_account_fails(self):
        self.accounts=[{'disabled':True}]

        with self.assertRaisesRegex(ValueError,'no usable account'): kb_api.rr_account_count(self.env)
    def test_status_settings_are_required(self):
        self.config.write_text(json.dumps({'base_url':'https://rr.invalid/v1','key_file':'client.key'}))

        with self.assertRaisesRegex(ValueError,'status_url and status_key_file'): kb_api.rr_account_count(self.env)

if __name__=='__main__': unittest.main()
