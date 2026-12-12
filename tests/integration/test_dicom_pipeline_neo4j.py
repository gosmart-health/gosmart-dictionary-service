"""Optional live Neo4j integration tests for Phase 2 DICOM ingestion.

Follows AGENTS.md testing policy:
- Skips cleanly if local Neo4j is unreachable.
- Uses an isolated ``test_id`` so production data is never touched.
- Cleans up prior test artifacts **before** running the test (NOT after) so post-run graph
  state remains inspectable in Neo4j Browser.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from models.dictionary import DefiningModuleRef

from gosmart_dictionary_service.actor.dicom_ingestion_actor import DicomIngestionActor
from gosmart_dictionary_service.core.config import get_settings
from gosmart_dictionary_service.db.neo4j import Neo4jClient
from gosmart_dictionary_service.ingestor.dicom_ingestor import DicomIngesterService
from gosmart_dictionary_service.model.actor_message import DicomIngestMessage
from gosmart_dictionary_service.model.result import STATUS_NOT_FOUND, STATUS_OK
from gosmart_dictionary_service.service.DicomDictionaryService import DicomDictionaryService
from gosmart_dictionary_service.service.llm_config_service import LLMConfigService
from gosmart_dictionary_service.service.system_service import SystemService
from tests.unit.test_dicom_ingestor import write_synthetic_dicom_seed_dir

PHASE2_INTEGRATION_TEST_ID = "test_phase2_dicom_pipeline"


def _get_live_client_or_skip() -> Neo4jClient:
    get_settings.cache_clear()
    settings = get_settings()
    client = Neo4jClient(settings=settings)
    try:
        driver = client.get_sync_driver()
        driver.verify_connectivity()
    except Exception as exc:
        if client._sync_driver is not None:
            client._sync_driver.close()
        pytest.skip(f"Live Neo4j at {settings.DB_CONNECTION_URI} is unavailable: {exc}")
    return client


def test_phase2_dicom_ingestion_pipeline_live_neo4j(tmp_path: Path) -> None:
    client = _get_live_client_or_skip()
    try:
        settings = client.settings
        llm_service = LLMConfigService(client=client)
        sys_service = SystemService(client=client, llm_service=llm_service)
        ingester = DicomIngesterService(
            client=client,
            system_service=sys_service,
            settings=settings,
        )

        # Clean up ONLY prior test data BEFORE running the test (leave post-test data for inspection)
        sys_service.cleanup_test_data_sync(PHASE2_INTEGRATION_TEST_ID)

        seed_dir = write_synthetic_dicom_seed_dir(tmp_path / "dicom_seed")

        ingest_actor = DicomIngestionActor.start(ingester=ingester)
        try:
            first_res = ingest_actor.ask(
                DicomIngestMessage(
                    source_dir=str(seed_dir),
                    batch_size=2,
                    acted_by="pytest_phase2",
                    test_id=PHASE2_INTEGRATION_TEST_ID,
                    ensure_schema=True,
                    bootstrap_system=True,
                )
            )
            assert first_res.status == STATUS_OK, first_res.message
            first = first_res.value
            assert first is not None
            assert sum(first.node_counts.values()) == 12
            assert sum(first.relation_counts.values()) == 12

            # Second run verifies strict graph idempotency
            second_res = ingest_actor.ask(
                DicomIngestMessage(
                    source_dir=str(seed_dir),
                    batch_size=2,
                    acted_by="pytest_phase2",
                    test_id=PHASE2_INTEGRATION_TEST_ID,
                    ensure_schema=False,
                    bootstrap_system=False,
                )
            )
            assert second_res.status == STATUS_OK, second_res.message
            second = second_res.value
            assert second is not None
            assert second.node_counts == first.node_counts
            assert second.relation_counts == first.relation_counts

            # Verify live Neo4j counts for this test_id (zero duplicates)
            driver = client.get_sync_driver()
            with driver.session(database=settings.DB_DATABASE) as session:
                elem_count = session.run(
                    "MATCH (n:DicomElement {test_id: $tid}) RETURN count(n) AS cnt",
                    {"tid": PHASE2_INTEGRATION_TEST_ID},
                ).single()["cnt"]
                conf_count = session.run(
                    "MATCH (n:DicomConfidentialityProfile {test_id: $tid}) RETURN count(n) AS cnt",
                    {"tid": PHASE2_INTEGRATION_TEST_ID},
                ).single()["cnt"]
                uses_count = session.run(
                    "MATCH ()-[r:USES_ELEMENT {test_id: $tid}]->(:DicomElement) RETURN count(r) AS cnt",
                    {"tid": PHASE2_INTEGRATION_TEST_ID},
                ).single()["cnt"]

            assert elem_count == 3
            assert conf_count == 2
            assert uses_count == 4

            async def _verify_dictionary_service() -> None:
                dictionary_service = DicomDictionaryService(neo4j=client, settings=settings)
                try:
                    healthy = await dictionary_service.get_health(test_id=PHASE2_INTEGRATION_TEST_ID)
                    assert healthy.available is True
                    assert healthy.dictionary_version == "unknown"
                    assert healthy.detail is None

                    empty = await dictionary_service.get_health(test_id=f"{PHASE2_INTEGRATION_TEST_ID}_empty")
                    assert empty.available is False
                    assert empty.dictionary_version == "unknown"
                    assert empty.detail is not None

                    by_uid = await dictionary_service.get_ciod_specification(
                        "1.2.840.10008.5.1.4.1.1.2",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert by_uid.status == STATUS_OK, by_uid.message
                    assert by_uid.value is not None
                    assert by_uid.value.ciod_id == "ct-image"
                    assert by_uid.value.ciod_name == "CT Image"
                    assert {m.module_id for m in by_uid.value.modules} == {"patient", "image-plane"}
                    assert [fgm.macro_id for fgm in by_uid.value.func_group_macros] == ["pixel-measures"]
                    assert by_uid.value.func_group_macros[0].scope == "Multi-frame"

                    by_name = await dictionary_service.get_ciod_specification(
                        "ct image",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert by_name.status == STATUS_OK, by_name.message
                    assert by_name.value == by_uid.value

                    missing = await dictionary_service.get_ciod_specification(
                        "1.2.840.10008.5.1.4.1.1.99999",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert missing.status == STATUS_NOT_FOUND
                    assert missing.value is None

                    # Container elements: Module lookup + Macro fallback + explicit container_type
                    patient_elems = await dictionary_service.get_container_elements(
                        "patient",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert patient_elems.status == STATUS_OK, patient_elems.message
                    assert patient_elems.value is not None
                    assert [(e.path, e.tag, e.requirement_type.spec) for e in patient_elems.value] == [
                        ("patient:00100010", "00100010", "2"),
                        ("patient:002031xx", "002031XX", "3"),
                    ]
                    assert patient_elems.value[0].conditional_statement is None

                    macro_elems = await dictionary_service.get_container_elements(
                        "pixel-measures",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert macro_elems.status == STATUS_OK, macro_elems.message
                    assert macro_elems.value is not None
                    assert len(macro_elems.value) == 1
                    assert macro_elems.value[0].tag == "00180050"
                    assert macro_elems.value[0].requirement_type.spec == "1C"
                    assert macro_elems.value[0].requirement_type.is_conditional is True
                    assert macro_elems.value[0].conditional_statement == "Nominal reconstructed slice thickness, in mm."

                    macro_as_module = await dictionary_service.get_container_elements(
                        "pixel-measures",
                        container_type="module",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert macro_as_module.status == STATUS_NOT_FOUND
                    assert macro_as_module.value is None

                    # Data Element dictionary entries: PS3.6 + PS3.3 defining modules + PS3.15 + repeating-group
                    patient_name_elem = await dictionary_service.get_element_dictionary_entry(
                        "(0010,0010)",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert patient_name_elem.status == STATUS_OK, patient_name_elem.message
                    assert patient_name_elem.value is not None
                    assert patient_name_elem.value.tag == "00100010"
                    assert patient_name_elem.value.keyword == "PatientName"
                    assert patient_name_elem.value.allowed_vrs == ("PN",)
                    assert patient_name_elem.value.ps315_confidentiality_basic is True
                    assert patient_name_elem.value.confidentiality_profile is not None
                    assert patient_name_elem.value.confidentiality_profile.basic_profile == "Z"
                    assert patient_name_elem.value.defining_modules == (
                        DefiningModuleRef(module_id="patient", module_name="Patient", is_retired=False),
                    )

                    slice_elem = await dictionary_service.get_element_dictionary_entry(
                        "00180050",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert slice_elem.status == STATUS_OK, slice_elem.message
                    assert slice_elem.value is not None
                    assert slice_elem.value.allowed_vrs == ("DS",)
                    assert slice_elem.value.ps315_confidentiality_basic is False
                    assert slice_elem.value.confidentiality_profile is None
                    # Only DicomModule ('image-plane') is projected; DicomMacro ('pixel-measures') is excluded
                    assert slice_elem.value.defining_modules == (
                        DefiningModuleRef(module_id="image-plane", module_name="Image Plane", is_retired=False),
                    )

                    repeating_elem = await dictionary_service.get_element_dictionary_entry(
                        "00203105",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert repeating_elem.status == STATUS_OK, repeating_elem.message
                    assert repeating_elem.value is not None
                    assert repeating_elem.value.tag == "002031XX"
                    assert repeating_elem.value.is_retired is True
                    assert repeating_elem.value.defining_modules == (
                        DefiningModuleRef(module_id="patient", module_name="Patient", is_retired=False),
                    )

                    # Verify coalesce(m.is_retired, false) honors explicit is_retired=true and deduplicates edges
                    with driver.session(database=settings.DB_DATABASE) as session:
                        session.run(
                            """
                            MATCH (e:DicomElement {tag_hex: '00180050', test_id: $tid})
                            MERGE (m:DicomModule {id: 'test-retired-legacy-plane'})
                            SET m.module_id = 'retired-legacy-plane',
                                m.name = 'Retired Legacy Plane',
                                m.is_retired = true,
                                m.test_id = $tid
                            MERGE (m)-[r1:USES_ELEMENT {id: 'test-retired-uses-1'}]->(e)
                            SET r1.path = 'retired-legacy-plane:00180050',
                                r1.tag = '(0018,0050)',
                                r1.test_id = $tid
                            MERGE (m)-[r2:USES_ELEMENT {id: 'test-retired-uses-2'}]->(e)
                            SET r2.path = 'retired-legacy-plane:00081115:00180050',
                                r2.tag = '(0018,0050)',
                                r2.test_id = $tid
                            """,
                            {"tid": PHASE2_INTEGRATION_TEST_ID},
                        )

                    slice_elem_with_retired = await dictionary_service.get_element_dictionary_entry(
                        "00180050",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert slice_elem_with_retired.status == STATUS_OK, slice_elem_with_retired.message
                    assert slice_elem_with_retired.value is not None
                    assert slice_elem_with_retired.value.defining_modules == (
                        DefiningModuleRef(module_id="image-plane", module_name="Image Plane", is_retired=False),
                        DefiningModuleRef(
                            module_id="retired-legacy-plane",
                            module_name="Retired Legacy Plane",
                            is_retired=True,
                        ),
                    )

                    missing_elem = await dictionary_service.get_element_dictionary_entry(
                        "FFFFFFFF",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert missing_elem.status == STATUS_NOT_FOUND

                    # Context Group: 404 when absent, 200 when test_id-scoped DicomContextGroup exists
                    missing_cg = await dictionary_service.get_context_group(
                        "CID 29",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert missing_cg.status == STATUS_NOT_FOUND

                    with driver.session(database=settings.DB_DATABASE) as session:
                        session.run(
                            """
                            MERGE (cg:DicomContextGroup {id: 'test-cg-cid-29'})
                            SET cg.cid = '29',
                                cg.name = 'Acquisition Modality',
                                cg.is_extensible = true,
                                cg.test_id = $tid
                            MERGE (c:Concept {id: 'test-concept-dcm-ct'})
                            SET c.vocabulary_id = 'DCM',
                                c.code = 'CT',
                                c.display = 'Computed Tomography',
                                c.test_id = $tid
                            MERGE (cg)-[r:INCLUDES_CONCEPT {id: 'test-inc-cg29-ct'}]->(c)
                            SET r.coding_scheme_designator = 'DCM',
                                r.code_value = 'CT',
                                r.code_meaning = 'Computed Tomography',
                                r.test_id = $tid
                            """,
                            {"tid": PHASE2_INTEGRATION_TEST_ID},
                        )

                    found_cg = await dictionary_service.get_context_group(
                        "CID 29",
                        test_id=PHASE2_INTEGRATION_TEST_ID,
                    )
                    assert found_cg.status == STATUS_OK, found_cg.message
                    assert found_cg.value is not None
                    assert found_cg.value.cid == "29"
                    assert found_cg.value.name == "Acquisition Modality"
                    assert found_cg.value.is_extensible is True
                    assert found_cg.value.concepts == frozenset({("DCM", "CT")})
                finally:
                    await client.close_current_loop_driver()

            asyncio.run(_verify_dictionary_service())
        finally:
            ingest_actor.stop()
    finally:
        if client._sync_driver is not None:
            client._sync_driver.close()
        get_settings.cache_clear()
