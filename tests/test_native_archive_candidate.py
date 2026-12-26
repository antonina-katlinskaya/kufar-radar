import base64
import gzip
import json
import copy
import unittest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from radar.archive_native_candidate import native_entry,open_packet,recover_entry,sha
from radar.raw_payload import decode_raw

class NativeArchivePacketTests(unittest.TestCase):
    def setUp(self):
        self.original='{"category":1010,"ad_parameters":[{"p":"year_built","v":2026}],"account_id":"a","data":"Минск","other":[1,null]}'
        self.envelope=json.dumps({"_radar_raw_v":1,"_radar_raw_sha256":sha(self.original.encode()),
            "_radar_raw_gzip":base64.b64encode(gzip.compress(self.original.encode(),mtime=0)).decode(),
            "category":1010,"ad_parameters":[{"p":"year_built","v":2026}],"account_id":"a"},ensure_ascii=False)
        self.entry,self.native=native_entry("ad","time",self.envelope)
        self.package={"v":2,"archive":"bir-raw-history-01","entries":[self.entry]}
        self.derive=lambda salt:bytes(range(32))
        self.ref={"v":1,"archive":"bir-raw-history-01","sha256":self.entry["sha256"]}
    def seal(self,package,ref):
        salt=b"s"*16;nonce=b"n"*12
        blob=b"BIP1"+salt+nonce+AESGCM(self.derive(salt)).encrypt(nonce,gzip.compress(json.dumps(package,ensure_ascii=False).encode()),b"bir-payload-packet-v1")
        return blob,dict(ref,packet_sha256=sha(blob))
    def test_native_and_envelope_roundtrip(self):
        blob,ref=self.seal(self.package,self.ref)
        native,envelope=recover_entry(open_packet(blob,ref,self.derive),ref,"ad")
        self.assertEqual(native,self.original)
        self.assertEqual(envelope,self.envelope)
        ptr=json.dumps({"_radar_raw_ref":ref,**self.entry["projection"]})
        self.assertEqual(decode_raw(ptr,lambda _:native),decode_raw(envelope))
    def test_legacy_packet_recovery(self):
        e={"ad_id":"ad","sha256":sha(self.envelope.encode()),"payload":self.envelope}
        pkg={"v":1,"archive":"bir-raw-history-01","entries":[e]}
        blob,ref=self.seal(pkg,dict(self.ref,sha256=e["sha256"]))
        self.assertEqual(recover_entry(open_packet(blob,ref,self.derive),ref,"ad"),(self.envelope,self.envelope))
    def test_reject_corruption_wrong_id_and_ambiguous_entries(self):
        blob,ref=self.seal(self.package,self.ref)
        with self.assertRaises(ValueError):open_packet(blob[:-1]+bytes([blob[-1]^1]),ref,self.derive)
        with self.assertRaises(ValueError):open_packet(blob,dict(ref,archive="bir-raw-history-02"),self.derive)
        with self.assertRaises(ValueError):recover_entry(self.package,ref,"other")
        with self.assertRaises(ValueError):recover_entry(dict(self.package,entries=[self.entry,self.entry]),ref,"ad")
        broken=copy.deepcopy(self.package);broken["entries"][0]["envelope_sha256"]="0"*64
        with self.assertRaises(ValueError):recover_entry(broken,ref,"ad")
        broken=copy.deepcopy(self.package);broken["entries"][0]["projection"]["category"]=2
        with self.assertRaises(ValueError):recover_entry(broken,ref,"ad")
        with self.assertRaises(ValueError):recover_entry(self.package,dict(ref,sha256="0"*64),"ad")
