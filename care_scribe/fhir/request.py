from datetime import datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, model_validator
from pydantic.alias_generators import to_camel


class FhirModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class Coding(FhirModel):
    system: str | None = None
    code: str | None = None
    display: str | None = None


class CodeableConcept(FhirModel):
    coding: list[Coding] = []
    text: str | None = None

    @property
    def label(self) -> str:
        if self.text:
            return self.text
        return next(
            (c.display or c.code for c in self.coding if c.display or c.code), ""
        )

    @property
    def first_code(self) -> str | None:
        return next((c.code for c in self.coding if c.code), None)


class CodeableReference(FhirModel):
    concept: CodeableConcept


class Annotation(FhirModel):
    text: str = ""


class Quantity(FhirModel):
    value: float | None = None
    unit: str | None = None
    code: str | None = None


class Identifier(FhirModel):
    system: str | None = None
    value: str | None = None


class Entry(FhirModel):
    full_url: str | None = None
    resource: dict


class Bundle(FhirModel):
    resource_type: Literal["Bundle"]
    id: str | None = None
    identifier: Identifier | None = None
    timestamp: datetime | None = None
    entry: list[Entry] = []

    @model_validator(mode="after")
    def require_document_key(self):
        if not self.document_key:
            msg = "bundle needs identifier.value or id"
            raise ValueError(msg)
        return self

    @property
    def document_key(self) -> str | None:
        return (self.identifier and self.identifier.value) or self.id

    @property
    def document_id(self) -> UUID:
        try:
            return UUID(self.document_key)
        except ValueError:
            return uuid5(NAMESPACE_URL, self.document_key)


class Request(BaseModel):
    bundle: Bundle
    session_id: str


class Condition(FhirModel):
    clinical_status: CodeableConcept | None = None
    verification_status: CodeableConcept | None = None
    category: list[CodeableConcept] = []
    code: CodeableConcept
    onset_string: str | None = None
    onset_date_time: str | None = None
    note: list[Annotation] = []


class AllergyReaction(FhirModel):
    # R5 wraps each manifestation as a CodeableReference; R4 sends the CodeableConcept itself.
    manifestation: list[CodeableReference] = []
    severity: str | None = None
    description: str | None = None
    note: list[Annotation] = []

    @model_validator(mode="before")
    @classmethod
    def r4_manifestation(cls, data):
        if not isinstance(data, dict):
            return data
        items = data.get("manifestation") or []
        return {
            **data,
            "manifestation": [
                item
                if isinstance(item, dict) and "concept" in item
                else {"concept": item}
                for item in items
            ],
        }


class AllergyIntolerance(FhirModel):
    clinical_status: CodeableConcept | None = None
    verification_status: CodeableConcept | None = None
    category: list[str] = []
    code: CodeableConcept
    onset_string: str | None = None
    onset_date_time: str | None = None
    note: list[Annotation] = []
    reaction: list[AllergyReaction] = []


# R4 bundles (the ABDM profiles Vaarta publishes) name a few fields differently from R5; they are read as R5 here.
def r4_medication(data):
    """R4 names the drug in medicationCodeableConcept or medicationReference; R5 in medication."""
    if not isinstance(data, dict) or "medication" in data:
        return data
    if (concept := data.get("medicationCodeableConcept")) is not None:
        return {**data, "medication": {"concept": concept}}
    reference = data.get("medicationReference")
    if isinstance(reference, dict) and reference.get("display"):
        return {**data, "medication": {"concept": {"text": reference["display"]}}}
    return data


def r4_reason(data):
    """R4 reasonCode is a list of CodeableConcept; R5 reason wraps each in a CodeableReference."""
    if not isinstance(data, dict) or "reason" in data or "reasonCode" not in data:
        return data
    return {**data, "reason": [{"concept": c} for c in data["reasonCode"] or []]}


def r4_concept(value):
    """An R4 CodeableConcept where R5 expects a CodeableReference."""
    if isinstance(value, dict) and "concept" not in value and "reference" not in value:
        return {"concept": value}
    return value


class Dosage(FhirModel):
    text: str | None = None
    additional_instruction: list[CodeableConcept] = []
    as_needed: bool = False
    route: CodeableConcept | None = None


class MedicationStatement(FhirModel):
    status: str | None = None
    medication: CodeableReference
    reason: list[CodeableReference] = []
    dosage: list[Dosage] = []
    note: list[Annotation] = []

    @model_validator(mode="before")
    @classmethod
    def from_r4(cls, data):
        return r4_reason(r4_medication(data))


class MedicationRequest(FhirModel):
    status: str | None = None
    intent: str | None = None
    medication: CodeableReference
    dosage_instruction: list[Dosage] = []
    note: list[Annotation] = []

    @model_validator(mode="before")
    @classmethod
    def from_r4(cls, data):
        return r4_medication(data)


class ObservationComponent(FhirModel):
    code: CodeableConcept
    value_quantity: Quantity | None = None


class Observation(FhirModel):
    category: list[CodeableConcept] = []
    code: CodeableConcept
    value_quantity: Quantity | None = None
    value_string: str | None = None
    value_codeable_concept: CodeableConcept | None = None
    effective_date_time: str | None = None
    interpretation: list[CodeableConcept] = []
    note: list[Annotation] = []
    component: list[ObservationComponent] = []


class Performer(FhirModel):
    display: str | None = None


class ServiceRequest(FhirModel):
    intent: str | None = None
    category: list[CodeableConcept] = []
    code: CodeableReference
    performer: list[Performer] = []
    reason: list[CodeableReference] = []
    note: list[Annotation] = []

    @model_validator(mode="before")
    @classmethod
    def from_r4(cls, data):
        if isinstance(data, dict) and "code" in data:
            return r4_reason({**data, "code": r4_concept(data["code"])})
        return data


class CommunicationPayload(FhirModel):
    content_codeable_concept: CodeableConcept | None = None
    content_string: str | None = None


class Communication(FhirModel):
    category: list[CodeableConcept] = []
    payload: list[CommunicationPayload] = []


class CarePlan(FhirModel):
    category: list[CodeableConcept] = []
    description: str | None = None


class FamilyMemberCondition(FhirModel):
    code: CodeableConcept


class FamilyMemberHistory(FhirModel):
    relationship: CodeableConcept | None = None
    condition: list[FamilyMemberCondition] = []
    note: list[Annotation] = []


class Immunization(FhirModel):
    vaccine_code: CodeableConcept
    occurrence_string: str | None = None
    occurrence_date_time: str | None = None
    note: list[Annotation] = []


class Procedure(FhirModel):
    code: CodeableConcept
    status: str | None = None
    note: list[Annotation] = []


class Reference(FhirModel):
    reference: str | None = None


class Narrative(FhirModel):
    div: str = ""


class CompositionSection(FhirModel):
    title: str | None = None
    text: Narrative | None = None
    code: CodeableConcept | None = None
    entry: list[Reference] = []
    section: list["CompositionSection"] = []


class Composition(FhirModel):
    section: list[CompositionSection] = []
