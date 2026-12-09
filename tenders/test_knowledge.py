import json
import os
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from .models import ProcessDefinition, ProductionTrainingExample, ProductionType, TenderKnowledgeSource
from .knowledge import export_knowledge_bundle, import_knowledge_bundle


class KnowledgeBundleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="admin", password="password")
        self.production_type = ProductionType.objects.create(code="textile_test", name="Текстиль")
        self.example = ProductionTrainingExample.objects.create(
            production_type=self.production_type,
            position_name="Жилет сигнальный",
            requirements={"requirements": [{"label": "Цвет", "value": "оранжевый"}]},
            features=["светоотражающие полосы"],
            routes=[{"name": "Закупка готового изделия"}],
            note="Подтверждено администратором",
            created_by=self.user,
        )
        self.source = TenderKnowledgeSource.objects.create(
            title="Жилеты поставщика",
            supplier_name="Поставщик",
            source_type="catalog",
            url="https://supplier.example/vests",
            content_summary="Сигнальные жилеты",
            structured_data={"scope": "position"},
            created_by=self.user,
        )

    def test_export_and_import_are_portable_and_idempotent(self):
        path = Path(os.getcwd()) / ".test-assistant-knowledge.json"
        try:
            call_command("export_assistant_knowledge", path)
            payload = json.loads(path.read_text(encoding="utf-8"))

            self.assertEqual(payload["schema_version"], 2)
            self.assertEqual(payload["training_examples"][0]["knowledge_id"], str(self.example.knowledge_id))
            self.assertNotIn("embedding", payload["training_examples"][0])

            ProductionTrainingExample.objects.all().delete()
            TenderKnowledgeSource.objects.all().delete()
            call_command("import_assistant_knowledge", path)
            call_command("import_assistant_knowledge", path, user="admin")
        finally:
            path.unlink(missing_ok=True)

        imported = ProductionTrainingExample.objects.get()
        self.assertEqual(imported.knowledge_id, self.example.knowledge_id)
        self.assertEqual(imported.routes[0]["name"], "Закупка готового изделия")
        self.assertEqual(TenderKnowledgeSource.objects.get().knowledge_id, self.source.knowledge_id)

    def test_export_import_can_carry_embeddings(self):
        self.example.embedding = [0.1, 0.2]
        self.example.embedding_model = "test-embedding"
        self.example.save(update_fields=["embedding", "embedding_model"])

        payload = export_knowledge_bundle(include_embeddings=True)
        self.assertEqual(payload["training_examples"][0]["embedding"], [0.1, 0.2])

        import_knowledge_bundle(payload, self.user)
        self.example.refresh_from_db()
        self.assertEqual(self.example.embedding_model, "test-embedding")


    def test_import_renames_stage_by_portable_id_and_never_replaces_knowledge_ids(self):
        stage = ProcessDefinition.objects.create(name="Специальная печать", role="production")
        bundle = export_knowledge_bundle()
        row = next(row for row in bundle["process_definitions"] if row["knowledge_id"] == str(stage.knowledge_id))
        row["name"] = "Уточнённая печать"
        import_knowledge_bundle(bundle, self.user)
        stage.refresh_from_db()
        self.assertEqual(stage.name, "Уточнённая печать")
        self.assertEqual(ProcessDefinition.objects.get(knowledge_id=stage.knowledge_id).pk, stage.pk)
        original = self.example.knowledge_id
        bundle["training_examples"][0]["knowledge_id"] = str(uuid4())
        with self.assertRaises(ValueError):
            import_knowledge_bundle(bundle, self.user)
        self.example.refresh_from_db()
        self.assertEqual(self.example.knowledge_id, original)
        self.assertEqual(ProductionTrainingExample.objects.count(), 1)

    def test_legacy_stage_import_cannot_modify_existing_process_by_name(self):
        stage = ProcessDefinition.objects.create(name="Наследуемый этап", role="production")
        bundle = {"schema_version": 1, "process_definitions": [
            {"name": stage.name, "role": stage.role, "description": "Новое описание"}
        ]}
        with self.assertRaises(ValueError):
            import_knowledge_bundle(bundle, self.user)
        stage.refresh_from_db()
        self.assertEqual(stage.description, "")


class TrainingEmbeddingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="admin", password="password")
        self.production_type = ProductionType.objects.create(code="textile_test", name="Текстиль")

    @patch.dict(os.environ, {"TIMEWEB_EMBEDDINGS_ENABLED": "1", "TIMEWEB_EMBEDDING_MODEL": "test-embedding"})
    @patch("tenders.services._embedding_vector", return_value=[0.25, 0.75])
    def test_refresh_command_stores_embedding(self, embedding_vector):
        example = ProductionTrainingExample.objects.create(
            production_type=self.production_type,
            position_name="Жилет утеплённый",
            features=["одежда"],
            created_by=self.user,
        )

        call_command("refresh_training_embeddings")

        example.refresh_from_db()
        self.assertEqual(example.embedding, [0.25, 0.75])
        self.assertEqual(example.embedding_model, "test-embedding")
        embedding_vector.assert_called_once()
