import datetime as dt
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch
from qsb_capture.dashboard import Output
from qsb_capture.dashboard_sync import publish,R2,cleanup_stale_temps,list_objects
from qsb_capture.object_store import ObjectStoreError
from qsb_capture.storage import Config,MiB,StorageFull

class Remote:
 def __init__(self):self.files={};self.calls=[]
 def put_verified(self,key,raw):self.calls.append(('PUT',key));self.files[key]=raw
 def request(self,method,key):
  self.calls.append((method,key))
  if method=='DELETE':self.files.pop(key,None)
  return 204,b''

class PublicationTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
  output=Output(self.root,8*MiB,0)
  detail=output.object({'schema_version':1,'observations':[]})
  index=output.object({'schema_version':1,'instruments':[{'details':[detail]}]})
  output.commit({'schema_version':1,'days':[{'path':index}]})
  self.remote=Remote();self.now=dt.datetime(2026,10,31,tzinfo=dt.timezone.utc)
 def tearDown(self):self.temp.cleanup()
 def test_publish_objects_before_manifest_and_gc_only_after_grace(self):
  old='objects/'+'b'*64+'.json.gz';young='objects/'+'c'*64+'.json.gz'
  items=[{'key':old,'size':1,'modified':'2026-10-29T00:00:00Z'},{'key':young,'size':1,'modified':'2026-10-30T23:50:00Z'}]
  with patch('qsb_capture.dashboard_sync.list_objects',return_value=iter(items)):
   publish(self.root,self.remote,MiB,self.now)
  puts=[key for method,key in self.remote.calls if method=='PUT']
  self.assertEqual(puts[-1],'manifest.json')
  self.assertIn(('DELETE',old),self.remote.calls);self.assertNotIn(('DELETE',young),self.remote.calls)
  self.assertGreater(self.remote.calls.index(('DELETE',old)),self.remote.calls.index(('PUT','manifest.json')))
 def test_remote_cap_is_checked_before_any_upload(self):
  with patch('qsb_capture.dashboard_sync.list_objects',return_value=iter([])):
   with self.assertRaises(StorageFull):publish(self.root,self.remote,1,self.now)
  self.assertEqual(self.remote.calls,[])
 def test_unexpected_bucket_keys_are_not_deleted_or_overwritten(self):
  with patch('qsb_capture.dashboard_sync.list_objects',return_value=iter([{'key':'unrelated','size':1}])):
   with self.assertRaises(ValueError):publish(self.root,self.remote,MiB,self.now)
  self.assertEqual(self.remote.calls,[])
 def test_credentials_reject_insecure_file_and_foreign_endpoint(self):
  p=self.root/'key.json';p.write_text('{}');p.chmod(0o644)
  with self.assertRaises(ValueError):R2('https://'+'a'*32+'.r2.cloudflarestorage.com','test-bucket',p)
  with self.assertRaises(ValueError):R2('https://evil.test','test-bucket',p)
 def test_publish_parallel_uploads_before_manifest_and_aborts_on_error(self):
  output=Output(self.root/'multi',8*MiB,0)
  details=[output.object({'schema_version':1,'i':i}) for i in range(12)]
  index=output.object({'schema_version':1,'instruments':[{'details':details}]})
  output.commit({'schema_version':1,'days':[{'path':index}]})
  old=['objects/'+f'{i:064x}'+'.json.gz' for i in range(1,9)]
  items=[{'key':k,'size':1,'modified':'2026-10-29T00:00:00Z'} for k in old]
  remote=Remote()
  with patch('qsb_capture.dashboard_sync.list_objects',return_value=iter(items)):
   receipt=publish(self.root/'multi',remote,MiB,self.now,workers=4)
  self.assertEqual(receipt['uploaded'],len(details)+1)
  self.assertEqual(receipt['removed'],len(old))
  puts=[key for method,key in remote.calls if method=='PUT']
  self.assertEqual(puts[-1],'manifest.json')
  manifest_idx=remote.calls.index(('PUT','manifest.json'))
  for k in old:
   self.assertGreater(remote.calls.index(('DELETE',k)),manifest_idx)
  class FailingRemote(Remote):
   def put_verified(self,key,raw):
    if key==details[3]:raise ObjectStoreError('boom')
    super().put_verified(key,raw)
  bad=FailingRemote()
  with patch('qsb_capture.dashboard_sync.list_objects',return_value=iter(items)):
   with self.assertRaises(ObjectStoreError):publish(self.root/'multi',bad,MiB,self.now,workers=4)
  self.assertNotIn(('PUT','manifest.json'),bad.calls)
  self.assertFalse(any(m=='DELETE' for m,_ in bad.calls))
 def test_r2_keepalive_reuse_retries_and_fail_fast(self):
  store={};fail_once={'503':True,'409':True,'drop':True};connections=[0];lock=threading.Lock()
  class H(BaseHTTPRequestHandler):
   protocol_version='HTTP/1.1'
   def setup(s):
    super().setup()
    with lock:connections[0]+=1
   def do_PUT(s):
    length=int(s.headers['Content-Length']);body=s.rfile.read(length)
    with lock:
     if fail_once['503']:
      fail_once['503']=False
      s.send_response(503);s.send_header('Content-Length','0');s.end_headers();return
     if fail_once['409']:
      fail_once['409']=False
      s.send_response(409);s.send_header('Content-Length','0');s.end_headers();return
     store[s.path]=body
    s.send_response(200);s.send_header('Content-Length','0');s.end_headers()
   def do_GET(s):
    with lock:
     if s.path.endswith('manifest.json') and fail_once['drop']:
      fail_once['drop']=False
      s.close_connection=True
      return
     body=store.get(s.path)
    if s.path.endswith('f'*64+'.json.gz'):
     s.send_response(403);s.send_header('Content-Length','0');s.end_headers();return
    if body is None:
     s.send_response(404);s.send_header('Content-Length','0');s.end_headers();return
    s.send_response(200);s.send_header('Content-Length',str(len(body)));s.end_headers();s.wfile.write(body)
   def do_DELETE(s):
    with lock:store.pop(s.path,None)
    s.send_response(204);s.send_header('Content-Length','0');s.end_headers()
   def log_message(*a):pass
  server=ThreadingHTTPServer(('127.0.0.1',0),H);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
  try:
   cred=self.root/'r2.json';cred.write_text(json.dumps({'access_key_id':'id','secret_access_key':'secret'}));cred.chmod(0o400)
   ssl_once=[True]
   def factory(_h,_p,timeout):
    conn=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=timeout)
    if ssl_once[0]:
     ssl_once[0]=False
     def fail_req(*a,**kw):raise ssl.SSLEOFError('EOF occurred in violation of protocol')
     conn.request=fail_req
    return conn
   with R2('https://'+'a'*32+'.r2.cloudflarestorage.com','test-bucket',cred,retries=4,retry_backoff=0,connection_factory=factory) as r2:
    # First PUT hits SSLEOFError, then 503, then 409, then succeeds and read-back reuses connection.
    k1='objects/'+'1'*64+'.json.gz';k2='objects/'+'2'*64+'.json.gz'
    r2.put_verified(k1,b'{"ok":1}')
    before_reuse=connections[0]
    r2.put_verified(k2,b'{"ok":2}')
    r2.request('DELETE',k1)
    self.assertEqual(connections[0],before_reuse)
    # Stale pooled socket drop on GET triggers transparent reconnect and succeeds.
    r2.put_verified('manifest.json',b'{"days":[]}')
    # HTTP 403 fails fast without retrying.
    before_403=connections[0]
    with self.assertRaises(ObjectStoreError):r2.request('GET','objects/'+'f'*64+'.json.gz')
    self.assertEqual(connections[0],before_403)
  finally:server.shutdown();server.server_close();thread.join()
 def test_list_objects_retries_transient_503(self):
  xml=b'<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>false</IsTruncated><Contents><Key>p/a</Key><Size>3</Size><LastModified>2026-10-31T00:00:00Z</LastModified></Contents></ListBucketResult>'
  calls=[0]
  class FakeResp:
   def __init__(self,status,body):self.status,self._body=status,body
   def read(self,n=-1):return self._body
  class FakeConn:
   def close(self):pass
  class FakeClient:
   config=Config(s3_endpoint='https://example.test',s3_bucket='b',s3_region='auto')
   access_id='id';secret='sec'
   def _request(self,method,url,headers):
    calls[0]+=1
    if calls[0]==1:raise ssl.SSLEOFError('eof')
    if calls[0]==2:return FakeConn(),FakeResp(503,b'')
    return FakeConn(),FakeResp(200,xml)
  with patch('qsb_capture.dashboard_sync.time.sleep'):
   items=list(list_objects(FakeClient(),'p/'))
  self.assertEqual(calls[0],3);self.assertEqual(items[0]['key'],'p/a')
 def test_cleanup_stale_temps_removes_only_matching_non_symlink_dirs(self):
  root=self.root/'state';root.mkdir()
  (root/'inputs-abc123').mkdir();(root/'inputs-abc123'/'f').write_bytes(b'x')
  (root/'qsb-export-xyz_9').mkdir();(root/'qsb-export-xyz_9'/'day.sqlite3').write_bytes(b'y')
  (root/'published').mkdir();(root/'published'/'manifest.json').write_text('{}')
  (root/'sync-state.json').write_text('{}')
  (root/'inputs-file').write_text('keep')
  outside=self.root/'outside';outside.mkdir();(outside/'keep').write_text('ok')
  (root/'inputs-link').symlink_to(outside)
  self.assertEqual(cleanup_stale_temps(root),2)
  self.assertFalse((root/'inputs-abc123').exists())
  self.assertFalse((root/'qsb-export-xyz_9').exists())
  self.assertTrue((root/'published'/'manifest.json').exists())
  self.assertTrue((root/'sync-state.json').exists())
  self.assertTrue((root/'inputs-file').exists())
  self.assertTrue((root/'inputs-link').is_symlink())
  self.assertTrue((outside/'keep').exists())

if __name__=='__main__':unittest.main()
