"""``find_dicom_node`` intent: parse natural-language lookups targeting DICOM graph node types."""

from __future__ import annotations

import re
from datetime import datetime

from gosmart_clinical_nlu.intents import EntityBinding, IntentSpec
from pydantic import BaseModel

_NODE_TYPE_COMPACT_RE = re.compile(r"[\s._-]+")

# Canonical mapping from normalized DICOM node-type mentions to Neo4j / SearchEntityType labels.
_DICOM_NODE_TYPE_ALIASES: dict[str, str] = {
    "iod": "DicomCIOD",
    "iods": "DicomCIOD",
    "ciod": "DicomCIOD",
    "ciods": "DicomCIOD",
    "compositeiod": "DicomCIOD",
    "compositeiods": "DicomCIOD",
    "dicomiod": "DicomCIOD",
    "dicomiods": "DicomCIOD",
    "dicomciod": "DicomCIOD",
    "dicomciods": "DicomCIOD",
    "dicomcompositeiod": "DicomCIOD",
    "dicomcompositeiods": "DicomCIOD",
    "informationobjectdefinition": "DicomCIOD",
    "informationobjectdefinitions": "DicomCIOD",
    "module": "DicomModule",
    "modules": "DicomModule",
    "iodmodule": "DicomModule",
    "iodmodules": "DicomModule",
    "dicommodule": "DicomModule",
    "dicommodules": "DicomModule",
    "macro": "DicomMacro",
    "macros": "DicomMacro",
    "attributemacro": "DicomMacro",
    "attributemacros": "DicomMacro",
    "functionalgroupmacro": "DicomMacro",
    "functionalgroupmacros": "DicomMacro",
    "dicommacro": "DicomMacro",
    "dicommacros": "DicomMacro",
    "dicomfunctionalgroupmacro": "DicomMacro",
    "dicomfunctionalgroupmacros": "DicomMacro",
    "sopclass": "DicomSOPClass",
    "sopclasses": "DicomSOPClass",
    "dicomsopclass": "DicomSOPClass",
    "dicomsopclasses": "DicomSOPClass",
    "storagesop": "DicomSOPClass",
    "storagesopclass": "DicomSOPClass",
    "storagesopclasses": "DicomSOPClass",
    "sopclassuid": "DicomSOPClass",
    "sopclassuids": "DicomSOPClass",
    "confidentialityprofile": "DicomConfidentialityProfile",
    "confidentialityprofiles": "DicomConfidentialityProfile",
    "dicomconfidentialityprofile": "DicomConfidentialityProfile",
    "dicomconfidentialityprofiles": "DicomConfidentialityProfile",
    "deidentificationprofile": "DicomConfidentialityProfile",
    "deidentificationprofiles": "DicomConfidentialityProfile",
    "dicomdeidentificationprofile": "DicomConfidentialityProfile",
    "dicomdeidentificationprofiles": "DicomConfidentialityProfile",
    "anonymizationprofile": "DicomConfidentialityProfile",
    "anonymizationprofiles": "DicomConfidentialityProfile",
    "dicomanonymizationprofile": "DicomConfidentialityProfile",
    "dicomanonymizationprofiles": "DicomConfidentialityProfile",
    "ps315": "DicomConfidentialityProfile",
    "ps315profile": "DicomConfidentialityProfile",
    "ps315confidentiality": "DicomConfidentialityProfile",
    "ps315confidentialityprofile": "DicomConfidentialityProfile",
    "dicomtag": "DicomElement",
    "dicomtags": "DicomElement",
    "dicomelement": "DicomElement",
    "dicomelements": "DicomElement",
    "dicomdataelement": "DicomElement",
    "dicomdataelements": "DicomElement",
    "dicomattribute": "DicomElement",
    "dicomattributes": "DicomElement",
    "dataelement": "DicomElement",
    "dataelements": "DicomElement",
}


def normalize_dicom_node_type(raw: str, ref_date: datetime | None = None) -> str | None:
    """Normalize a matched DICOM node-type mention to its canonical Neo4j label."""
    del ref_date
    compact = _NODE_TYPE_COMPACT_RE.sub("", raw.strip().lower())
    return _DICOM_NODE_TYPE_ALIASES.get(compact)


class DicomNodeQueryIntent(BaseModel):
    """Slots extracted for a natural-language DICOM dictionary node lookup utterance."""

    node_type: str | None = None


ENTITY_MAP: dict[str, EntityBinding] = {
    "DICOM_NODE_TYPE": EntityBinding(field="node_type", normalize=normalize_dicom_node_type),
}

FIND_DICOM_NODE_SPEC = IntentSpec(
    name="find_dicom_node",
    label="FIND_DICOM_NODE",
    model_cls=DicomNodeQueryIntent,
    entity_map=ENTITY_MAP,
    description=(
        "Look up DICOM standard dictionary graph nodes by type "
        "(DicomCIOD, DicomModule, DicomMacro, DicomSOPClass, DicomConfidentialityProfile, DicomElement)."
    ),
    min_confidence=0.6,
    required_fields=("node_type",),
)

__all__ = [
    "DicomNodeQueryIntent",
    "ENTITY_MAP",
    "FIND_DICOM_NODE_SPEC",
    "normalize_dicom_node_type",
]
