"""A Vaarta FHIR bundle as answers to the nha_vtt questionnaire, saved as a CARE draft the doctor reviews and submits.

Nothing here writes a clinical record: CARE files the records when the doctor submits the draft.
The draft is the shape CARE's own form saves (`response_dump.questionnaireResponses`), so the form's
`?continue_draft=` opens it.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from care.emr.models.activity_definition import ActivityDefinition
from care.emr.models.encounter import Encounter
from care.emr.models.location import FacilityLocation
from care.emr.models.questionnaire import FormSubmission, Questionnaire
from care.emr.fhir.resources.code_concept import CodeConceptResource
from care.emr.fhir.resources.valueset import ValueSetResource
from care.emr.models.valueset import ValueSet
from care.emr.resources.common.coding import Coding
from care.emr.resources.questionnaire.spec import QuestionnaireReadSpec
from care.emr.resources.user.spec import UserSpec
from care.users.models import User
import requests
from pydantic import ValidationError

from care_scribe.fhir import request as fhir
from care_scribe.fhir.coding import care_status, note_text
from care_scribe.fhir.medications import (
    REQUEST_INTENTS,
    REQUEST_STATUSES,
    STATEMENT_STATUSES,
    dosage_instruction,
)
from care_scribe.fhir.observations import observation_text, parse_datetime
from care_scribe.fhir.service import IGNORED_RESOURCES, InvalidEntryError
from care_scribe.ingest.coding import (
    ALLERGY_VALUESET,
    CONDITION_VALUESET,
    MEDICATION_VALUESET,
    PROCEDURE_VALUESET,
    code_from_text,
)
from care_scribe.ingest.text import joined
from care_scribe.snomed_in import generic_for, is_india_code

logger = logging.getLogger(__name__)

ROUTE_VALUESET = "system-route"
REVIEW_OF_SYSTEMS = "Q_73f40348"
ADVICE_HEADING = "Advice"


# Lifestyle Habits: a Current / Former / Never choice and a free-text details field per habit.
@dataclass(frozen=True)
class Habit:
    status: str
    details: str
    codes: frozenset[str]
    words: tuple[str, ...]


HABITS = (
    # Tobacco chewing first: "tobacco" alone must not read as smoking.
    Habit(
        "Q_32d8353a",
        "Q_2de5ebb4",
        frozenset({"81703003"}),
        ("chew", "gutka", "gutkha", "paan", "khaini"),
    ),
    Habit(
        "Q_5b340002",
        "Q_8ac2de2a",
        frozenset({"77176002", "8517006", "266919005"}),
        ("smok", "cigar", "bidi", "beedi"),
    ),
    Habit(
        "Q_44161c70",
        "Q_85eb417e",
        frozenset({"365967005", "219006", "82581004", "105542008"}),
        ("alcohol", "drink"),
    ),
)
# Codes that themselves say the status, for when the value is missing.
HABIT_CODE_STATUS = {
    "8517006": "Former",
    "82581004": "Former",
    "266919005": "Never",
    "105542008": "Never",
    "219006": "Current",
    "81703003": "Current",
}
# SNOMED Active / Inactive qualifiers vtt1 may code the value with.
HABIT_VALUE_CODES = {"55561003": "Current", "73425007": "Former"}
HABIT_VALUE_WORDS = {
    "active": "Current",
    "current": "Current",
    "yes": "Current",
    "inactive": "Former",
    "former": "Former",
    "ex": "Former",
    "quit": "Former",
    "stopped": "Former",
    "never": "Never",
    "no": "Never",
    "none": "Never",
    "non": "Never",
}
ABSENT = "2667000"
# Groupings too broad to stand for a test: a facility test coded with one would catch every order.
BROAD_PROCEDURES = {
    "71388002",  # Procedure
    "108252007",  # Laboratory procedure
    "363679005",  # Imaging
    "103693007",  # Diagnostic procedure
    "386053000",  # Evaluation procedure
    "128927009",  # Procedure by method
}
SYSTOLIC_LOINC = "8480-6"
DIASTOLIC_LOINC = "8462-4"

# Patient Demographics > Name and Age (years), filled from CARE's patient record.
PATIENT_NAME = "Q_580ff78f"
AGE = "Q_6dcb1e33"
BIRTH_DATE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")
MAX_AGE = 150
SNOMED = "http://snomed.info/sct"

# nha_vtt link ids (the questionnaire JSON CARE holds as slug nha_vtt).
CHIEF_COMPLAINT = "Q_80c2e53b"
SYMPTOMS = "Q_5ffa8faa"
PAST_MEDICAL_HISTORY = "Q_9036b98a"
MEDICATION_HISTORY = "Q_9aa8f344"
ALLERGIES = "Q_160c7410"
FAMILY_HISTORY = "Q_17d4c354"
VACCINATION_HISTORY = "Q_5242d979"
PHYSICAL_EXAMINATION = "Q_39eb6a4b"
LAB_RESULTS = "Q_411a4cbd"
ASSESSMENT = "Q_c7a47831"
PRESCRIBED_MEDICATIONS = "Q_18449197"
PRESCRIBED_INVESTIGATIONS = "Q_6924e026"
PRESCRIBED_PROCEDURES = "Q_268e1cd3"
PROCEDURES_PERFORMED = "Q_711db539"
NOTES = "Q_fcc5ed63"

# Drug Allergies: a repeating group, one row per drug or drug class, and the fields inside it.
DRUG_ALLERGIES = "Q_5bc6af12"
DRUG = "Q_2b79b692"
REACTION = "Q_e5ddd988"
SEVERITY = "Q_bbf297b9"
DRUG_ALLERGY_DETAILS = "Q_b591637e"
# FHIR reaction severity to the form's choices; anything else leaves the choice for the doctor.
SEVERITIES = {"mild": "Mild", "moderate": "Moderate", "severe": "Severe"}

# ABDM OPConsult Composition section codes (SNOMED).
CHIEF_COMPLAINTS_SECTION = "422843007"
MEDICAL_HISTORY_SECTION = "371529009"

# Headings that name a question in other words than its text. Referral is a repeating group
# (answered per row, not as one text), so referral text goes to Notes.
HEADING_ALIASES = {"advices": "advice"}

INVESTIGATION_CLASSES = {"laboratory", "imaging"}
# Laboratory procedure, imaging, and the diagnostic procedure vtt1 puts on lab orders.
SNOMED_INVESTIGATIONS = {"108252007", "363679005", "103693007"}

DIAGNOSIS_CLINICAL = {
    "active",
    "recurrence",
    "relapse",
    "inactive",
    "remission",
    "resolved",
}
DIAGNOSIS_VERIFICATION = {
    "unconfirmed",
    "provisional",
    "differential",
    "confirmed",
    "refuted",
    "entered_in_error",
}
ALLERGY_CLINICAL = {"active", "inactive", "resolved"}
ALLERGY_VERIFICATION = {
    "unconfirmed",
    "presumed",
    "confirmed",
    "refuted",
    "entered_in_error",
}
ALLERGY_CATEGORIES = {"food", "medication", "environment", "biologic"}
# Verification statuses that say the patient does not have the allergy.
NOT_AN_ALLERGY = {"refuted", "entered_in_error"}


@dataclass(frozen=True)
class Vital:
    link_id: str
    loinc: frozenset[str]
    names: frozenset[str]
    units: frozenset[str]
    integer: bool = False


def vital(link_id, loinc, names, units, integer=False) -> Vital:
    return Vital(link_id, frozenset(loinc), frozenset(names), frozenset(units), integer)


TEMPERATURE = "Q_3be70c64"
SYSTOLIC = "Q_8e9dd68d"
DIASTOLIC = "Q_0c7a68b3"
FAHRENHEIT_UNITS = {"[degf]", "°f", "f", "degf"}
VITALS = [
    vital(
        TEMPERATURE,
        {"8310-5", "8331-1"},
        {"temperature", "body temperature"},
        {"cel", "°c", "c", "degc"},
    ),
    vital(
        "Q_6628dcfc",
        {"8867-4"},
        {"pulse", "pulse rate", "heart rate"},
        {"/min", "bpm", "beats/min", "{beats}/min"},
    ),
    vital(
        "Q_71b6b345",
        {"9279-1"},
        {"respiratory rate", "resp rate", "rr"},
        {"/min", "breaths/min", "{breaths}/min"},
    ),
    vital(
        SYSTOLIC,
        {"8480-6"},
        {"systolic blood pressure", "systolic"},
        {"mm[hg]", "mmhg"},
    ),
    vital(
        DIASTOLIC,
        {"8462-4"},
        {"diastolic blood pressure", "diastolic"},
        {"mm[hg]", "mmhg"},
    ),
    vital(
        "Q_1e516696",
        {"59408-5", "2708-6"},
        {"spo2", "oxygen saturation", "o2 saturation"},
        {"%"},
    ),
    vital("Q_9f7bc117", {"8302-2"}, {"height", "body height"}, {"cm"}),
    vital("Q_c5cd875e", {"29463-7"}, {"weight", "body weight"}, {"kg"}),
    vital("Q_e00b7d6b", {"39156-5"}, {"bmi", "body mass index"}, {"kg/m2", "kg/m²"}),
    vital(
        "Q_ed5d061c",
        {"72514-3"},
        {"pain score", "pain"},
        {"/10", "{score}"},
        integer=True,
    ),
]
BLOOD_PRESSURE_LOINC = {"85354-9", "55284-4"}
BLOOD_PRESSURE_NAMES = {"blood pressure", "bp"}
BLOOD_PRESSURE_TEXT = re.compile(
    r"^\s*(\d{2,3})\s*/\s*(\d{2,3})\s*(mm\s*\[?hg\]?)?\s*$", re.I
)


def normalized(text: str | None) -> str:
    return " ".join((text or "").lower().replace("-", " ").split())


def unit_of(quantity: fhir.Quantity) -> str:
    # Mis-decoded UTF-8 (°F arriving as Â°F) is common in these bundles.
    return (quantity.code or quantity.unit or "").replace("Â", "").strip().lower()


def questions_by_link_id(questions: list[dict]) -> dict[str, dict]:
    """Every question the form keeps a flat answer for: non-repeating groups are walked, not answered."""
    found = {}
    for question in questions:
        if question.get("type") == "group" and not question.get("repeats"):
            found.update(questions_by_link_id(question.get("questions") or []))
        else:
            found[question["link_id"]] = question
    return found


@dataclass
class Answers:
    rows: dict[str, list[dict]] = field(default_factory=dict)
    texts: dict[str, list[str]] = field(default_factory=dict)
    numbers: dict[str, float | int] = field(default_factory=dict)
    # A repeating group's rows: each row maps the link id of a field in the group to its text.
    groups: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    age_source: str | None = None

    def add_row(self, link_id: str, row: dict) -> None:
        self.rows.setdefault(link_id, []).append(row)

    def add_group_row(self, link_id: str, row: dict[str, str | None]) -> None:
        filled = {field_id: text for field_id, text in row.items() if text}
        if filled:
            self.groups.setdefault(link_id, []).append(filled)

    def add_text(self, link_id: str, text: str | None) -> None:
        if text:
            self.texts.setdefault(link_id, []).append(text)

    def add_note(self, heading: str, text: str | None) -> None:
        if text:
            self.add_text(NOTES, f"{heading}: {text}")

    def counts(self) -> dict:
        return {
            "rows": sum(len(r) for r in self.rows.values()),
            "texts": sum(len(t) for t in self.texts.values()),
            "numbers": len(self.numbers),
            "group_rows": sum(len(g) for g in self.groups.values()),
            "skipped": len(self.skipped),
            "age_source": self.age_source or "none",
        }


@dataclass
class Builder:
    """Reads one bundle's resources into Answers for the given questions."""

    encounter: Encounter
    user: User
    questions: dict[str, dict]
    answers: Answers
    authored_on: str
    sections: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        self.encounter_id = str(self.encounter.external_id)
        self.requester = UserSpec.serialize(self.user).to_json()
        self.headings = {
            normalized(q.get("text")): link_id
            for link_id, q in self.questions.items()
            if q.get("type") in ("text", "string")
        }

    def add_bundle(self, bundle: fhir.Bundle) -> None:
        self.sections = section_codes(bundle)
        for index, entry in enumerate(bundle.entry):
            resource_type = entry.resource.get("resourceType", "")
            if resource_type in IGNORED_RESOURCES | {"Organization", "Composition"}:
                continue
            reader = READERS.get(resource_type)
            if reader is None:
                self.answers.skipped.append(resource_type)
                continue
            try:
                reader(self, entry)
            except ValidationError as e:
                raise InvalidEntryError(
                    index,
                    resource_type,
                    e.errors(
                        include_url=False, include_input=False, include_context=False
                    ),
                ) from e

    def section_of(self, entry: fhir.Entry) -> str | None:
        """The section listing this entry, by its fullUrl, urn:uuid:<id> or Type/<id>."""
        resource = entry.resource
        keys = [entry.full_url]
        if resource_id := resource.get("id"):
            keys += [
                f"urn:uuid:{resource_id}",
                f"{resource.get('resourceType')}/{resource_id}",
            ]
        return next((self.sections[k] for k in keys if k and k in self.sections), None)

    def heading_question(self, heading: str) -> str | None:
        key = normalized(heading)
        return self.headings.get(HEADING_ALIASES.get(key, key))

    def add_heading_text(self, heading: str, text: str | None) -> None:
        if link_id := self.heading_question(heading):
            self.answers.add_text(link_id, text)
        else:
            self.answers.add_note(heading, text)

    # Readers, one per resource type.

    def condition(self, entry: fhir.Entry) -> None:
        condition = fhir.Condition.model_validate(entry.resource)
        categories = {c.code for cat in condition.category for c in cat.coding}
        section = self.section_of(entry)
        if "encounter-diagnosis" in categories:
            link_id, kind, category = ASSESSMENT, "diagnosis", "encounter_diagnosis"
        elif "problem-list-item" in categories or section == MEDICAL_HISTORY_SECTION:
            link_id, kind, category = (
                PAST_MEDICAL_HISTORY,
                "diagnosis",
                "chronic_condition",
            )
        elif section == CHIEF_COMPLAINTS_SECTION:
            link_id, kind, category = CHIEF_COMPLAINT, "symptom", "problem_list_item"
        else:
            self.answers.add_note(
                "Condition", joined(condition.code.label, note_text(condition.note))
            )
            return
        default_verification = (
            "unconfirmed" if category == "encounter_diagnosis" else "confirmed"
        )
        self.clinical_row(
            link_id,
            kind,
            condition.code,
            category=category,
            clinical=care_status(
                condition.clinical_status, DIAGNOSIS_CLINICAL, "active"
            ),
            verification=care_status(
                condition.verification_status,
                DIAGNOSIS_VERIFICATION,
                default_verification,
            ),
            onset=onset(condition.onset_date_time, condition.onset_string),
            note=note_text(condition.note),
        )

    def clinical_row(
        self, link_id, kind, concept, *, category, clinical, verification, onset, note
    ):
        """A symptom or diagnosis row, as CARE's form builds one; without a full code it goes to Notes."""
        code = full_code(concept, CONDITION_VALUESET)
        if code is None:
            self.answers.add_note(
                self.question_text(link_id), joined(concept.label, note)
            )
            return
        row = {
            "code": code,
            "body_site": None,
            "clinical_status": clinical,
            "verification_status": verification,
            "severity": None,
            "category": category,
            "encounter": self.encounter_id,
        }
        if onset:
            row["onset"] = onset
        if note:
            row["note"] = note
        if kind == "diagnosis":
            row["dirty"] = True
        self.answers.add_row(link_id, row)

    def allergy(self, entry: fhir.Entry) -> None:
        allergy = fhir.AllergyIntolerance.model_validate(entry.resource)
        if "medication" in allergy.category:
            self.drug_allergy(allergy)
            return
        code = full_code(allergy.code, ALLERGY_VALUESET)
        note = note_text(allergy.note)
        if code is None:
            self.answers.add_note(
                self.question_text(ALLERGIES), joined(allergy.code.label, note)
            )
            return
        row = {
            "code": code,
            "clinical_status": care_status(
                allergy.clinical_status, ALLERGY_CLINICAL, "active"
            ),
            "verification_status": care_status(
                allergy.verification_status, ALLERGY_VERIFICATION, "unconfirmed"
            ),
            # CARE needs both; the scribe rarely says, so the doctor confirms them.
            "category": next(
                (c for c in allergy.category if c in ALLERGY_CATEGORIES), "medication"
            ),
            "criticality": "unable_to_assess",
            "encounter": self.encounter_id,
        }
        if note:
            row["note"] = note
        self.answers.add_row(ALLERGIES, row)

    def drug_allergy(self, allergy: fhir.AllergyIntolerance) -> None:
        """A drug allergy is a row of the form's Drug Allergies group; Allergies holds the rest.

        The group has no status fields, so a status other than active says so in Details, and one
        the scribe marks as not an allergy at all goes to Notes rather than into the list.
        """
        verification = care_status(
            allergy.verification_status, ALLERGY_VERIFICATION, "unconfirmed"
        )
        if verification in NOT_AN_ALLERGY:
            self.answers.add_note(
                "Drug allergy ruled out",
                joined(allergy.code.label, note_text(allergy.note)),
            )
            return
        clinical = care_status(allergy.clinical_status, ALLERGY_CLINICAL, "active")
        reactions = allergy.reaction
        manifestations = ", ".join(
            m.concept.label
            for r in reactions
            for m in r.manifestation
            if m.concept.label
        )
        # The most severe reaction the scribe names; an unknown word leaves the choice blank.
        severities = [
            SEVERITIES[r.severity] for r in reactions if r.severity in SEVERITIES
        ]
        severity = max(severities, key=list(SEVERITIES.values()).index, default=None)
        when = allergy.onset_date_time or allergy.onset_string
        self.answers.add_group_row(
            DRUG_ALLERGIES,
            {
                DRUG: allergy.code.label,
                REACTION: manifestations,
                SEVERITY: severity,
                DRUG_ALLERGY_DETAILS: joined(
                    clinical.capitalize() if clinical != "active" else None,
                    f"Since {when}" if when else None,
                    *(r.description for r in reactions),
                    *(note_text(r.note) for r in reactions),
                    note_text(allergy.note),
                ),
            },
        )

    def medication_statement(self, entry: fhir.Entry) -> None:
        statement = fhir.MedicationStatement.model_validate(entry.resource)
        code = full_code(statement.medication.concept, MEDICATION_VALUESET)
        dosage = joined(*(d.text for d in statement.dosage))
        reasons = ", ".join(r.concept.label for r in statement.reason)
        note = brand_note(
            statement.medication.concept,
            code,
            joined(f"Reason: {reasons}" if reasons else None, note_text(statement.note))
            or None,
        )
        if code is None:
            self.answers.add_note(
                self.question_text(MEDICATION_HISTORY),
                joined(statement.medication.concept.label, dosage, note),
            )
            return
        self.answers.add_row(
            MEDICATION_HISTORY,
            {
                "status": care_status(statement.status, STATEMENT_STATUSES, "active"),
                "medication": code,
                "dosage_text": dosage,
                "information_source": "patient",
                "note": note,
                "encounter": self.encounter_id,
            },
        )

    def medication_request(self, entry: fhir.Entry) -> None:
        request = fhir.MedicationRequest.model_validate(entry.resource)
        dosage = (
            request.dosage_instruction[0]
            if request.dosage_instruction
            else fhir.Dosage()
        )
        code = full_code(request.medication.concept, MEDICATION_VALUESET)
        note = brand_note(request.medication.concept, code, note_text(request.note))
        if code is None:
            self.answers.add_note(
                self.question_text(PRESCRIBED_MEDICATIONS),
                joined(request.medication.concept.label, dosage.text, note),
            )
            return
        self.answers.add_row(
            PRESCRIBED_MEDICATIONS,
            {
                "do_not_perform": False,
                "dosage_instruction": [checked_dosage(dosage)],
                "medication": code,
                "status": care_status(request.status, REQUEST_STATUSES, "active"),
                "intent": care_status(request.intent, REQUEST_INTENTS, "order"),
                "priority": "routine",
                "category": "inpatient"
                if self.encounter.encounter_class == "imp"
                else "outpatient",
                "authored_on": self.authored_on,
                "requester": self.requester,
                "note": note,
                "encounter": self.encounter_id,
                "dirty": True,
            },
        )

    def service_request(self, entry: fhir.Entry) -> None:
        """An order becomes a structured row only through a facility ActivityDefinition with its code."""
        order = fhir.ServiceRequest.model_validate(entry.resource)
        title = order.code.concept.label
        note = note_text(order.note)
        code = full_code(order.code.concept, PROCEDURE_VALUESET)
        definition = activity_definition(self.encounter, code) if code else None
        if definition is None and code:
            definition = parent_definition(self.encounter, code)
            if definition is not None:
                # Filed as the facility's broader test; the note keeps what was ordered.
                note = joined(f"Ordered as: {title}", note)
        if definition is None:
            snomed = {c.code for cat in order.category for c in cat.coding}
            heading = (
                "Investigation advice"
                if snomed & SNOMED_INVESTIGATIONS
                else "Procedure advice"
            )
            self.answers.add_note(heading, joined(title, note))
            return
        link_id = (
            PRESCRIBED_INVESTIGATIONS
            if definition.classification in INVESTIGATION_CLASSES
            else PRESCRIBED_PROCEDURES
        )
        self.answers.add_row(
            link_id,
            {
                "activity_definition": definition.slug,
                "encounter": self.encounter_id,
                "service_request": {
                    "title": definition.title,
                    "status": "active",
                    "intent": "order",
                    "priority": "routine",
                    "category": definition.classification,
                    "do_not_perform": False,
                    "note": note,
                    "code": definition.code,
                    "body_site": definition.body_site,
                    "occurance": None,
                    "patient_instruction": None,
                    "requester": self.requester,
                    "locations": [
                        str(i)
                        for i in FacilityLocation.objects.filter(
                            id__in=definition.locations
                        ).values_list("external_id", flat=True)
                    ],
                },
            },
        )

    def observation(self, entry: fhir.Entry) -> None:
        observation = fhir.Observation.model_validate(entry.resource)
        category = next(
            (c.first_code for c in observation.category if c.first_code), None
        )
        match category:
            case "symptom":
                self.clinical_row(
                    SYMPTOMS,
                    "symptom",
                    observation.code,
                    category="problem_list_item",
                    clinical="active",
                    verification="confirmed",
                    onset=None,
                    note=note_text(observation.note),
                )
            case "vital-signs":
                if not self.vital(observation):
                    self.answers.add_note("Vital signs", observation_text(observation))
            case "exam":
                if is_absent(observation):
                    # A symptom the patient denies is a review-of-systems negative, not an exam finding.
                    self.answers.add_text(
                        REVIEW_OF_SYSTEMS, f"No {lower_first(finding(observation))}"
                    )
                else:
                    self.answers.add_text(
                        PHYSICAL_EXAMINATION, observation_text(observation)
                    )
            case "laboratory":
                self.answers.add_text(LAB_RESULTS, observation_text(observation))
            case "social-history":
                self.social_history(observation)
            case _:
                self.answers.add_note("Observation", observation_text(observation))

    def social_history(self, observation: fhir.Observation) -> None:
        """A habit fills its Current / Former / Never choice when the value says so clearly; the rest goes to its details."""
        habit = habit_of(observation)
        if habit is None:
            label = observation.code.label or "Social history"
            if self.heading_question(label):
                self.add_heading_text(label, observation_value(observation) or label)
            else:
                self.answers.add_note("Social history", observation_text(observation))
            return
        status = habit_status(observation)
        value = observation_value(observation)
        unclear = value if value and status is None else None
        if status and habit.status not in self.answers.texts:
            self.answers.add_text(habit.status, status)
        details = joined(unclear, note_text(observation.note))
        self.answers.add_text(habit.details, details or None)

    def vital(self, observation: fhir.Observation) -> bool:
        """Fills the vital-sign number it matches by LOINC code or name; False when it cannot do so safely."""
        codes = {c.code for c in observation.code.coding if c.code}
        name = normalized(observation.code.label)
        if codes & BLOOD_PRESSURE_LOINC or name in BLOOD_PRESSURE_NAMES:
            match = BLOOD_PRESSURE_TEXT.match(observation.value_string or "")
            if not match:
                return self.blood_pressure_components(observation)
            self.answers.numbers[SYSTOLIC] = int(match.group(1))
            self.answers.numbers[DIASTOLIC] = int(match.group(2))
            return True
        spec = next((v for v in VITALS if codes & v.loinc or name in v.names), None)
        quantity = observation.value_quantity
        if spec is None or quantity is None or quantity.value is None:
            return False
        value, unit = quantity.value, unit_of(quantity)
        if spec.link_id == TEMPERATURE and unit in FAHRENHEIT_UNITS:
            value, unit = round((value - 32) * 5 / 9, 1), "cel"
        if unit and unit not in spec.units:
            return False
        self.answers.numbers[spec.link_id] = int(value) if spec.integer else value
        return True

    def blood_pressure_components(self, observation: fhir.Observation) -> bool:
        """Standard FHIR blood pressure: systolic and diastolic as components, both needed."""
        values = {}
        for component in observation.component:
            quantity = component.value_quantity
            if quantity is None or quantity.value is None:
                continue
            for coding in component.code.coding:
                if coding.code in (SYSTOLIC_LOINC, DIASTOLIC_LOINC):
                    values[coding.code] = quantity.value
        if len(values) != 2:
            return False
        self.answers.numbers[SYSTOLIC] = values[SYSTOLIC_LOINC]
        self.answers.numbers[DIASTOLIC] = values[DIASTOLIC_LOINC]
        return True

    def family_history(self, entry: fhir.Entry) -> None:
        history = fhir.FamilyMemberHistory.model_validate(entry.resource)
        relation = history.relationship.label if history.relationship else "relative"
        conditions = "; ".join(c.code.label for c in history.condition)
        self.answers.add_text(
            FAMILY_HISTORY, joined(f"{relation}: {conditions}", note_text(history.note))
        )

    def immunization(self, entry: fhir.Entry) -> None:
        immunization = fhir.Immunization.model_validate(entry.resource)
        when = immunization.occurrence_date_time or immunization.occurrence_string
        self.answers.add_text(
            VACCINATION_HISTORY,
            joined(
                immunization.vaccine_code.label,
                f"when: {when}" if when else None,
                note_text(immunization.note),
            ),
        )

    def procedure(self, entry: fhir.Entry) -> None:
        procedure = fhir.Procedure.model_validate(entry.resource)
        self.answers.add_text(
            PROCEDURES_PERFORMED,
            joined(procedure.code.label, note_text(procedure.note)),
        )

    def communication(self, entry: fhir.Entry) -> None:
        communication = fhir.Communication.model_validate(entry.resource)
        heading = heading_of(communication.category, "Notes")
        for payload in communication.payload:
            text = (
                payload.content_codeable_concept
                and payload.content_codeable_concept.label
            ) or payload.content_string
            self.add_heading_text(heading, text)

    def care_plan(self, entry: fhir.Entry) -> None:
        plan = fhir.CarePlan.model_validate(entry.resource)
        # vtt1's advice comes as care plans without a category, listed under its "Advice" section.
        self.add_heading_text(
            heading_of(plan.category, ADVICE_HEADING), plan.description
        )

    def appointment(self, entry: fhir.Entry) -> None:
        """vtt1 sends the follow-up as a proposed Appointment; it fills the Follow-up question as text."""
        resource = entry.resource
        when = follow_up_date(resource)
        text = joined(
            resource.get("description") or "Follow-up visit",
            f"on {when:%d %b %Y}" if when else None,
        )
        self.add_heading_text("Follow-up", text)

    def question_text(self, link_id: str) -> str:
        return (self.questions.get(link_id) or {}).get("text") or link_id


READERS = {
    "Condition": Builder.condition,
    "AllergyIntolerance": Builder.allergy,
    "MedicationStatement": Builder.medication_statement,
    "MedicationRequest": Builder.medication_request,
    "ServiceRequest": Builder.service_request,
    "Observation": Builder.observation,
    "FamilyMemberHistory": Builder.family_history,
    "Immunization": Builder.immunization,
    "Procedure": Builder.procedure,
    "Communication": Builder.communication,
    "CarePlan": Builder.care_plan,
    "Appointment": Builder.appointment,
}


def full_code(concept: fhir.CodeableConcept, valueset_slug: str) -> dict | None:
    """A coding CARE accepts on submit: the scribe's own code when the valueset holds it, else the
    valueset match for the text; None (the item goes to Notes) when neither gives system, code and display."""
    own = next((c for c in concept.coding if c.system and c.code), None)
    if own is not None:
        if in_valueset(valueset_slug, own.system, own.code):
            return {
                "system": own.system,
                "code": own.code,
                "display": own.display or concept.label,
            }
        if is_india_code(own.code):
            return india_generic(own.code, valueset_slug)
        logger.info(
            "vaarta code outside valueset, searching by text slug=%s system=%s code=%s reason=%s",
            valueset_slug,
            own.system,
            own.code,
            "code_not_in_valueset",
        )
    if not concept.label:
        return None
    code = code_from_text(valueset_slug, concept.label)
    if code.get("system") and code.get("code") and code.get("display"):
        return {
            "system": code["system"],
            "code": code["code"],
            "display": code["display"],
        }
    return None


def india_generic(code: str, valueset_slug: str) -> dict | None:
    """The International generic of an India brand, when it has one and CARE's valueset holds it.
    No text search: a brand name can match the wrong product."""
    generic = generic_for(code)
    if generic is None:
        logger.info(
            "vaarta india code to notes slug=%s code=%s reason=%s",
            valueset_slug,
            code,
            "no_exact_generic",
        )
        return None
    if not in_valueset(valueset_slug, SNOMED, generic):
        logger.info(
            "vaarta india code to notes slug=%s code=%s generic=%s reason=%s",
            valueset_slug,
            code,
            generic,
            "generic_not_in_valueset",
        )
        return None
    display = snomed_display(generic)
    if display is None:
        return None
    logger.info(
        "vaarta india code mapped slug=%s code=%s generic=%s",
        valueset_slug,
        code,
        generic,
    )
    return {"system": SNOMED, "code": generic, "display": display}


def snomed_display(code: str) -> str | None:
    try:
        return (
            CodeConceptResource()
            .filter(system=SNOMED, code=code)
            .get()["metadata"]["display"]
        )
    except (requests.RequestException, ValueError, KeyError):
        logger.warning(
            "terminology display lookup failed code=%s reason=%s",
            code,
            "display_lookup_failed",
            exc_info=True,
        )
        return None


def brand_note(
    concept: fhir.CodeableConcept, code: dict | None, note: str | None
) -> str | None:
    """Keeps the prescribed brand in the note when the row carries its generic."""
    own = next((c.code for c in concept.coding if c.code), None)
    if code is None or own is None or code["code"] == own or not concept.label:
        return note
    return joined(f"Prescribed as: {concept.label}", note)


def in_valueset(valueset_slug: str, system: str, code: str) -> bool:
    """Whether CARE's valueset holds the code: CARE rejects the submit otherwise."""
    valueset = ValueSet.objects.filter(slug=valueset_slug).first()
    if valueset is None:
        return False
    try:
        return bool(valueset.lookup(Coding(system=system, code=code)))
    except requests.RequestException:
        logger.warning(
            "terminology lookup failed slug=%s code=%s reason=%s",
            valueset_slug,
            code,
            "terminology_lookup_failed",
            exc_info=True,
        )
        return False


def checked_dosage(dosage: fhir.Dosage) -> dict:
    """CARE's dosage instruction, without a route CARE's route valueset does not hold."""
    instruction = dosage_instruction(dosage)
    route = instruction.get("route")
    if route and not (
        route.get("system")
        and route.get("code")
        and in_valueset(ROUTE_VALUESET, route["system"], route["code"])
    ):
        del instruction["route"]
    return instruction


def is_absent(observation: fhir.Observation) -> bool:
    concept = observation.value_codeable_concept
    if concept is None:
        return False
    return (
        any(c.code == ABSENT for c in concept.coding)
        or normalized(concept.label) == "absent"
    )


def finding(observation: fhir.Observation) -> str:
    return (observation.code.label or "finding").strip().rstrip(".")


def lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def observation_value(observation: fhir.Observation) -> str | None:
    concept = observation.value_codeable_concept
    return (concept.label if concept else None) or observation.value_string


def habit_of(observation: fhir.Observation) -> Habit | None:
    codes = {c.code for c in observation.code.coding if c.code}
    name = (observation.code.label or "").lower()
    return next(
        (h for h in HABITS if codes & h.codes or any(w in name for w in h.words)),
        None,
    )


def habit_status(observation: fhir.Observation) -> str | None:
    """Current / Former / Never from the value's code or one clear word, else from the code; None when unclear."""
    concept = observation.value_codeable_concept
    if concept is not None:
        for coding in concept.coding:
            if coding.code in HABIT_VALUE_CODES:
                return HABIT_VALUE_CODES[coding.code]
    value = normalized(observation_value(observation))
    if value in HABIT_VALUE_WORDS:
        return HABIT_VALUE_WORDS[value]
    if value:
        return None
    codes = [c.code for c in observation.code.coding if c.code in HABIT_CODE_STATUS]
    return HABIT_CODE_STATUS[codes[0]] if codes else None


def follow_up_date(appointment: dict) -> date | None:
    """The requested day, else the start's day; None when neither is a date."""
    periods = appointment.get("requestedPeriod") or [{}]
    for value in (periods[0].get("start"), appointment.get("start")):
        if isinstance(value, str):
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                continue
    return None


def onset(date_time: str | None, text: str | None) -> dict | None:
    if parsed := parse_datetime(date_time):
        return {"onset_datetime": parsed.isoformat()}
    if text or date_time:
        return {"onset_string": text or date_time}
    return None


def heading_of(category: list[fhir.CodeableConcept], default: str) -> str:
    return next((c.label for c in category if c.label), default)


def activity_definition(encounter: Encounter, code: dict) -> ActivityDefinition | None:
    return ActivityDefinition.objects.filter(
        facility=encounter.facility,
        status="active",
        latest=True,
        code__system=code["system"],
        code__code=code["code"],
    ).first()


def parent_definition(encounter: Encounter, code: dict) -> ActivityDefinition | None:
    """The one facility test whose code the ordered code is a kind of; None when none or several are."""
    if code["system"] != SNOMED:
        return None
    candidates = [
        definition
        for definition in ActivityDefinition.objects.filter(
            facility=encounter.facility,
            status="active",
            latest=True,
            code__system=SNOMED,
        )
        if definition.code.get("code") not in BROAD_PROCEDURES
    ]
    matches = [d for d in candidates if is_kind_of(code["code"], d.code["code"])]
    if len(matches) == 1:
        logger.info(
            "vaarta order matched a broader facility test code=%s definition=%s",
            code["code"],
            matches[0].external_id,
        )
        return matches[0]
    if len(matches) > 1:
        logger.info(
            "vaarta order to notes code=%s candidates=%s reason=%s",
            code["code"],
            len(matches),
            "several_parent_tests",
        )
    return None


def is_kind_of(code: str, parent: str) -> bool:
    """Whether SNOMED says code is parent or one of its descendants, asked of CARE's terminology server."""
    try:
        return bool(
            ValueSetResource()
            .filter(
                include=[
                    {
                        "system": SNOMED,
                        "filter": [
                            {"property": "concept", "op": "is-a", "value": parent}
                        ],
                    }
                ]
            )
            .lookup(Coding(system=SNOMED, code=code))
        )
    except (requests.RequestException, ValueError):
        logger.warning(
            "terminology is-a check failed code=%s parent=%s reason=%s",
            code,
            parent,
            "is_a_lookup_failed",
            exc_info=True,
        )
        return False


def section_codes(bundle: fhir.Bundle) -> dict[str, str]:
    """Each Composition section's code (or title) by the references it lists."""
    found = {}

    def walk(sections: list[fhir.CompositionSection]) -> None:
        for section in sections:
            key = (section.code and section.code.first_code) or normalized(
                section.title
            )
            for ref in section.entry:
                if ref.reference:
                    found[ref.reference] = key
            walk(section.section)

    for entry in bundle.entry:
        if entry.resource.get("resourceType") == "Composition":
            walk(fhir.Composition.model_validate(entry.resource).section)
    return found


def build_answers(
    bundles: list[fhir.Bundle],
    encounter: Encounter,
    user: User,
    questionnaire: Questionnaire,
    authored_on: datetime,
) -> Answers:
    answers = Answers()
    builder = Builder(
        encounter=encounter,
        user=user,
        questions=questions_by_link_id(questionnaire.questions),
        answers=answers,
        authored_on=authored_on.isoformat(),
    )
    for bundle in bundles:
        builder.add_bundle(bundle)
    answers.add_text(PATIENT_NAME, encounter.patient.name.strip())
    age, answers.age_source = patient_age(encounter, bundles, authored_on.date())
    if age is not None:
        answers.numbers[AGE] = age
    return answers


def patient_age(
    encounter: Encounter, bundles: list[fhir.Bundle], on: date
) -> tuple[int | None, str | None]:
    """Age in years on the consultation day: CARE's own record first, the scribe's birthDate otherwise."""
    patient = encounter.patient
    if patient.date_of_birth:
        return years_between(patient.date_of_birth, on), "care_date_of_birth"
    if patient.year_of_birth:
        return plausible(on.year - patient.year_of_birth), "care_year_of_birth"
    for bundle in bundles:
        for entry in bundle.entry:
            if entry.resource.get("resourceType") != "Patient":
                continue
            age = age_from_birth_date(entry.resource.get("birthDate"), on)
            if age is not None:
                return age, "vaarta_birth_date"
    return None, None


def age_from_birth_date(value: object, on: date) -> int | None:
    """FHIR birthDate is YYYY, YYYY-MM or YYYY-MM-DD; a missing month or day counts from its start, as CARE does."""
    match = BIRTH_DATE.match(value) if isinstance(value, str) else None
    if match is None:
        return None
    year, month, day = (int(g) if g else 1 for g in match.groups())
    try:
        return years_between(date(year, month, day), on)
    except ValueError:
        return None


def years_between(born: date, on: date) -> int | None:
    before_birthday = (on.month, on.day) < (born.month, born.day)
    return plausible(on.year - born.year - before_birthday)


def plausible(age: int) -> int | None:
    return age if 0 <= age <= MAX_AGE else None


def draft_responses(
    answers: Answers, questionnaire: Questionnaire
) -> tuple[list[dict], int]:
    """The form's answer list; returns (responses, answers the questionnaire has no question for)."""
    questions = questions_by_link_id(questionnaire.questions)
    responses, unmatched = [], 0

    def response(link_id: str, values: list[dict]) -> None:
        nonlocal unmatched
        question = questions.get(link_id)
        if question is None:
            unmatched += 1
            return
        responses.append(
            {
                "question_id": question["id"],
                "link_id": link_id,
                "structured_type": question.get("structured_type") or None,
                "values": values,
            }
        )

    for link_id, rows in answers.rows.items():
        structured_type = (questions.get(link_id) or {}).get("structured_type")
        response(link_id, [{"type": structured_type, "value": rows}])
    for link_id, lines in answers.texts.items():
        response(link_id, [{"type": "string", "value": "\n".join(lines)}])
    for link_id, number in answers.numbers.items():
        response(link_id, [{"type": "number", "value": number}])
    for link_id, rows in answers.groups.items():
        response(link_id, [])
        if group := questions.get(link_id):
            fields = questions_by_link_id(group.get("questions") or [])
            responses[-1]["sub_results"] = [group_row(fields, row) for row in rows]
    return responses, unmatched


def group_row(fields: dict[str, dict], row: dict[str, str]) -> list[dict]:
    """One entry of a repeating group, the shape CARE's form keeps in sub_results."""
    return [
        {
            "question_id": fields[link_id]["id"],
            "link_id": link_id,
            "structured_type": None,
            "values": [{"type": "string", "value": text}],
        }
        for link_id, text in row.items()
        if link_id in fields
    ]


def save_draft(
    questionnaire: Questionnaire,
    encounter: Encounter,
    user: User,
    responses: list[dict],
) -> FormSubmission:
    return FormSubmission.objects.create(
        questionnaire=questionnaire,
        patient=encounter.patient,
        encounter=encounter,
        status="draft",
        response_dump={
            "questionnaireResponses": {
                "questionnaire": QuestionnaireReadSpec.serialize(
                    questionnaire
                ).to_json(),
                "responses": responses,
                "errors": [],
            }
        },
        created_by=user,
        updated_by=user,
    )
