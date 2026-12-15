"""A Vaarta FHIR bundle as answers to the nha_vtt_v2 questionnaire (VAARTA_QUESTIONNAIRE), saved as a CARE draft the doctor reviews and submits.

Nothing here writes a clinical record: CARE files the records when the doctor submits the draft.
The draft is the shape CARE's own form saves (`response_dump.questionnaireResponses`), so the form's
`?continue_draft=` opens it.
"""

import html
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
    SYMPTOM_VALUESET,
    code_from_text,
)
from care_scribe.ingest.text import joined
from care_scribe.snomed_in import generic_for, is_india_code

logger = logging.getLogger(__name__)

ROUTE_VALUESET = "system-route"
PROCEDURE_RECORD_VALUESET = "system-procedure-code"


class Field(str):
    """A form question: its title, plus the codes that identify it whatever its title or link id.

    structured_type is the CARE record the question files (a FHIR resource type); code is the LOINC
    code on the question. Together they are unique on the form. See find_field for the order.
    """

    code: str | None
    structured_type: str | None

    def __new__(cls, title: str, code: str | None = None, structured_type=None):
        self = super().__new__(cls, title)
        self.code = code
        self.structured_type = structured_type
        return self


REVIEW_OF_SYSTEMS = Field("Review of Systems", "10187-3")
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
        Field("Tobacco Chewing"),
        Field("Tobacco Chewing Details"),
        frozenset({"81703003"}),
        ("chew", "gutka", "gutkha", "paan", "khaini"),
    ),
    Habit(
        Field("Smoking", "72166-2"),
        Field("Smoking Details", "11367-0"),
        frozenset({"77176002", "8517006", "266919005"}),
        ("smok", "cigar", "bidi", "beedi"),
    ),
    Habit(
        Field("Alcohol", "11331-6"),
        Field("Alcohol Details", "11330-8"),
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

# Filled from CARE's own patient and encounter, so they carry no clinical code.
PATIENT_NAME = Field("Patient Demographics > Name")
AGE = Field("Patient Demographics > Age (years)")
DATE_OF_BIRTH = Field("Patient Demographics > Date of Birth")
GENDER = Field("Patient Demographics > Gender")
CONTACT = Field("Patient Demographics > Contact")
VISIT_TIME = Field("Visit Information > Visit Date/Time")
VISIT_TYPE = Field("Visit Information > Visit Type")
GENDERS = {"male": "Male", "female": "Female"}
VISIT_TYPES = {"first visit": "First visit", "follow up": "Follow-up"}
BIRTH_DATE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")
MAX_AGE = 150
SNOMED = "http://snomed.info/sct"

CHIEF_COMPLAINT = Field("Chief Complaint", "10154-3", structured_type="symptom")
SYMPTOMS = Field("Symptoms", "75325-1", structured_type="symptom")
PAST_MEDICAL_HISTORY = Field(
    "Past Medical History", "11348-0", structured_type="diagnosis"
)
MEDICATION_HISTORY = Field(
    "Medication History", "10160-0", structured_type="medication_statement"
)
ALLERGIES = Field("Allergies", "48765-2", structured_type="allergy_intolerance")
FAMILY_HISTORY = Field("Family History", "10157-6")
VACCINATION_HISTORY = Field("Vaccination History", "11369-6")
PHYSICAL_EXAMINATION = Field("Physical Examination", "29545-1")
LAB_RESULTS = Field("Laboratory/Diagnostic Results", "30954-2")
ASSESSMENT = Field("Assessment", "51848-0", structured_type="diagnosis")
PRESCRIBED_MEDICATIONS = Field(
    "Prescribed Medications", "29551-9", structured_type="medication_request"
)
PRESCRIBED_INVESTIGATIONS = Field(
    "Prescribed Investigations", structured_type="service_request"
)
PRESCRIBED_PROCEDURES = Field(
    "Prescribed Procedures", structured_type="service_request"
)
PROCEDURES_PERFORMED = Field(
    "Procedures Performed", "29554-3", structured_type="procedure"
)
NOTES = Field("Notes", "48767-8")
TRAVEL_HISTORY = Field("Travel History", "10182-4")
TRAVEL_WORDS = re.compile(r"\b(travel\w*|visited|trip)\b", re.I)

ADMISSION = Field("IP Admission > Admission Recommended")
ADMISSION_NOTES = Field("IP Admission > Admission Notes")
ADMISSION_HEADINGS = {"ip admission", "admission"}
NEGATED = re.compile(r"^\s*(no|not|none|nil)\b", re.I)

# A repeating group, one row per referral.
REFERRAL = Field("Referral", "57133-1")
REFERRAL_HEADINGS = {"referral", "referrals"}
# "Referral: <doctor> — <specialty> — <reason>", as vtt1 writes one.
REFERRAL_PREFIX = re.compile(r"^\s*referral\s*:\s*", re.I)
REFERRAL_TITLE = re.compile(r"^\s*referral\s+to\s+", re.I)
REFERRAL_SEPARATOR = re.compile(r"\s+[—–]\s+")

# A repeating group, one row per drug or drug class; its fields are found inside the group.
DRUG_ALLERGIES = Field("Drug Allergies", "52472-8")
DRUG = "Drug / Drug Class"
REACTION = "Reaction"
SEVERITY = "Severity"
DRUG_ALLERGY_DETAILS = "Details"
# Record types with one question each. The others have two (Assessment and Past Medical History
# are both diagnoses), so the one left on a form is not a safe stand-in for the other.
SINGLE_QUESTION_TYPES = {
    "allergy_intolerance",
    "medication_request",
    "medication_statement",
    "procedure",
}
# FHIR reaction severity to the form's choices; anything else leaves the choice for the doctor.
SEVERITIES = {"mild": "Mild", "moderate": "Moderate", "severe": "Severe"}

# ABDM OPConsult Composition section codes (SNOMED).
CHIEF_COMPLAINTS_SECTION = "422843007"
MEDICAL_HISTORY_SECTION = "371529009"

# Headings that name a question in other words than its title.
HEADING_ALIASES = {
    "advices": "advice",
    "history of present illness": "narrative",
    "substance use": "other substance use",
}

INVESTIGATION_CLASSES = {"laboratory", "imaging"}
# Laboratory procedure, imaging, and the diagnostic procedure vtt1 puts on lab orders.
SNOMED_INVESTIGATIONS = {"108252007", "363679005", "103693007"}
# Patient referral, the category vtt1 puts on a referral's ServiceRequest.
SNOMED_REFERRAL = "3457005"

PROCEDURE_STATUSES = {
    "completed",
    "not_done",
    "stopped",
    "unknown",
    "entered_in_error",
}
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
ALLERGY_TO = re.compile(r"^\s*allerg(y|ic) to\s+", re.I)


@dataclass(frozen=True)
class Vital:
    key: str
    loinc: frozenset[str]
    names: frozenset[str]
    units: frozenset[str]
    integer: bool = False


def vital(key, loinc, names, units, integer=False) -> Vital:
    return Vital(key, frozenset(loinc), frozenset(names), frozenset(units), integer)


TEMPERATURE = Field("Body Temperature (Cel)", "8310-5")
SYSTOLIC = Field("Systolic Blood Pressure (mm[Hg])", "8480-6")
DIASTOLIC = Field("Diastolic Blood Pressure (mm[Hg])", "8462-4")
FAHRENHEIT_UNITS = {"[degf]", "°f", "f", "degf"}
VITALS = [
    vital(
        TEMPERATURE,
        {"8310-5", "8331-1"},
        {"temperature", "body temperature"},
        {"cel", "°c", "c", "degc"},
    ),
    vital(
        Field("Pulse Rate (/min)", "8867-4"),
        {"8867-4"},
        {"pulse", "pulse rate", "heart rate"},
        {"/min", "bpm", "beats/min", "{beats}/min"},
    ),
    vital(
        Field("Respiratory Rate (/min)", "9279-1"),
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
        Field("Oxygen Saturation (%)", "59408-5"),
        {"59408-5", "2708-6"},
        {"spo2", "oxygen saturation", "o2 saturation"},
        {"%"},
    ),
    vital(
        Field("Height (cm)", "8302-2"), {"8302-2"}, {"height", "body height"}, {"cm"}
    ),
    vital(
        Field("Weight (kg)", "29463-7"), {"29463-7"}, {"weight", "body weight"}, {"kg"}
    ),
    vital(
        Field("BMI (kg/m2)", "39156-5"),
        {"39156-5"},
        {"bmi", "body mass index"},
        {"kg/m2", "kg/m²"},
    ),
    vital(
        Field("Pain Score (0-10)", "72514-3"),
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


def log_safe(value: object) -> str:
    """An id or code from the scribe as one short log token, so it cannot forge or break a line."""
    return re.sub(r"[^\w.:/-]+", "_", str(value or "none"))[:64]


def form_fields(questions: list[dict]) -> dict[str, dict]:
    """Every question the form keeps an answer for, under each key find_field looks up.

    Non-repeating groups are walked, not answered; a repeating group is one answer, its own
    questions found with form_fields(group["questions"]). A key two questions share is dropped,
    so an answer never lands in the wrong one of them.
    """
    fields: dict[str, dict] = {}
    shared: set[str] = set()

    def add(key: str, question: dict) -> None:
        if key in fields:
            shared.add(key)
        fields[key] = question

    def walk(items: list[dict], group: str | None) -> None:
        for question in items:
            if question.get("type") == "group" and not question.get("repeats"):
                walk(question.get("questions") or [], question.get("text"))
                continue
            structured_type = question.get("structured_type")
            if code := (question.get("code") or {}).get("code"):
                add(code_key(structured_type, code), question)
            if structured_type:
                add(code_key(structured_type, None), question)
            add(normalized(question.get("text")), question)
            if group:
                add(normalized(f"{group} > {question.get('text')}"), question)

    walk(questions, None)
    return {key: question for key, question in fields.items() if key not in shared}


def code_key(structured_type: str | None, code: str | None) -> str:
    return f"{structured_type or ''}|{code or ''}"


def find_field(fields: dict[str, dict], key: str) -> dict | None:
    """The question for a Field, see match_field."""
    return match_field(fields, key)[0]


def match_field(fields: dict[str, dict], key: str) -> tuple[dict | None, str]:
    """The question for a Field and how it was found: by structured type and code, else by title,
    else the only question of a record type that has just one. A plain string is a title. Never a
    question of another structured type, whose form component could not read the answer."""
    if not isinstance(key, Field):
        question = fields.get(normalized(key))
        return question, "title" if question else "not_found"
    keys = [(normalized(key), "title")]
    if key.code:
        found_by = "type_and_loinc" if key.structured_type else "loinc"
        keys.insert(0, (code_key(key.structured_type, key.code), found_by))
    if key.structured_type in SINGLE_QUESTION_TYPES:
        keys.append((code_key(key.structured_type, None), "only_question_of_type"))
    return next(
        (
            (fields[k], found_by)
            for k, found_by in keys
            if k in fields
            and (fields[k].get("structured_type") or None) == key.structured_type
        ),
        (None, "not_found"),
    )


@dataclass
class Answers:
    """Answers keyed by field title (see form_fields); draft_responses turns titles into questions."""

    rows: dict[str, list[dict]] = field(default_factory=dict)
    texts: dict[str, list[str]] = field(default_factory=dict)
    numbers: dict[str, float | int] = field(default_factory=dict)
    # Dates and yes/no answers, as {"type": "date" | "dateTime" | "boolean", "value": ...}.
    typed: dict[str, dict] = field(default_factory=dict)
    # A repeating group's rows: each row maps a field title inside the group to its text.
    groups: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    age_source: str | None = None
    # Each field an answer went to and, for one that fell back to Notes, why; read by log_mapping.
    filed: list[tuple[str, str | None]] = field(default_factory=list)

    def add_row(self, key: str, row: dict) -> None:
        self.rows.setdefault(key, []).append(row)
        self.filed.append((key, None))

    def add_number(self, key: str, number: float) -> None:
        self.numbers[key] = number
        self.filed.append((key, None))

    def add_typed(self, key: str, kind: str, value: object) -> None:
        self.typed[key] = {"type": kind, "value": value}
        self.filed.append((key, None))

    def add_group_row(self, key: str, row: dict[str, str | None]) -> None:
        filled = {title: text for title, text in row.items() if text}
        if filled:
            self.groups.setdefault(key, []).append(filled)
            self.filed.append((key, None))

    def add_text(
        self, key: str, text: str | None, *, reason: str | None = None
    ) -> None:
        if text:
            self.texts.setdefault(key, []).append(text)
            self.filed.append((key, reason))

    def add_note(self, heading: str, text: str | None, *, reason: str) -> None:
        """Notes is where an item goes when it has no better place; reason is a stable code for the log."""
        if text:
            self.add_text(NOTES, f"{heading}: {text}", reason=reason)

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
    """Reads one bundle's resources into Answers for the form's fields (form_fields)."""

    encounter: Encounter
    user: User
    fields: dict[str, dict]
    answers: Answers
    authored_on: str
    session_id: str = ""
    note_id: str = ""
    # How the current item's medicine got its code, for log_mapping.
    medicine_match: str = ""
    sections: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        self.encounter_id = str(self.encounter.external_id)
        self.requester = UserSpec.serialize(self.user).to_json()
        # Free-text fields a heading can name, by their own title.
        self.headings = {
            key: q["text"]
            for key, q in self.fields.items()
            if key == normalized(q.get("text")) and q.get("type") in ("text", "string")
        }

    def add_bundle(self, bundle: fhir.Bundle) -> None:
        self.sections = section_codes(bundle)
        # The ScribeDocument the note is saved as, where the item can be read; vtt1 sends no session id.
        self.note_id = str(bundle.document_id)
        for title, text in section_texts(bundle):
            start = len(self.answers.filed)
            self.add_heading_text(title, text)
            self.log_mapping("Composition[narrative]", bundle.id, start)
        for index, entry in enumerate(bundle.entry):
            resource_type = entry.resource.get("resourceType", "")
            if resource_type in IGNORED_RESOURCES | {"Organization", "Composition"}:
                continue
            reader = READERS.get(resource_type)
            source = f"{log_safe(resource_type)}[{self.kind_of(entry)}]"
            start = len(self.answers.filed)
            self.medicine_match = ""
            if reader is None:
                self.answers.skipped.append(resource_type)
                self.log_mapping(
                    source, entry.resource.get("id"), start, "unsupported_resource"
                )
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
            self.log_mapping(source, entry.resource.get("id"), start)

    def kind_of(self, entry: fhir.Entry) -> str:
        """What sorts an item among those of its resource type: its category codes, else its section."""
        categories = entry.resource.get("category")
        codes = []
        for category in categories if isinstance(categories, list) else [categories]:
            if isinstance(category, str):
                codes.append(category)
            elif isinstance(category, dict):
                codes += [
                    c["code"]
                    for c in category.get("coding") or []
                    if isinstance(c, dict) and c.get("code")
                ]
        if codes:
            return ",".join(log_safe(c) for c in codes)
        section = self.section_of(entry)
        return f"section:{log_safe(section)}" if section else "none"

    def log_mapping(
        self, source: str, item: object, start: int, reason: str = "nothing_to_file"
    ) -> None:
        """One line per question an item went to, as structured type + LOINC code.

        Never the item's own code, name or text: beside the encounter id they say what the patient has.
        """
        context = f"{self.medicine_match} " if self.medicine_match else ""
        context += (
            f"step=map_item item={log_safe(item)} note_id={self.note_id} "
            f"session_id={log_safe(self.session_id)} "
            f"user_id={self.user.external_id} encounter_id={self.encounter_id} "
            f"facility_id={self.encounter.facility.external_id}"
        )
        # An item can add several lines to one question; that is one mapping.
        filed = list(dict.fromkeys(self.answers.filed[start:]))
        if not filed:
            logger.info(
                "vaarta skipped %s -> none status=skipped reason=%s %s",
                source,
                reason,
                context,
            )
        for key, why in filed:
            question, found_by = match_field(self.fields, key)
            if question is None:
                # draft_responses puts the content in Notes.
                question, why = find_field(self.fields, NOTES) or {}, "field_not_found"
            logger.info(
                'vaarta mapped %s -> %s+%s "%s" found_by=%s status=%s%s %s',
                source,
                question.get("structured_type") or "none",
                (question.get("code") or {}).get("code") or "none",
                question.get("text") or "none",
                found_by,
                "notes" if why else "mapped",
                f" reason={why}" if why else "",
                context,
            )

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
        if normalized(heading) in REFERRAL_HEADINGS:
            self.referral(text)
            return
        if normalized(heading) in ADMISSION_HEADINGS and text:
            if not NEGATED.match(text):
                # The form shows Admission Notes only once admission is recommended.
                self.answers.add_typed(ADMISSION, "boolean", True)
                self.answers.add_text(ADMISSION_NOTES, text)
                return
        if key := self.heading_question(heading):
            self.answers.add_text(key, text)
        else:
            self.answers.add_note(heading, text, reason="no_question_for_heading")

    def referral(self, text: str | None) -> None:
        """One Referral row; text that is not doctor, specialty and reason goes whole to Reason."""
        text = REFERRAL_PREFIX.sub("", text or "").strip()
        parts = REFERRAL_SEPARATOR.split(text, maxsplit=2)
        if len(parts) == 3:
            doctor, specialty, reason = parts
            row = {"Doctor": doctor, "Specialty": specialty, "Reason": reason}
        else:
            row = {"Reason": text}
        self.answers.add_group_row(REFERRAL, row)

    def referral_order(self, order: fhir.ServiceRequest) -> None:
        """One Referral row: performer, the specialty in "Referral to <specialty>", and the reason."""
        reasons = [r.concept.label for r in order.reason]
        self.answers.add_group_row(
            REFERRAL,
            {
                "Doctor": joined(*(p.display for p in order.performer)),
                "Specialty": REFERRAL_TITLE.sub("", order.code.concept.label).strip(),
                "Reason": "\n".join(t for t in (*reasons, note_text(order.note)) if t),
            },
        )

    # Readers, one per resource type.

    def condition(self, entry: fhir.Entry) -> None:
        condition = fhir.Condition.model_validate(entry.resource)
        categories = {c.code for cat in condition.category for c in cat.coding}
        section = self.section_of(entry)
        if "encounter-diagnosis" in categories:
            key, kind, category = ASSESSMENT, "diagnosis", "encounter_diagnosis"
        elif "problem-list-item" in categories or section == MEDICAL_HISTORY_SECTION:
            key, kind, category = (
                PAST_MEDICAL_HISTORY,
                "diagnosis",
                "chronic_condition",
            )
        elif section == CHIEF_COMPLAINTS_SECTION:
            key, kind, category = CHIEF_COMPLAINT, "symptom", "problem_list_item"
        else:
            self.answers.add_note(
                "Condition",
                joined(condition.code.label, note_text(condition.note)),
                reason="unknown_category",
            )
            return
        default_verification = (
            "unconfirmed" if category == "encounter_diagnosis" else "confirmed"
        )
        self.clinical_row(
            key,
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
        self, key, kind, concept, *, category, clinical, verification, onset, note
    ):
        """A symptom or diagnosis row, as CARE's form builds one; without a full code it goes to Notes,
        as does one CARE knows only by another name: "Fever" must not become "Q fever"."""
        valueset = symptom_valueset() if kind == "symptom" else CONDITION_VALUESET
        code = full_code(concept, valueset)
        if code is None or not is_exact(code, concept, concept.label):
            self.answers.add_note(
                self.question_text(key),
                joined(concept.label, note),
                reason="no_accepted_code",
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
        self.answers.add_row(key, row)

    def allergy(self, entry: fhir.Entry) -> None:
        allergy = fhir.AllergyIntolerance.model_validate(entry.resource)
        if "medication" in allergy.category:
            self.drug_allergy(allergy)
            return
        note = joined(reaction_text(allergy), note_text(allergy.note))
        if not self.allergy_row(allergy, note):
            self.answers.add_note(
                self.question_text(ALLERGIES),
                joined(allergy.code.label, note),
                reason="no_accepted_code",
            )

    def allergy_row(self, allergy: fhir.AllergyIntolerance, note: str) -> bool:
        """A row CARE files as an allergy record; False when the allergy has no code CARE accepts."""
        code = allergy_code(allergy)
        if code is None:
            return False
        label = allergy.code.label
        if normalized(label) != normalized(code["display"]):
            # The code may come from a text search: the doctor must see what was said.
            note = joined(f"Stated as: {label}", note)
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
        return True

    def drug_allergy(self, allergy: fhir.AllergyIntolerance) -> None:
        """A drug allergy is an allergy record, plus a Drug Allergies row for its reaction and severity.

        Without a code the group row alone carries it. One the scribe marks as not an allergy at
        all goes to Notes rather than into either list.
        """
        verification = care_status(
            allergy.verification_status, ALLERGY_VERIFICATION, "unconfirmed"
        )
        if verification in NOT_AN_ALLERGY:
            self.answers.add_note(
                "Drug allergy ruled out",
                joined(allergy.code.label, note_text(allergy.note)),
                reason="ruled_out",
            )
            return
        clinical = care_status(allergy.clinical_status, ALLERGY_CLINICAL, "active")
        when = allergy.onset_date_time or allergy.onset_string
        details = joined(
            f"Since {when}" if when else None,
            *(r.description for r in allergy.reaction),
            *(note_text(r.note) for r in allergy.reaction),
            note_text(allergy.note),
        )
        self.answers.add_group_row(
            DRUG_ALLERGIES,
            {
                DRUG: allergy.code.label,
                REACTION: manifestations(allergy),
                SEVERITY: worst_severity(allergy),
                # The group has no status field, so a status other than active says so here.
                DRUG_ALLERGY_DETAILS: joined(
                    clinical.capitalize() if clinical != "active" else None, details
                ),
            },
        )
        self.allergy_row(allergy, joined(reaction_text(allergy), details))

    def medication_statement(self, entry: fhir.Entry) -> None:
        statement = fhir.MedicationStatement.model_validate(entry.resource)
        code = full_code(statement.medication.concept, MEDICATION_VALUESET)
        self.medicine_match = medicine_match(statement.medication.concept, code)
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
                reason="no_accepted_code",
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
        self.medicine_match = medicine_match(request.medication.concept, code)
        note = brand_note(request.medication.concept, code, note_text(request.note))
        if code is None:
            self.answers.add_note(
                self.question_text(PRESCRIBED_MEDICATIONS),
                joined(request.medication.concept.label, dosage.text, note),
                reason="no_accepted_code",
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
        snomed = {c.code for cat in order.category for c in cat.coding}
        if SNOMED_REFERRAL in snomed:
            self.referral_order(order)
            return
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
            heading = (
                "Investigation advice"
                if snomed & SNOMED_INVESTIGATIONS
                else "Procedure advice"
            )
            self.answers.add_note(
                heading,
                joined(title, note),
                reason="no_facility_test" if code else "no_accepted_code",
            )
            return
        key = (
            PRESCRIBED_INVESTIGATIONS
            if definition.classification in INVESTIGATION_CLASSES
            else PRESCRIBED_PROCEDURES
        )
        self.answers.add_row(
            key,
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
                    self.answers.add_note(
                        "Vital signs",
                        observation_text(observation),
                        reason="vital_not_readable",
                    )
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
                self.answers.add_note(
                    "Observation",
                    observation_text(observation),
                    reason="unknown_category",
                )

    def social_history(self, observation: fhir.Observation) -> None:
        """A habit fills its Current / Former / Never choice when the value says so clearly; the rest goes to its details."""
        habit = habit_of(observation)
        if habit is None:
            label = observation.code.label or "Social history"
            if TRAVEL_WORDS.search(label):
                self.answers.add_text(TRAVEL_HISTORY, observation_text(observation))
                return
            if self.heading_question(label):
                self.add_heading_text(label, observation_value(observation) or label)
            else:
                self.answers.add_note(
                    "Social history",
                    observation_text(observation),
                    reason="no_question_for_heading",
                )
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
            self.answers.add_number(SYSTOLIC, int(match.group(1)))
            self.answers.add_number(DIASTOLIC, int(match.group(2)))
            return True
        spec = next((v for v in VITALS if codes & v.loinc or name in v.names), None)
        quantity = observation.value_quantity
        if spec is None or quantity is None or quantity.value is None:
            return False
        value, unit = quantity.value, unit_of(quantity)
        if spec.key == TEMPERATURE and unit in FAHRENHEIT_UNITS:
            value, unit = round((value - 32) * 5 / 9, 1), "cel"
        if unit and unit not in spec.units:
            return False
        self.answers.add_number(spec.key, int(value) if spec.integer else value)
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
        self.answers.add_number(SYSTOLIC, values[SYSTOLIC_LOINC])
        self.answers.add_number(DIASTOLIC, values[DIASTOLIC_LOINC])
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
        note = note_text(procedure.note)
        code = full_code(procedure.code, PROCEDURE_RECORD_VALUESET)
        label = procedure.code.label
        if code is None:
            self.answers.add_note(
                self.question_text(PROCEDURES_PERFORMED),
                joined(label, note),
                reason="no_accepted_code",
            )
            return
        if normalized(label) != normalized(code["display"]):
            note = joined(f"Stated as: {label}", note)
        self.answers.add_row(
            PROCEDURES_PERFORMED,
            {
                "status": care_status(
                    procedure.status, PROCEDURE_STATUSES, "completed"
                ),
                "category": [],
                "code": code,
                "occurrence": {},
                "body_site": [],
                "reason": [],
                "note": note,
                "encounter": self.encounter_id,
                "dirty": True,
            },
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

    def question_text(self, key: str) -> str:
        return (find_field(self.fields, key) or {}).get("text") or key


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


def is_exact(code: dict, concept: fhir.CodeableConcept, name: str | None) -> bool:
    """Whether full_code's answer is the scribe's own code or has that very name, not just the nearest match."""
    own = {c.code for c in concept.coding if c.code}
    return code["code"] in own or normalized(code["display"]) == normalized(name)


def symptom_valueset() -> str:
    """CARE 3.1 checks symptoms against a list of their own; before that the condition list held them."""
    if ValueSet.objects.filter(slug=SYMPTOM_VALUESET).exists():
        return SYMPTOM_VALUESET
    return CONDITION_VALUESET


def medicine_match(concept: fhir.CodeableConcept, code: dict | None) -> str:
    """For the log: the kind of code the scribe sent, and how full_code got from it to CARE's code.
    Never the code or the name, which say what the patient takes."""
    own = next((c for c in concept.coding if c.system and c.code), None)
    if own is None:
        sent = "none"
    elif is_india_code(own.code):
        sent = "snomed_india"
    else:
        sent = "snomed" if own.system == SNOMED else "other"
    if code is None:
        coded_by = "not_matched"
    elif own is not None and code["code"] == own.code:
        coded_by = "vaarta_code"
    else:
        coded_by = "brand_to_generic" if sent == "snomed_india" else "name_search"
    return f"vaarta_code={sent} coded_by={coded_by}"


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


def allergy_code(allergy: fhir.AllergyIntolerance) -> dict | None:
    """The substance, as CARE records an allergy; the scribe may name the finding instead
    ("Allergy to sulfonamide"). A drug is never guessed: only a substance of that exact name."""
    substance = ALLERGY_TO.sub("", allergy.code.label).strip()
    code = full_code(
        fhir.CodeableConcept(coding=allergy.code.coding, text=substance),
        ALLERGY_VALUESET,
    )
    if code is None or "medication" not in allergy.category:
        return code
    if is_exact(code, allergy.code, substance):
        return code
    own = {c.code for c in allergy.code.coding if c.code}
    logger.info(
        "vaarta drug allergy without a record code=%s reason=%s",
        next(iter(own), None),
        "no_exact_substance",
    )
    return None


def manifestations(allergy: fhir.AllergyIntolerance) -> str:
    return ", ".join(
        m.concept.label
        for r in allergy.reaction
        for m in r.manifestation
        if m.concept.label
    )


def worst_severity(allergy: fhir.AllergyIntolerance) -> str | None:
    """The most severe reaction the scribe names; an unknown word leaves the choice blank."""
    named = [
        SEVERITIES[r.severity] for r in allergy.reaction if r.severity in SEVERITIES
    ]
    return max(named, key=list(SEVERITIES.values()).index, default=None)


def reaction_text(allergy: fhir.AllergyIntolerance) -> str:
    """Reaction and severity as words: CARE's allergy record has no fields for them."""
    reaction, severity = manifestations(allergy), worst_severity(allergy)
    return joined(
        f"Reaction: {reaction}" if reaction else None,
        f"Severity: {severity}" if severity else None,
    )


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


def section_texts(bundle: fhir.Bundle) -> list[tuple[str, str]]:
    """Title and plain text of each Composition section that is only narrative, such as vtt1's
    History of Present Illness. A section with entries repeats what those resources say."""
    found = []

    def walk(sections: list[fhir.CompositionSection]) -> None:
        for section in sections:
            if section.text and not section.entry and not section.section:
                if text := plain_text(section.text.div):
                    found.append((section.title or "Notes", text))
            walk(section.section)

    for entry in bundle.entry:
        if entry.resource.get("resourceType") == "Composition":
            walk(fhir.Composition.model_validate(entry.resource).section)
    return found


def plain_text(div: str) -> str:
    """A FHIR narrative without its XHTML markup, one line per break or block."""
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr)>", "\n", div)
    lines = html.unescape(re.sub(r"<[^>]+>", "", text)).splitlines()
    return "\n".join(line.strip() for line in lines if line.strip())


def build_answers(
    bundles: list[fhir.Bundle],
    encounter: Encounter,
    user: User,
    questionnaire: Questionnaire,
    authored_on: datetime,
    session_id: str = "",
) -> Answers:
    answers = Answers()
    builder = Builder(
        encounter=encounter,
        user=user,
        fields=form_fields(questionnaire.questions),
        answers=answers,
        authored_on=authored_on.isoformat(),
        session_id=session_id,
    )
    for bundle in bundles:
        builder.add_bundle(bundle)
    answers.add_text(PATIENT_NAME, encounter.patient.name.strip())
    age, answers.age_source = patient_age(encounter, bundles, authored_on.date())
    if age is not None:
        answers.numbers[AGE] = age
    add_visit_details(answers, bundles, encounter)
    return answers


def add_visit_details(
    answers: Answers, bundles: list[fhir.Bundle], encounter: Encounter
) -> None:
    """Demographics and visit time from CARE's own records; only the visit type is the scribe's."""
    patient = encounter.patient
    if patient.date_of_birth:
        # A time without a zone, so the browser does not shift the day.
        answers.typed[DATE_OF_BIRTH] = {
            "type": "date",
            "value": f"{patient.date_of_birth.isoformat()}T00:00:00",
        }
    if patient.gender:
        answers.add_text(GENDER, GENDERS.get(patient.gender, "Other"))
    answers.add_text(CONTACT, patient.phone_number)
    if start := (encounter.period or {}).get("start"):
        answers.typed[VISIT_TIME] = {"type": "dateTime", "value": str(start)}
    for bundle in bundles:
        for entry in bundle.entry:
            if entry.resource.get("resourceType") != "Encounter":
                continue
            for kind in entry.resource.get("type") or []:
                label = fhir.CodeableConcept.model_validate(kind).label
                if visit_type := VISIT_TYPES.get(normalized(label)):
                    answers.texts[VISIT_TYPE] = [visit_type]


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
    """The form's answer list; returns (responses, field titles the form has no question for).

    Answers are keyed by field title. A title the current form lacks (renamed or removed) has its
    content written to Notes, so the doctor still sees it, and is logged with a stable reason.
    """
    fields = form_fields(questionnaire.questions)
    rows: dict[str, tuple[dict, list[dict]]] = {}
    texts: dict[str, tuple[dict, list[str]]] = {}
    numbers: dict[str, tuple[dict, float | int]] = {}
    groups: dict[str, tuple[dict, list[dict[str, str]]]] = {}
    orphans: list[str] = []
    unmatched = 0

    def question_for(key: str) -> dict | None:
        nonlocal unmatched
        question = find_field(fields, key)
        if question is None:
            unmatched += 1
            logger.warning(
                "vaarta draft field missing questionnaire=%s field=%s reason=%s",
                questionnaire.external_id,
                key,
                "field_not_found",
            )
        return question

    for key, found in answers.rows.items():
        if question := question_for(key):
            rows.setdefault(question["link_id"], (question, []))[1].extend(found)
        else:
            orphans += [f"{key}: {row_label(row)}" for row in found]
    for key, lines in answers.texts.items():
        if question := question_for(key):
            texts.setdefault(question["link_id"], (question, []))[1].extend(lines)
        else:
            orphans += [f"{key}: {line}" for line in lines]
    for key, number in answers.numbers.items():
        if question := question_for(key):
            numbers[question["link_id"]] = (question, number)
        else:
            orphans.append(f"{key}: {number}")
    typed: list[dict] = []
    for key, value in answers.typed.items():
        if question := question_for(key):
            typed.append(response(question, [value]))
    for key, found in answers.groups.items():
        if question := question_for(key):
            groups.setdefault(question["link_id"], (question, []))[1].extend(found)
        else:
            orphans += [f"{key}: {group_row_label(row)}" for row in found]
    group_responses = [
        group_response(question, found, questionnaire, orphans)
        for question, found in groups.values()
    ]
    if orphans:
        if notes := find_field(fields, NOTES):
            texts.setdefault(notes["link_id"], (notes, []))[1].extend(orphans)
        else:
            logger.warning(
                "vaarta draft answers dropped questionnaire=%s count=%s reason=%s",
                questionnaire.external_id,
                len(orphans),
                "notes_field_not_found",
            )

    responses = [
        response(question, [{"type": question.get("structured_type"), "value": found}])
        for question, found in rows.values()
    ]
    responses += [
        response(question, [{"type": "string", "value": "\n".join(lines)}])
        for question, lines in texts.values()
    ]
    responses += [
        response(question, [{"type": "number", "value": number}])
        for question, number in numbers.values()
    ]
    return responses + typed + group_responses, unmatched


def response(question: dict, values: list[dict]) -> dict:
    """One answer, the shape CARE's form keeps in a draft."""
    return {
        "question_id": question["id"],
        "link_id": question["link_id"],
        "structured_type": question.get("structured_type") or None,
        "values": values,
    }


def group_response(
    group: dict,
    found: list[dict[str, str]],
    questionnaire: Questionnaire,
    orphans: list[str],
) -> dict:
    """A repeating group: no values of its own, one sub_results row of answers per entry.

    A field the group lacks has its text added to orphans, for Notes."""
    fields = form_fields(group.get("questions") or [])
    sub_results = []
    for row in found:
        answers = []
        for title, text in row.items():
            question = find_field(fields, title)
            if question is None:
                key = f"{group.get('text')} > {title}"
                logger.warning(
                    "vaarta draft field missing questionnaire=%s field=%s reason=%s",
                    questionnaire.external_id,
                    key,
                    "field_not_found",
                )
                orphans.append(f"{key}: {text}")
                continue
            answers.append(response(question, [{"type": "string", "value": text}]))
        if answers:
            sub_results.append(answers)
    return {**response(group, []), "sub_results": sub_results}


def row_label(row: dict) -> str:
    """What a structured row is, for Notes when its field is gone."""
    for name in ("code", "medication"):
        if isinstance(row.get(name), dict) and row[name].get("display"):
            return row[name]["display"]
    return (row.get("service_request") or {}).get("title") or "entry"


def group_row_label(row: dict[str, str]) -> str:
    return "; ".join(f"{title}: {text}" for title, text in row.items())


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
