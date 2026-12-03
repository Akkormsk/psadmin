"""Offline regression tests for the two documented SOAP response choices."""
import unittest
import uuid
import xml.etree.ElementTree as ET
from unittest.mock import patch
import probe_eis_manifest as p

R=str(uuid.uuid4())
O=str(uuid.uuid4())
D=uuid.uuid4().hex
REG="getDocsByOrgRegion"
PREP="getPreparedPart"
URL=f"https://int.zakupki.gov.ru/file?docRequestUid={O}&amp;compoundUid={D}"

def err(code):
    return f"<errorInfo><code>{code}</code><message>test</message></errorInfo>"

def data(x):
    return "<dataInfo>"+x+"</dataInfo>"

def resp(method,payload,ref=R,original=O):
    idx=f"<index><id>{R}</id><refId>{ref}</refId><createDateTime>2026-12-03T19:00:00Z</createDateTime><mode>PROD</mode></index>"
    orig=f"<docRequestUid>{original}</docRequestUid>" if method==PREP else ""
    return f'<s:Envelope xmlns:s="{p.SOAP}" xmlns:w="{p.WS}"><s:Body><w:{method}Response>{idx}{orig}{payload}</w:{method}Response></s:Body></s:Envelope>'.encode()

def ready(v,extra=""):
    return data(f"<isPreparationCompleted>{v}</isPreparationCompleted>"+extra)

def part(tag):
    return f"<{tag}><dsUid>{D}</dsUid><url>{URL}</url></{tag}>"

class Tests(unittest.TestCase):
    def check(self,m,payload,expected):
        info,error=p.decode_response(resp(m,payload),m,R,O)
        self.assertEqual(error,expected)
        self.assertEqual(info is None,expected is not None)

    def test_region_success(self):
        self.check(REG,data(f"<archiveUrl>{URL}</archiveUrl>"),None)

    def test_empty(self):
        for v in ("true","1"):
            self.check(REG,data(f"<noData>{v}</noData>"),None)

    def test_region_errors(self):
        for c in (0,13,27,30,32,33,34,35,37,39):
            self.check(REG,data(err(c)),str(c))

    def test_poll_errors(self):
        for c in (0,13,34,35,37,39):
            self.check(PREP,err(c),str(c))

    def test_poll_lists(self):
        for v in ("false","0","true","1"):
            for tags in ([],["preparedPartInfo"],["preparedNotDownloadPartInfo"],["preparedPartInfo","preparedNotDownloadPartInfo"]):
                self.check(PREP,ready(v,"".join(map(part,tags))),None)

    def test_bad_region(self):
        for payload in (data(""),data("<noData>false</noData>"),data("<noData>true</noData><archiveUrl>x</archiveUrl>"),data(err(0)+"<noData>true</noData>"),err(0),data("<archiveUrl/>"),data("<noData>true</noData><noData>true</noData>")):
            with self.subTest(payload=payload),self.assertRaises(p.SafeError):
                p.decode_response(resp(REG,payload),REG,R,O)

    def test_bad_poll(self):
        for payload in (data(""),ready("maybe"),ready("true")+err(39),data(err(39)),ready("true","<unknown/>"),err("bad")):
            with self.subTest(payload=payload),self.assertRaises(p.SafeError):
                p.decode_response(resp(PREP,payload),PREP,R,O)

    def test_wrong_correlation(self):
        for raw,m in ((resp(REG,data("<noData>true</noData>"),ref=O),REG),(resp(PREP,ready("true"),original=R),PREP)):
            with self.assertRaises(p.SafeError):
                p.decode_response(raw,m,R,O)

    def test_fault(self):
        raw=f'<s:Envelope xmlns:s="{p.SOAP}"><s:Body><s:Fault><faultcode>s:Server</faultcode><faultstring>internal</faultstring></s:Fault></s:Body></s:Envelope>'.encode()
        with self.assertRaisesRegex(p.SafeError,"SOAP Fault"):
            p.decode_response(raw,REG,R,O)

    def test_bad_xml(self):
        with self.assertRaises(ET.ParseError):
            p.decode_response(b"<broken>",REG,R,O)

    def test_dtd(self):
        with self.assertRaises(p.SafeError):
            p.decode_response(b"<!DOCTYPE x><x/>",REG,R,O)

    def test_manifest_pending_only(self):
        info,_=p.decode_response(resp(PREP,ready("true",part("preparedNotDownloadPartInfo"))),PREP,R,O)
        self.assertEqual(set(p.manifest_entries(info,"preparedNotDownloadPartInfo",O)),{D})
        self.assertEqual(p.manifest_entries(info,"preparedPartInfo",O),{})

    def test_manifest_wrong_uid(self):
        info,_=p.decode_response(resp(PREP,ready("true",part("preparedNotDownloadPartInfo").replace("<dsUid>"+D,"<dsUid>"+uuid.uuid4().hex))),PREP,R,O)
        with self.assertRaises(p.SafeError):
            p.manifest_entries(info,"preparedNotDownloadPartInfo",O)

if __name__=="__main__":
    unittest.main(verbosity=2)
