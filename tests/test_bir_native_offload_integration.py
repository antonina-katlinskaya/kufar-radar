"""Integration contracts for default v1 and explicit v2 offloader paths."""
import base64,gzip,hashlib,importlib.util,json,os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from radar.raw_payload import decode_raw

def load():
    path=Path(__file__).resolve().parents[1]/".github/scripts/bir_cold_offload.py"
    spec=importlib.util.spec_from_file_location("isolated_offload_integration",path)
    mod=importlib.util.module_from_spec(spec)
    with patch.dict(os.environ,{"CF_D1_API_TOKEN":"dummy-local-only-token-123456","CF_ACCOUNT_ID":"local-only","GITHUB_REPOSITORY":"antonina-katlinskaya/kufar-radar","BIR_COMPACT_OFFLOAD":"1","BIR_NATIVE_OFFLOAD":"0"}):
        spec.loader.exec_module(mod)
    mod.derive=lambda salt:bytes(range(32))
    return mod

class OffloadIntegrationTests(TestCase):
    def setUp(self):
        self.mod=load()
        original=json.dumps({"category":1010,"ad_parameters":[{"p":"year_built","v":2024}],"account_id":"42","description":"x"*8000},ensure_ascii=False)
        # Use incompressible-ish deterministic material so both pointer formats shrink.
        original=original.replace("x"*8000,"".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(120)))
        self.raw=original
        self.env=json.dumps({"_radar_raw_v":1,"_radar_raw_sha256":hashlib.sha256(original.encode()).hexdigest(),"_radar_raw_gzip":base64.b64encode(gzip.compress(original.encode(),mtime=0)).decode(),"category":1010,"ad_parameters":[{"p":"year_built","v":2024}],"account_id":"42"})
        self.row={"ad_id":"a","observed_at":"t","raw_json":self.env,"present":0}
    def verify_roundtrip(self,native):
        m=self.mod
        entries,by_hash=m.prepare_entries([self.row],native)
        expected=self.raw if native else self.env
        self.assertEqual(list(by_hash.values()),[expected])
        package={"v":2 if native else 1,"archive":"bir-raw-history-01","entries":entries}
        blob=m.packet_bytes(package);digest=m.sha(blob)
        files={}
        def gh(*args):
            if args[1]=="upload":
                files[Path(args[3]).name]=Path(args[3]).read_bytes()
            elif args[1]=="download":
                name=args[args.index("-p")+1]
                (Path(args[args.index("-D")+1])/name).write_bytes(files[name])
            else:raise AssertionError("unexpected GitHub command")
        with patch.object(m,"gh",side_effect=gh):
            self.assertEqual(m.upload_and_verify_packet("tag","packet.enc",blob,package,by_hash),digest)
        pointer=m.pointer_for(entries[0],"bir-raw-history-01","tag","packet.enc",digest)
        self.assertEqual(decode_raw(pointer,lambda x:by_hash[x]),json.loads(self.raw))
        broken=blob[:-1]+bytes([blob[-1]^1])
        with self.assertRaises(ValueError):m.verify_packet_copy(broken,package,by_hash,digest)
    def test_default_format_retained(self):
        self.assertFalse(self.mod.NATIVE)
        self.verify_roundtrip(False)
    def test_native_format(self):self.verify_roundtrip(True)
    def test_native_requires_explicit_small_pilot(self):
        m=self.mod;m.NATIVE=True
        for env in ({"OFFLOAD_LIMIT":"201","BIR_NATIVE_CONFIRM":"pilot-201"},{"OFFLOAD_LIMIT":"200","BIR_NATIVE_CONFIRM":"pilot-50"},{"OFFLOAD_LIMIT":"50","BIR_NATIVE_CONFIRM":""}):
            with patch.dict(os.environ,env),patch.object(m,"api",side_effect=AssertionError("network")):
                with self.assertRaisesRegex(RuntimeError,"explicitly confirmed"):m.main()
