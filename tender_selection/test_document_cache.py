import io
import zipfile
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from docx import Document

from . import documents, services
from .models import DocumentPreview, Tender, TenderDocument

CONTRACT_URL = "https://zakupki.gov.ru/contract"
SPEC_URL = "https://zakupki.gov.ru/spec"
PRICE_URL = "https://zakupki.gov.ru/price"


def _notification(prefix=""):
    def attachment(url, name, kind):
        return {"url": f"{url}{prefix}", "fileName": name, "docKindInfo": {"name": kind}}

    return {"source": {"attachmentsInfo": {"attachmentInfo": [
        attachment(PRICE_URL, "Обоснование НМЦК.xlsx", "Обоснование начальной цены"),
        attachment(CONTRACT_URL, "Проект контракта.docx", "Проект контракта"),
        attachment(SPEC_URL, "Описание объекта закупки.docx", "Описание объекта закупки"),
    ]}}}


def _sufficient():
    return {"data": {"risk_facts": {"documents_sufficient": "true", "execution_days": 90}, "legal_risks": "по контракту"}}


def _odt_container():
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        archive.writestr('mimetype', 'application/vnd.oasis.opendocument.text')
        archive.writestr('content.xml', '<office:document-content/>')
    return data.getvalue()


class DocumentHtmlTests(TestCase):
    def setUp(self):
        self.tender = Tender.objects.create(purchase_number="1")

    def test_cached_preview_is_used_without_going_to_eis(self):
        DocumentPreview.objects.create(url=CONTRACT_URL, filename="Проект контракта.docx", html="<p>Пени 1/300</p>")
        with patch.object(services, "_fetch_doc_bytes") as fetch:
            html = services.document_html(self.tender, CONTRACT_URL, "Проект контракта.docx")

        fetch.assert_not_called()
        self.assertEqual(html, "<p>Пени 1/300</p>")

    def test_fetched_document_is_cached_for_next_time(self):
        with patch.object(services, "_fetch_doc_bytes", return_value=b"raw"), \
                patch.object(services, "extract_preview", return_value={"kind": "docx", "html": "<p>текст</p>"}):
            html = services.document_html(self.tender, CONTRACT_URL, "Проект контракта.docx")

        self.assertEqual(html, "<p>текст</p>")
        self.assertEqual(DocumentPreview.objects.get(url=CONTRACT_URL).html, "<p>текст</p>")


class TenderDocumentExecutorTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("document-admin", "document@example.test", "password")
        self.tender = Tender.objects.create(purchase_number="executor-1", notification_raw=_notification())

    def test_manual_upload_uses_shared_tender_document_executor(self):
        with patch.object(services, "extract_preview", return_value={"kind": "docx", "html": "<p>из файла</p>"}):
            result = services.upload_tender_document_preview(self.admin, self.tender.pk, 1, b"raw")

        self.assertEqual(result["name"], "Проект контракта.docx")
        self.assertEqual(result["html"], "<p>из файла</p>")
        self.assertEqual(DocumentPreview.objects.get(url=CONTRACT_URL).html, "<p>из файла</p>")

    def test_remote_preview_uses_shared_tender_document_executor(self):
        with patch.object(services, "_fetch_doc_bytes", return_value=b"raw"), \
                patch.object(services, "extract_preview", return_value={"kind": "docx", "html": "<p>из ЕИС</p>"}):
            result = services.preview_tender_document(self.admin, self.tender.pk, 1)

        self.assertEqual(result["name"], "Проект контракта.docx")
        self.assertEqual(result["html"], "<p>из ЕИС</p>")

    def test_document_screen_upload_uses_the_same_executor(self):
        self.client.force_login(self.admin)
        with patch.object(services, "extract_preview", return_value={"kind": "docx", "html": "<p>из экрана</p>"}):
            response = self.client.post(
                reverse("tender_selection:doc_upload", args=[self.tender.pk, 1]),
                {"file": SimpleUploadedFile("contract.docx", b"raw")},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["html"], "<p>из экрана</p>")

    def test_stale_zip_preview_is_reparsed(self):
        DocumentPreview.objects.create(url=CONTRACT_URL, filename="Проект контракта.doc.zip", kind="zip", html="<p>Архив</p>")
        with patch.object(services, "_fetch_doc_bytes", return_value=b"raw"), \
                patch.object(services, "extract_preview", return_value={"kind": "pdf", "html": "<p>контракт</p>"}):
            html = services.document_html(self.tender, CONTRACT_URL, "Проект контракта.doc.zip")

        self.assertEqual(html, "<p>контракт</p>")
        self.assertEqual(TenderDocument.objects.get(tender=self.tender, is_current=True).preview.kind, "pdf")
        self.assertTrue(DocumentPreview.objects.filter(url=CONTRACT_URL, kind='zip').exists())


class ArchivePreviewTests(TestCase):
    def test_zip_with_doc_and_pdf_copies_uses_pdf(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("Контракт.doc", b"old doc")
            zf.writestr("Контракт.doc.pdf", b"%PDF")

        with patch.object(documents, "_pdf_html", return_value="<p>контракт</p>"):
            result = documents.extract_preview(archive.getvalue(), "Контракт.doc.zip")

        self.assertEqual(result, {"kind": "pdf", "html": "<p>контракт</p>"})


class RiskAssessmentDocumentsTests(TestCase):
    def test_shared_evidence_is_used_regardless_of_filename_and_reused(self):
        from types import SimpleNamespace
        from tenders.models import TenderComputeJob
        from .risk_assessment import refresh_risk_from_conditions
        tender = Tender.objects.create(purchase_number="risk-1", review=Tender.INTERESTING, notification_raw=_notification())
        job = TenderComputeJob.objects.create(tender=tender, version="v2-intake", status="running",
            diagnostics={"source_reading": {"complete": True}})
        excerpt = {"id": "1", "document": "Приложение №3.zip", "section": "п. 5", "quote": "Поставка в течение 5 календарных дней"}
        rows = [{"facts": {"execution_days": 5}, "basis": {"execution_days": ["1"]}}]
        enricher = SimpleNamespace(_use_context=lambda *args: None, ask_stage=lambda *args, **kwargs: (rows, {"state": "pending_validation", "cost_rub": "0"}))
        with patch("tender_selection.risk_assessment.condition_excerpts", return_value=[excerpt]), \
                patch.object(services, "documents_html") as fetch, \
                patch.object(enricher, "ask_stage", wraps=enricher.ask_stage) as assess:
            refresh_risk_from_conditions(job, enricher.ask_stage)
            refresh_risk_from_conditions(job, enricher.ask_stage)
        fetch.assert_not_called()
        assess.assert_called_once()
        tender.refresh_from_db()
        self.assertEqual(tender.risk_assessment["risk_facts"]["execution_days"], 5)
        self.assertEqual(tender.risk_assessment_docs, ["Приложение №3.zip"])

    def test_structured_first_pass_needs_no_second_model_call(self):
        from types import SimpleNamespace
        from tenders.models import TenderComputeJob
        from .risk_assessment import refresh_risk_from_conditions, normalize_inline_risk
        tender = Tender.objects.create(purchase_number="risk-inline", notification_raw=_notification())
        job = TenderComputeJob.objects.create(tender=tender, version="v2-intake", status="running",
            diagnostics={"source_reading": {"complete": True}})
        excerpt = {"id": "1", "document": "Любое вложение.pdf", "section": "п. 5", "quote": "Срок исполнения 5 календарных дней."}
        inline = normalize_inline_risk({"scope": "global", "purposes": ["conditions"],
            "risk_values": {"execution_days": {"value": 5, "quote": "5 календарных дней"}}}, {"text": excerpt["quote"]})
        excerpt["risk_values"] = inline["risk_values"]
        with patch("tender_selection.risk_assessment.condition_excerpts", return_value=[excerpt]), \
                patch.object(services, "documents_html") as fetch:
            refresh_risk_from_conditions(job)
        fetch.assert_not_called()
        tender.refresh_from_db()
        self.assertEqual(tender.risk_assessment["risk_facts"]["execution_days"], 5)
        self.assertTrue(job.diagnostics["stages"]["risk"]["first_pass"])

    def test_bad_fact_does_not_erase_valid_facts_and_numeric_reference_is_exact(self):
        from types import SimpleNamespace
        from tenders.models import TenderComputeJob
        from .risk_assessment import refresh_risk_from_conditions
        tender = Tender.objects.create(purchase_number="risk-partial", notification_raw=_notification())
        job = TenderComputeJob.objects.create(tender=tender, diagnostics={"source_reading": {"complete": True}})
        excerpts = [{"id": "1", "document": "Контракт", "section": "5", "quote": "Срок — 5 календарных дней."},
                    {"id": "2", "document": "Контракт", "section": "6", "quote": "Поставка по заявкам."}]
        reply = [{"facts": {"execution_days": 5, "delivery_mode": "requests_open_ended", "samples": "required"},
                  "basis": {"execution_days": [1], "delivery_mode": ["2"], "samples": ["99"]}}]
        enricher = SimpleNamespace(_use_context=lambda *args: None, ask_stage=lambda *args, **kwargs: (reply, {"cost_rub": "0"}))
        with patch("tender_selection.risk_assessment.condition_excerpts", return_value=excerpts):
            refresh_risk_from_conditions(job, enricher.ask_stage)
        tender.refresh_from_db()
        facts = tender.risk_assessment["risk_facts"]
        self.assertEqual(facts["execution_days"], 5)
        self.assertEqual(facts["delivery_mode"], "requests_open_ended")
        self.assertNotIn("samples", facts)
        self.assertFalse(facts["documents_sufficient"])
        self.assertEqual(tender.risk_assessment["risk_level"], "high")
        self.assertEqual(job.diagnostics["stages"]["risk"]["state"], "partial")
        self.assertEqual([row["field"] for row in tender.risk_assessment["risk_unresolved"]], ["samples"])

    def test_missing_semantics_without_interpreter_remain_unverified(self):
        from tenders.models import TenderComputeJob
        from .risk_assessment import refresh_risk_from_conditions
        tender = Tender.objects.create(purchase_number="risk-no-interpreter", notification_raw=_notification())
        tender.conditions = {"conditions": [{"document": {"name": "Контракт"},
            "section": "5", "facts": [{"quote": "Срок исполнения — 5 календарных дней."}]}]}
        tender.save(update_fields=["conditions"])
        job = TenderComputeJob.objects.create(tender=tender, diagnostics={"source_reading": {"complete": True}})
        with patch.object(services, "documents_html", side_effect=AssertionError("Unexpected document read")), \
                patch("tenders.services._ai_gateway_json", side_effect=AssertionError("Unexpected model call")):
            refresh_risk_from_conditions(job)
        tender.refresh_from_db()
        facts = tender.risk_assessment["risk_facts"]
        self.assertFalse(facts["documents_sufficient"])
        self.assertNotEqual(facts.get("samples"), "none")
        self.assertEqual(job.diagnostics["stages"]["risk"]["state"], "partial")

    def test_inline_bad_quote_does_not_erase_valid_deadline(self):
        from .risk_assessment import normalize_inline_risk
        row = normalize_inline_risk({"scope": "global", "purposes": ["conditions"], "risk_values": {
            "execution_days": {"value": 5, "quote": "5 календарных дней"},
            "samples": {"value": "required", "quote": "выдуманная цитата"}}},
            {"text": "Срок исполнения — 5 календарных дней."})
        self.assertEqual(row["risk_values"]["execution_days"]["value"], 5)
        self.assertNotIn("samples", row["risk_values"])
        self.assertEqual(row["risk_unresolved_fields"], ["samples"])

    def test_unreadable_conditions_keep_saved_assessment(self):
        from types import SimpleNamespace
        from tenders.models import TenderComputeJob
        from .risk_assessment import refresh_risk_from_conditions
        tender = Tender.objects.create(purchase_number="risk-2", notification_raw=_notification(),
            risk_assessment={"risk_facts": {"documents_sufficient": True, "execution_days": 90}})
        job = TenderComputeJob.objects.create(tender=tender, version="v2-intake", status="running",
            diagnostics={"source_reading": {"complete": False}})
        refresh_risk_from_conditions(job)
        tender.refresh_from_db()
        self.assertEqual(tender.risk_assessment["risk_facts"]["execution_days"], 90)
        self.assertTrue(tender.risk_error)


class PrefetchDocumentsTests(TestCase):
    def _tender(self, number, *, closes_in, prefix):
        return Tender.objects.create(
            purchase_number=number, notification_raw=_notification(prefix),
            collecting_finished_at=timezone.now() + closes_in,
        )

    def test_prefetches_all_files_of_open_tenders_nearest_deadline_first(self):
        self._tender("later", closes_in=timedelta(days=5), prefix="?later")
        self._tender("sooner", closes_in=timedelta(days=1), prefix="?sooner")
        self._tender("closed", closes_in=-timedelta(days=1), prefix="?closed")

        with patch.object(services, "document_html", return_value="<p>ok</p>") as read:
            attempted, succeeded = services.retry_pending_documents(limit=3, pause=0)

        fetched = [call.args[1] for call in read.call_args_list]
        self.assertEqual((attempted, succeeded), (3, 3))
        self.assertEqual(fetched, [f"{PRICE_URL}?sooner", f"{CONTRACT_URL}?sooner", f"{SPEC_URL}?sooner"])

    def test_already_cached_documents_are_skipped(self):
        self._tender("sooner", closes_in=timedelta(days=1), prefix="")
        DocumentPreview.objects.create(url=CONTRACT_URL, html="<p>готово</p>")

        with patch.object(services, "document_html", return_value="<p>ok</p>") as read:
            services.retry_pending_documents(limit=5, pause=0)

        self.assertEqual([call.args[1] for call in read.call_args_list], [PRICE_URL, SPEC_URL])


class UnreadableDocumentTests(TestCase):
    def test_unreadable_download_is_not_fetched_again(self):
        tender = Tender.objects.create(
            purchase_number="1", notification_raw=_notification(), collecting_finished_at=timezone.now() + timedelta(days=1),
        )
        DocumentPreview.objects.create(url=CONTRACT_URL, kind="rar", error="Формат не поддерживается для предпросмотра.")

        with patch.object(services, "_fetch_doc_bytes") as fetch:
            self.assertEqual(services.document_html(tender, CONTRACT_URL, "Проект контракта.rar"), "")
        fetch.assert_not_called()
        with patch.object(services, "document_html", return_value="<p>ok</p>") as read:
            services.retry_pending_documents(limit=5, pause=0)
        self.assertEqual([call.args[1] for call in read.call_args_list], [PRICE_URL, SPEC_URL])

class TenderOfficePreviewTests(TenderDocumentExecutorTests):
    def test_pdf_preview_returns_inline_pdf_without_model_calls(self):
        self.client.force_login(self.admin)
        with patch.object(services, "tender_document_pdf", return_value=b"%PDF-test") as render:
            response = self.client.get(
                reverse("tender_selection:doc_preview", args=[self.tender.pk, 1]), {"format": "pdf"},
            )
        render.assert_called_once_with(self.admin, self.tender.pk, 1)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(response.content, b"%PDF-test")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")

    def test_anonymous_user_cannot_render_document(self):
        with patch.object(services, "tender_document_pdf") as render:
            response = self.client.get(
                reverse("tender_selection:doc_preview", args=[self.tender.pk, 1]), {"format": "pdf"},
            )
        self.assertEqual(response.status_code, 302)
        render.assert_not_called()


class ZipNavigationTests(TestCase):
    setUp = TenderDocumentExecutorTests.setUp

    def _archive(self, files):
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        return result.getvalue()

    def test_single_file_archive_can_be_browsed_without_unwrapping(self):
        data = self._archive({"Документы/ТЗ.docx": b"docx"})
        result = documents.extract_preview(data, "documents.zip", browse_archive=True)
        self.assertEqual(result["kind"], "zip")
        self.assertEqual(result["zip_entries"], ["Документы/ТЗ.docx"])

    def test_cached_archive_listing_does_not_lose_buttons(self):
        DocumentPreview.objects.create(url=CONTRACT_URL, kind="zip", html="<p>old</p>")
        self.tender.notification_raw["source"]["attachmentsInfo"]["attachmentInfo"][1]["fileName"] = "documents.zip"
        self.tender.save(update_fields=["notification_raw"])
        data = self._archive({"one.pdf": b"%PDF", "two.xlsx": b"xlsx"})
        with patch.object(services, "_fetch_doc_bytes", return_value=data):
            result = services.preview_tender_document(self.admin, self.tender.pk, 1, browse_archive=True)
        self.assertEqual(result["zip_entries"], ["one.pdf", "two.xlsx"])
        self.assertEqual(DocumentPreview.objects.get(url=CONTRACT_URL).html, "<p>old</p>")

    def test_pdf_inside_nested_archive(self):
        self.client.force_login(self.admin)
        data = self._archive({"внутри.zip": self._archive({"папка/документ.pdf": b"%PDF-content"})})
        with patch("tender_selection.views._fetch_doc_bytes", return_value=data):
            response = self.client.get(reverse("tender_selection:doc_zip_entry", args=[self.tender.pk, 1, "папка/документ.pdf"]), {"parent": "внутри.zip", "format": "pdf"})
        self.assertEqual(response.content, b"%PDF-content")
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")

    def test_office_file_inside_archive_uses_pdf_converter(self):
        self.client.force_login(self.admin)
        data = self._archive({"ТЗ.docx": b"office"})
        with patch("tender_selection.views._fetch_doc_bytes", return_value=data), \
                patch("tender_selection.office.convert_office", return_value=b"%PDF-converted") as convert:
            response = self.client.get(reverse("tender_selection:doc_zip_entry", args=[self.tender.pk, 1, "ТЗ.docx"]), {"format": "pdf"})
        convert.assert_called_once_with(b"office", "ТЗ.docx", "pdf")
        self.assertEqual(response.content, b"%PDF-converted")

    def test_missing_entry_returns_explicit_error(self):
        self.client.force_login(self.admin)
        with patch("tender_selection.views._fetch_doc_bytes", return_value=self._archive({"one.pdf": b"%PDF"})):
            response = self.client.get(reverse("tender_selection:doc_zip_entry", args=[self.tender.pk, 1, "missing.pdf"]))
        self.assertIn("не найден", response.json()["error"])

    def test_oversized_archive_entry_is_rejected(self):
        with patch.object(documents, "MAX_BYTES", 2):
            with self.assertRaises(documents.DocumentError):
                documents.extract_zip_entry(self._archive({"large.txt": b"123"}), "large.txt")


class ImageAttachmentTests(TestCase):
    def test_archived_images_become_visual_evidence(self):
        from PIL import Image
        image = io.BytesIO()
        Image.new('RGB', (120, 60), 'white').save(image, format='JPEG')
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('sample.jpg', image.getvalue())
        result = documents.extract_preview(archive.getvalue(), 'samples.zip', read_archive=True)
        self.assertFalse(result['error'])
        self.assertIn('data:image/jpeg;base64,', result['html'])
        self.assertIn('sample.jpg', result['html'])
        self.assertFalse(services._preview_needs_upgrade(result['kind'], result['html']))
        self.assertTrue(services._preview_needs_upgrade('zip-content', '<section data-document-archive-version="2"></section>'))

    def test_all_tiff_pages_are_preserved(self):
        from PIL import Image
        data = io.BytesIO()
        Image.new('RGB', (20, 20)).save(data, format='TIFF', save_all=True, append_images=[Image.new('RGB', (20, 20))])
        result = documents.extract_preview(data.getvalue(), 'scan.tiff')
        self.assertNotIn('error', result)
        self.assertEqual(result['html'].count('data:image/jpeg;base64,'), 2)


class OpenDocumentPreviewTests(TestCase):
    def test_eis_odt_zip_name_is_read_as_odt_package(self):
        with patch("tender_selection.office.convert_office", return_value=b"docx"), \
                patch.object(documents, "_docx_html", return_value="<p>Требования</p>"):
            result = documents.extract_preview(
                _odt_container(), "Описание объекта закупки.odt.zip", read_archive=True,
            )

        self.assertEqual(result, {"kind": "odt", "html": "<p>Требования</p>"})

    def test_odt_uses_office_conversion_instead_of_archive_reader(self):
        document = Document()
        document.add_heading('Техническое задание', level=1)
        document.add_table(rows=2, cols=2).cell(1, 1).text = '100 мм'
        converted = io.BytesIO()
        document.save(converted)
        odt = _odt_container()
        with patch('tender_selection.office.convert_office', return_value=converted.getvalue()) as convert:
            result = documents.extract_preview(odt, 'Приложение к ООЗ.odt', read_archive=True)
        convert.assert_called_once_with(odt, 'Приложение к ООЗ.odt', 'docx')
        self.assertEqual(result['kind'], 'odt')
        self.assertIn('Техническое задание', result['html'])
        self.assertIn('100 мм', result['html'])
        self.assertNotIn('content.xml', result['html'])

    def test_odt_conversion_error_is_explicit(self):
        with patch('tender_selection.office.convert_office', side_effect=documents.DocumentError('conversion failed')):
            result = documents.extract_preview(_odt_container(), 'spec.odt', read_archive=True)
        self.assertEqual(result['kind'], 'odt')
        self.assertIn('conversion failed', result['error'])
