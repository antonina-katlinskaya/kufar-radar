"""Lossless, schema-ordered bound values for the two Kufar replay tables."""
import math,struct

def encode(cols,row):
    if set(cols)!=set(row) or len(cols)!=len(row):raise ValueError("Replay columns differ")
    out=bytearray(struct.pack(">Q",len(cols)))
    for key in cols:
        value=row[key]
        if value is None:out+=b"n"
        elif type(value) is int:out+=b"i"+struct.pack(">q",value)
        elif type(value) is float and math.isfinite(value):out+=b"f"+struct.pack(">d",value)
        elif type(value) is str:
            body=value.encode("utf8")
            out+=b"s"+len(body).to_bytes(3,"big")+body
        else:raise ValueError("Unsupported replay field")
    return bytes(out)

def decode(cols,packet):
    from io import BytesIO
    stream=BytesIO(packet)
    def read(n):
        data=stream.read(n)
        if len(data)!=n:raise ValueError("Incomplete replay packet")
        return data
    if int.from_bytes(read(8),"big")!=len(cols):raise ValueError("Wrong field count")
    row={}
    for key in cols:
        tag=read(1)
        if tag==b"n":value=None
        elif tag in (b"i",b"f"):value=struct.unpack(">q" if tag==b"i" else ">d",read(8))[0]
        elif tag==b"s":value=read(int.from_bytes(read(3),"big")).decode("utf8")
        else:raise ValueError("Unknown replay field")
        row[key]=value
    if stream.read() or encode(cols,row)!=packet:raise ValueError("Replay packet drift")
    return row

def materialize(meta,part):
    result={"seq":part["seq"]}
    size=0
    for kind,cols in (("rows",meta["cols"]),("deleted",meta["pk"])):
        result[kind]=[]
        for row in part[kind]:
            packet=encode(cols,row)
            restored=decode(cols,packet)
            if restored!=row:raise ValueError("Replay differs")
            size+=len(packet)
            result[kind].append(restored)
    return result,size

def sql_size(cols,alias):
    fields=[]
    for key in cols:
        name=alias+'."'+key+'"'
        fields.append(f"CASE typeof({name}) WHEN 'text' THEN length(CAST({name} AS BLOB))+4 WHEN 'null' THEN 1 WHEN 'integer' THEN 9 WHEN 'real' THEN 9 ELSE RAISE(ABORT,'unsupported return column') END")
    return "(8+"+"+".join(fields)+")"
