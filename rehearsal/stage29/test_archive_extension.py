"""Test append-only archive metadata without production credentials."""
def main():
    from rehearsal.stage29.prepare_archive_input import ARCHIVE,verify_inventory_rows,row_digest,sha
    old="original-payload";new="additional-payload"
    h1=sha(old.encode());h2=sha(new.encode())
    r1={"sha256":h1,"payload_bytes":len(old.encode()),"created_at":"old-time"}
    r2={"sha256":h2,"payload_bytes":len(new.encode()),"created_at":"new-time"}
    oldset={(ARCHIVE,h1):old};allset={**oldset,(ARCHIVE,h2):new}
    stamps={(ARCHIVE,h2):{"new-time"}}
    digest=row_digest([r1])
    def verify(rows,allp=allset):
        return verify_inventory_rows(sorted(rows,key=lambda x:x["sha256"]),oldset,allp,stamps,digest)
    assert verify([r1],oldset)=={"original":1,"additional":0}
    assert verify([r1,r2])=={"original":1,"additional":1}
    for rows,p in [([r2],allset),([r1,r2],oldset),([{**r1,"created_at":"changed"},r2],allset),([r1,{**r2,"created_at":"changed"}],allset),([r1,{**r2,"payload_bytes":0}],allset),([r1,r2,r2],allset)]:
        try:verify(rows,p)
        except AssertionError:continue
        raise AssertionError("Invalid archive accepted")
    print("STAGE29_ARCHIVE_EXTENSION_TEST original_immutable=true additions_verified=true six_invalid_rejected=true")
if __name__=="__main__":main()
