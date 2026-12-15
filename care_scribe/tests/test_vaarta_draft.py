import copy
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from care.emr.models import Questionnaire
from care.emr.models.activity_definition import ActivityDefinition
from care.emr.models.valueset import ValueSet
from care.utils.tests.base import CareAPITestBase
from model_bakery import baker

from care_scribe import vaarta_draft
from care_scribe.fhir import request as fhir
from care_scribe.vaarta_draft import (
    ADMISSION,
    ADMISSION_NOTES,
    ALLERGIES,
    AGE,
    ASSESSMENT,
    CHIEF_COMPLAINT,
    DRUG,
    DRUG_ALLERGIES,
    NOTES,
    PAST_MEDICAL_HISTORY,
    PATIENT_NAME,
    PRESCRIBED_INVESTIGATIONS,
    PRESCRIBED_MEDICATIONS,
    PROCEDURES_PERFORMED,
    REFERRAL,
    TRAVEL_HISTORY,
    Field,
    build_answers,
    draft_responses,
    find_field,
    form_fields,
    normalized,
    save_draft,
)

FOLLOW_UP = "Follow-up"
ADVICE = "Advice"
REVIEW_OF_SYSTEMS = "Review of Systems"
PHYSICAL_EXAMINATION = "Physical Examination"
SMOKING, SMOKING_DETAILS = "Smoking", "Smoking Details"
ALCOHOL, ALCOHOL_DETAILS = "Alcohol", "Alcohol Details"
TOBACCO_CHEWING = "Tobacco Chewing"
SYSTOLIC, DIASTOLIC = (
    "Systolic Blood Pressure (mm[Hg])",
    "Diastolic Blood Pressure (mm[Hg])",
)
FIXTURES = Path(__file__).parent / "fixtures"
BUNDLE = json.loads((FIXTURES / "fhir_bundle.json").read_text())
QUESTIONS = json.loads((FIXTURES / "nha_vtt_v2_questions.json").read_text())
SNOMED = "http://snomed.info/sct"
PUBLISHED = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)


def found(_valueset, _slug, text):
    """A terminology hit for every text, coded from the text itself."""
    return [SimpleNamespace(system=SNOMED, code=f"code-{text}", display=text)]


def medication_entry(**resource) -> dict:
    """The fixture's first prescription, with fields replaced."""
    entry = copy.deepcopy(
        next(
            e
            for e in BUNDLE["entry"]
            if e["resource"]["resourceType"] == "MedicationRequest"
        )
    )
    entry["resource"].update(resource)
    return entry


def bundle(*entries: dict) -> fhir.Bundle:
    return fhir.Bundle.model_validate(
        {"resourceType": "Bundle", "id": "doc-1", "entry": list(entries)}
    )


def drug_allergy(**resource) -> dict:
    """An R4 drug allergy, as vtt1 sends one, with fields replaced."""
    return {
        "resource": {
            "resourceType": "AllergyIntolerance",
            "id": "a-1",
            "category": ["medication"],
            "code": {"text": "Penicillins"},
            **resource,
        }
    }


def complaint(text: str, code: str) -> list[dict]:
    """A chief complaint as vtt1 sends one: a Condition listed by the chief complaints section."""
    return [
        {
            "resource": {
                "resourceType": "Composition",
                "section": [
                    {
                        "title": "Chief complaints",
                        "code": {"coding": [{"code": "422843007"}]},
                        "entry": [{"reference": "urn:uuid:c-1"}],
                    }
                ],
            }
        },
        {
            "fullUrl": "urn:uuid:c-1",
            "resource": {
                "resourceType": "Condition",
                "id": "c-1",
                "code": {"text": text, "coding": [{"system": SNOMED, "code": code}]},
            },
        },
    ]


def link_id(title: str) -> str:
    """The fixture form's link id for a field title."""
    return form_fields(QUESTIONS)[normalized(title)]["link_id"]


def text_of(responses: list[dict], title: str) -> str:
    response = next(r for r in responses if r["link_id"] == link_id(title))
    return response["values"][0]["value"]


def renumber(questions: list[dict]) -> None:
    """New ids and link ids throughout, as when the form is saved again as a new questionnaire."""
    for index, question in enumerate(questions):
        question["id"] = f"new-{question['id']}"
        question["link_id"] = f"Q_new{index}_{question['link_id']}"
        renumber(question.get("questions") or [])


def group(text: str, questions: list[dict]) -> dict:
    return {
        "id": text,
        "link_id": f"G_{text}",
        "text": text,
        "type": "group",
        "questions": questions,
    }


def field(text: str, link: str) -> dict:
    return {"id": link, "link_id": link, "text": text, "type": "string"}


@mock.patch("care_scribe.ingest.coding._search", side_effect=found)
class VaartaDraftTests(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.user = self.create_user()
        self.facility = self.create_facility(user=self.user)
        organization = self.create_facility_organization(facility=self.facility)
        self.encounter = self.create_encounter(
            patient=self.create_patient(),
            facility=self.facility,
            organization=organization,
            encounter_class="amb",
        )
        self.questionnaire = Questionnaire.objects.create(
            slug="nha_vtt_v2",
            title="Clinical Consultation Note",
            version="1.0",
            subject_type="encounter",
            status="active",
            questions=QUESTIONS,
            questions_hash="test",
        )
        lookup = mock.patch("care_scribe.vaarta_draft.in_valueset", return_value=True)
        self.in_valueset = lookup.start()
        self.addCleanup(lookup.stop)
        display = mock.patch(
            "care_scribe.vaarta_draft.snomed_display",
            return_value="Paracetamol 650 mg oral tablet",
        )
        display.start()
        self.addCleanup(display.stop)
        kind_of = mock.patch("care_scribe.vaarta_draft.is_kind_of", return_value=False)
        kind_of.start()
        self.addCleanup(kind_of.stop)

    def answers(self, *bundles):
        return build_answers(
            list(bundles) or [fhir.Bundle.model_validate(BUNDLE)],
            self.encounter,
            self.user,
            self.questionnaire,
            PUBLISHED,
        )

    def test_conditions_go_to_assessment_and_past_history(self, _search):
        answers = self.answers()

        assessment = answers.rows[ASSESSMENT]
        self.assertEqual(len(assessment), 6)
        self.assertEqual({r["category"] for r in assessment}, {"encounter_diagnosis"})
        self.assertEqual(
            assessment[0]["code"],
            {
                "system": SNOMED,
                "code": "code-Stable angina, exertional",
                "display": "Stable angina, exertional",
            },
        )
        self.assertEqual(assessment[0]["encounter"], str(self.encounter.external_id))
        history = answers.rows[PAST_MEDICAL_HISTORY]
        self.assertEqual(len(history), 9)
        self.assertEqual({r["category"] for r in history}, {"chronic_condition"})

    def test_condition_in_chief_complaints_section_is_a_chief_complaint(self, _search):
        answers = self.answers(
            bundle(
                {
                    "resource": {
                        "resourceType": "Composition",
                        "section": [
                            {
                                "title": "Chief complaints",
                                "code": {"coding": [{"code": "422843007"}]},
                                "entry": [{"reference": "urn:uuid:c1"}],
                            }
                        ],
                    }
                },
                {
                    "fullUrl": "urn:uuid:c1",
                    "resource": {
                        "resourceType": "Condition",
                        "code": {"text": "Fever"},
                    },
                },
            )
        )

        (row,) = answers.rows[CHIEF_COMPLAINT]
        self.assertEqual(row["code"]["display"], "Fever")
        self.assertEqual(row["category"], "problem_list_item")
        self.assertEqual(row["verification_status"], "confirmed")
        self.assertNotIn(NOTES, answers.texts)

    def test_section_reference_matches_the_resource_id_without_a_full_url(
        self, _search
    ):
        answers = self.answers(
            bundle(
                {
                    "resource": {
                        "resourceType": "Composition",
                        "section": [
                            {
                                "code": {"coding": [{"code": "422843007"}]},
                                "entry": [{"reference": "urn:uuid:c1"}],
                            }
                        ],
                    }
                },
                {
                    "resource": {
                        "resourceType": "Condition",
                        "id": "c1",
                        "code": {"text": "Fever"},
                    }
                },
            )
        )

        self.assertEqual(len(answers.rows[CHIEF_COMPLAINT]), 1)

    def test_complaint_is_checked_against_cares_symptom_list(self, _search):
        # CARE 3.1 keeps symptoms out of the condition list, and rejects one filed from it.
        ValueSet.objects.filter(slug="system-symptom-code").delete()
        ValueSet.objects.create(slug="system-symptom-code", name="Symptom")
        self.in_valueset.side_effect = lambda slug, *_: slug == "system-symptom-code"

        answers = self.answers(bundle(*complaint("Fever", "386661006")))

        self.assertEqual(
            answers.rows[CHIEF_COMPLAINT][0]["code"],
            {"system": SNOMED, "code": "386661006", "display": "Fever"},
        )

    def test_complaint_uses_the_condition_list_before_care_3_1(self, _search):
        ValueSet.objects.filter(slug="system-symptom-code").delete()
        self.in_valueset.side_effect = lambda slug, *_: slug == "system-condition-code"

        answers = self.answers(bundle(*complaint("Fever", "386661006")))

        self.assertEqual(answers.rows[CHIEF_COMPLAINT][0]["code"]["code"], "386661006")

    def test_diagnosis_is_checked_against_the_condition_list(self, _search):
        ValueSet.objects.filter(slug="system-symptom-code").delete()
        ValueSet.objects.create(slug="system-symptom-code", name="Symptom")
        self.in_valueset.side_effect = lambda slug, *_: slug == "system-condition-code"
        asthma = {
            "resource": {
                "resourceType": "Condition",
                "category": [{"coding": [{"code": "encounter-diagnosis"}]}],
                "code": {
                    "text": "Asthma",
                    "coding": [{"system": SNOMED, "code": "195967001"}],
                },
            }
        }

        answers = self.answers(bundle(asthma))

        self.assertEqual(answers.rows[ASSESSMENT][0]["code"]["code"], "195967001")

    def test_complaint_is_never_filed_as_a_near_match(self, search):
        self.in_valueset.return_value = False
        search.side_effect = None
        search.return_value = [
            SimpleNamespace(system=SNOMED, code="186788009", display="Q fever")
        ]

        answers = self.answers(bundle(*complaint("Fever", "386661006")))

        self.assertNotIn(CHIEF_COMPLAINT, answers.rows)
        self.assertIn("Chief Complaint: Fever", answers.texts[NOTES])

    def test_medications_are_prescription_rows_by_the_doctor(self, _search):
        rows = self.answers().rows[PRESCRIBED_MEDICATIONS]

        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0]["requester"]["id"], str(self.user.external_id))
        self.assertEqual(rows[0]["medication"]["system"], SNOMED)
        self.assertEqual(rows[0]["category"], "outpatient")
        self.assertEqual(rows[0]["authored_on"], PUBLISHED.isoformat())
        self.assertFalse(rows[0]["do_not_perform"])
        self.assertTrue(rows[0]["dosage_instruction"])

    def test_scribe_code_in_cares_valueset_is_kept(self, _search):
        coded = {"coding": [{"system": SNOMED, "code": "vaarta-1"}], "text": "Ecosprin"}

        (row,) = self.answers(
            bundle(medication_entry(medication={"concept": coded}))
        ).rows[PRESCRIBED_MEDICATIONS]

        self.assertEqual(
            row["medication"],
            {"system": SNOMED, "code": "vaarta-1", "display": "Ecosprin"},
        )
        _search.assert_not_called()

    def test_scribe_code_outside_cares_valueset_is_searched_by_name(self, _search):
        # CARE rejects the submit for a code its valueset lacks.
        self.in_valueset.return_value = False
        coded = {"coding": [{"system": SNOMED, "code": "vaarta-1"}], "text": "Ecosprin"}

        (row,) = self.answers(
            bundle(medication_entry(medication={"concept": coded}))
        ).rows[PRESCRIBED_MEDICATIONS]

        self.assertEqual(row["medication"]["code"], "code-Ecosprin")

    def test_india_brand_is_prescribed_as_its_international_generic(self, _search):
        self.in_valueset.side_effect = lambda _slug, _system, code: code == "370151002"
        dolo = {
            "coding": [{"system": SNOMED, "code": "1148541000189109"}],
            "text": "Dolo 650 mg oral tablet",
        }

        (row,) = self.answers(
            bundle(medication_entry(medication={"concept": dolo}))
        ).rows[PRESCRIBED_MEDICATIONS]

        self.assertEqual(
            row["medication"],
            {
                "system": SNOMED,
                "code": "370151002",
                "display": "Paracetamol 650 mg oral tablet",
            },
        )
        self.assertTrue(
            row["note"].startswith("Prescribed as: Dolo 650 mg oral tablet")
        )

    def test_india_brand_without_an_exact_generic_goes_to_notes_unsearched(
        self, _search
    ):
        self.in_valueset.return_value = False
        combo = {
            "coding": [{"system": SNOMED, "code": "2123061000189107"}],
            "text": "Maxclopar SP 100 mg + 325 mg + 15 mg oral tablet",
        }

        answers = self.answers(bundle(medication_entry(medication={"concept": combo})))

        self.assertNotIn(PRESCRIBED_MEDICATIONS, answers.rows)
        self.assertTrue(
            any(
                t.startswith("Prescribed Medications: Maxclopar SP")
                for t in answers.texts[NOTES]
            )
        )
        _search.assert_not_called()

    def test_route_outside_cares_valueset_is_dropped_and_the_text_kept(self, _search):
        self.in_valueset.side_effect = lambda slug, *_: slug != "system-route"

        (row,) = self.answers(bundle(medication_entry())).rows[PRESCRIBED_MEDICATIONS]

        (instruction,) = row["dosage_instruction"]
        self.assertNotIn("route", instruction)
        self.assertEqual(instruction["text"], "1 tablet, once daily at night, lifelong")

    def test_allergy_needs_the_doctor_to_assess_criticality(self, _search):
        food = drug_allergy(category=["food"], code={"text": "Peanuts"})

        (row,) = self.answers(bundle(food)).rows[ALLERGIES]

        self.assertEqual(row["category"], "food")
        self.assertEqual(row["criticality"], "unable_to_assess")

    def test_inactive_drug_allergy_says_so_in_details(self, _search):
        # The fixture's penicillin allergy is inactive: the group has no status field, so Details carries it.
        answers = self.answers()

        (row,) = answers.rows[ALLERGIES]
        self.assertEqual(row["clinical_status"], "inactive")
        self.assertEqual(
            answers.groups[DRUG_ALLERGIES],
            [
                {
                    "Drug / Drug Class": "Penicillins",
                    "Details": "Inactive, Denied; Tolerated Augmentin previously",
                }
            ],
        )

    def test_refuted_drug_allergy_goes_to_notes_not_the_list(self, _search):
        refuted = drug_allergy(
            verificationStatus={"coding": [{"code": "refuted"}]},
            note=[{"text": "Took amoxicillin without reaction"}],
        )

        answers = self.answers(bundle(refuted))

        self.assertNotIn(DRUG_ALLERGIES, answers.groups)
        self.assertIn(
            "Drug allergy ruled out: Penicillins, Took amoxicillin without reaction",
            answers.texts[NOTES],
        )

    def test_vitals_fill_the_numbers_and_fahrenheit_becomes_celsius(self, _search):
        numbers = self.answers().numbers

        self.assertEqual(numbers["Body Temperature (Cel)"], 36.9)  # 98.4 °F
        self.assertEqual(numbers["Pulse Rate (/min)"], 88.0)
        self.assertEqual(
            (
                numbers["Systolic Blood Pressure (mm[Hg])"],
                numbers["Diastolic Blood Pressure (mm[Hg])"],
            ),
            (150, 94),
        )
        self.assertEqual(numbers["Oxygen Saturation (%)"], 97.0)
        self.assertEqual(numbers["Pain Score (0-10)"], 0)
        self.assertIsInstance(numbers["Pain Score (0-10)"], int)

    def test_vital_in_an_unknown_unit_goes_to_notes(self, _search):
        answers = self.answers(
            bundle(
                {
                    "resource": {
                        "resourceType": "Observation",
                        "category": [{"coding": [{"code": "vital-signs"}]}],
                        "code": {"text": "Weight"},
                        "valueQuantity": {"value": 180, "unit": "lb"},
                    }
                }
            )
        )
        self.assertEqual(answers.numbers, {})
        self.assertEqual(answers.texts[NOTES], ["Vital signs: Weight, 180"])

    def test_headings_fill_the_question_with_that_text(self, _search):
        texts = self.answers().texts

        self.assertEqual(len(texts["Advice"]), 7)  # Advice
        self.assertEqual(len(texts["Follow-up"]), 3)  # Follow-up
        self.assertEqual(len(texts["Review of Systems"]), 7)  # Review of Systems
        self.assertEqual(
            len(texts["Prescribed Vaccinations"]), 2
        )  # Prescribed Vaccinations
        notes = texts[NOTES]
        self.assertFalse(any(t.startswith("Referral: ") for t in notes))
        self.assertEqual(len(texts["Narrative"]), 1)  # History of Present Illness

    def test_order_without_an_activity_definition_goes_to_notes(self, _search):
        answers = self.answers()

        self.assertNotIn(PRESCRIBED_INVESTIGATIONS, answers.rows)
        self.assertTrue(
            any(
                t.startswith("Investigation advice: Treadmill test (TMT),")
                for t in answers.texts[NOTES]
            )
        )

    def test_vtt1_diagnostic_procedure_order_is_investigation_advice(self, _search):
        order = {
            "resource": {
                "resourceType": "ServiceRequest",
                "id": "sr-1",
                "status": "active",
                "intent": "order",
                "subject": {"reference": "urn:uuid:p"},
                "category": [{"coding": [{"system": SNOMED, "code": "103693007"}]}],
                "code": {
                    "text": "White blood cell count",
                    "coding": [{"system": SNOMED, "code": "767002"}],
                },
            }
        }

        notes = self.answers(bundle(order)).texts[NOTES]

        self.assertIn("Investigation advice: White blood cell count", notes)

    def test_order_with_a_facility_activity_definition_is_a_structured_row(
        self, _search
    ):
        baker.make(
            ActivityDefinition,
            facility=self.facility,
            slug="tmt",
            title="Treadmill test",
            classification="laboratory",
            status="active",
            latest=True,
            code={
                "system": SNOMED,
                "code": "code-Treadmill test (TMT)",
                "display": "TMT",
            },
            locations=[],
        )

        (row,) = self.answers().rows[PRESCRIBED_INVESTIGATIONS]

        self.assertEqual(row["activity_definition"], "tmt")
        self.assertEqual(row["service_request"]["category"], "laboratory")
        self.assertEqual(
            row["service_request"]["requester"]["id"], str(self.user.external_id)
        )

    def facility_test(self, slug: str, code: str) -> ActivityDefinition:
        return baker.make(
            ActivityDefinition,
            facility=self.facility,
            slug=slug,
            title=slug,
            classification="laboratory",
            status="active",
            latest=True,
            code={"system": SNOMED, "code": code, "display": slug},
            locations=[],
        )

    def order(self, code: str, text: str) -> dict:
        return {
            "resource": {
                "resourceType": "ServiceRequest",
                "id": f"sr-{code}",
                "status": "active",
                "intent": "order",
                "subject": {"reference": "urn:uuid:p"},
                "category": [{"coding": [{"system": SNOMED, "code": "103693007"}]}],
                "code": {"text": text, "coding": [{"system": SNOMED, "code": code}]},
            }
        }

    def test_order_that_is_a_kind_of_a_facility_test_files_as_that_test(self, _search):
        self.facility_test("urinalysis", "442564008")
        self.facility_test("lipid-panel", "16254007")
        with mock.patch(
            "care_scribe.vaarta_draft.is_kind_of",
            side_effect=lambda code, parent: parent == "442564008",
        ):
            (row,) = self.answers(bundle(self.order("27171005", "Urinalysis"))).rows[
                PRESCRIBED_INVESTIGATIONS
            ]

        self.assertEqual(row["activity_definition"], "urinalysis")
        self.assertEqual(row["service_request"]["note"], "Ordered as: Urinalysis")

    def test_order_under_several_facility_tests_goes_to_notes(self, _search):
        self.facility_test("urine-a", "442564008")
        self.facility_test("urine-b", "127801007")
        with mock.patch("care_scribe.vaarta_draft.is_kind_of", return_value=True):
            answers = self.answers(bundle(self.order("27171005", "Urinalysis")))

        self.assertNotIn(PRESCRIBED_INVESTIGATIONS, answers.rows)
        self.assertIn("Investigation advice: Urinalysis", answers.texts[NOTES])

    def test_a_catch_all_facility_test_is_never_a_parent(self, _search):
        self.facility_test("any-lab", "108252007")
        with mock.patch(
            "care_scribe.vaarta_draft.is_kind_of", return_value=True
        ) as is_kind_of:
            answers = self.answers(bundle(self.order("27171005", "Urinalysis")))

        self.assertNotIn(PRESCRIBED_INVESTIGATIONS, answers.rows)
        is_kind_of.assert_not_called()

    def test_without_a_terminology_match_items_go_to_notes(self, _search):
        _search.side_effect = lambda *_: []

        answers = self.answers()

        self.assertEqual(answers.rows, {})
        self.assertTrue(
            any(
                t.startswith("Assessment: Stable angina, exertional,")
                for t in answers.texts[NOTES]
            )
        )

    def test_draft_is_what_cares_form_restores(self, _search):
        answers = self.answers()
        responses, unmatched = draft_responses(answers, self.questionnaire)

        draft = save_draft(self.questionnaire, self.encounter, self.user, responses)

        self.assertEqual(unmatched, 0)
        self.assertEqual(draft.status, "draft")
        self.assertEqual(draft.created_by, self.user)
        form = draft.response_dump["questionnaireResponses"]
        self.assertEqual(
            form["questionnaire"]["id"], str(self.questionnaire.external_id)
        )
        self.assertEqual(form["errors"], [])
        question_ids = [r["question_id"] for r in form["responses"]]
        self.assertEqual(len(question_ids), len(set(question_ids)))
        for response in form["responses"]:
            # The checks CARE's form runs before it restores a draft (fillDraftCore.isDraftResponse).
            self.assertTrue(response["question_id"])
            self.assertIsInstance(response["link_id"], str)
            self.assertTrue(
                response["structured_type"] is None or response["structured_type"]
            )
            self.assertTrue(all(v["type"] for v in response["values"]))
        medications = next(
            r
            for r in form["responses"]
            if r["link_id"] == link_id(PRESCRIBED_MEDICATIONS)
        )
        self.assertEqual(medications["structured_type"], "medication_request")
        self.assertEqual(medications["values"][0]["type"], "medication_request")

    def patient(self, **fields) -> None:
        for name, value in fields.items():
            setattr(self.encounter.patient, name, value)
        self.encounter.patient.save()

    def vaarta_patient(self, birth_date: str) -> dict:
        return {
            "resource": {
                "resourceType": "Patient",
                "id": "p-1",
                "birthDate": birth_date,
            }
        }

    def test_name_comes_from_cares_patient_record(self, _search):
        self.patient(name="Asha Rao")

        answers = self.answers(bundle())

        self.assertEqual(answers.texts[PATIENT_NAME], ["Asha Rao"])

    def test_age_comes_from_cares_date_of_birth_before_vaartas(self, _search):
        # Consultation 2026-12-10: the birthday on 2026-12-20 is still ahead.
        self.patient(date_of_birth=date(1990, 12, 20), year_of_birth=1990)

        answers = self.answers(bundle(self.vaarta_patient("1980")))

        self.assertEqual(answers.numbers[AGE], 35)
        self.assertEqual(answers.age_source, "care_date_of_birth")

    def test_age_from_cares_year_of_birth(self, _search):
        self.patient(date_of_birth=None, year_of_birth=1990)

        answers = self.answers(bundle())

        self.assertEqual(answers.numbers[AGE], 36)
        self.assertEqual(answers.age_source, "care_year_of_birth")

    def test_age_from_vaartas_birth_year_when_care_has_none(self, _search):
        self.patient(date_of_birth=None, year_of_birth=None)

        answers = self.answers(bundle(self.vaarta_patient("1990")))

        self.assertEqual(answers.numbers[AGE], 36)
        self.assertEqual(answers.age_source, "vaarta_birth_date")

    def test_no_age_without_a_usable_birth_date(self, _search):
        self.patient(date_of_birth=None, year_of_birth=None)

        for birth_date in ["", "unknown", "1990-13-01", "1800"]:
            answers = self.answers(bundle(self.vaarta_patient(birth_date)))
            self.assertNotIn(AGE, answers.numbers, birth_date)
            self.assertIsNone(answers.age_source)

    def test_follow_up_appointment_fills_the_follow_up_question(self, _search):
        appointment = {
            "resource": {
                "resourceType": "Appointment",
                "id": "a-1",
                "status": "proposed",
                "description": "Follow-up in 5 days",
                "start": "2026-12-16T12:19:02+05:30",
                "requestedPeriod": [{"start": "2026-12-16", "end": "2026-12-16"}],
            }
        }

        answers = self.answers(bundle(appointment))

        self.assertEqual(
            answers.texts[FOLLOW_UP], ["Follow-up in 5 days, on 16 Dec 2026"]
        )
        self.assertNotIn("Appointment", answers.skipped)

    def test_follow_up_without_a_description_or_date(self, _search):
        appointment = {
            "resource": {"resourceType": "Appointment", "id": "a-1", "start": "soon"}
        }

        answers = self.answers(bundle(appointment))

        self.assertEqual(answers.texts[FOLLOW_UP], ["Follow-up visit"])

    def observation(self, category: str, code: dict, **fields) -> dict:
        return {
            "resource": {
                "resourceType": "Observation",
                "id": f"o-{code.get('text')}",
                "status": "final",
                "category": [
                    {
                        "coding": [
                            {
                                "system": "http://terminology.hl7.org/CodeSystem/observation-category",
                                "code": category,
                            }
                        ]
                    }
                ],
                "code": code,
                **fields,
            }
        }

    def test_smoking_and_alcohol_fill_lifestyle_habits(self, _search):
        smoking = self.observation(
            "social-history",
            {"coding": [{"system": SNOMED, "code": "77176002"}], "text": "Smoking"},
            valueCodeableConcept={"text": "Inactive"},
            note=[{"text": "Quit 2 years ago"}],
        )
        alcohol = self.observation(
            "social-history",
            {
                "coding": [{"system": SNOMED, "code": "365967005"}],
                "text": "Alcohol intake - finding",
            },
            valueCodeableConcept={"text": "Active"},
            note=[{"text": "Occasional use at functions"}],
        )

        texts = self.answers(bundle(smoking, alcohol)).texts

        self.assertEqual(texts[SMOKING], ["Former"])
        self.assertEqual(texts[SMOKING_DETAILS], ["Quit 2 years ago"])
        self.assertEqual(texts[ALCOHOL], ["Current"])
        self.assertEqual(texts[ALCOHOL_DETAILS], ["Occasional use at functions"])
        self.assertNotIn(NOTES, texts)

    def test_unclear_habit_value_leaves_the_choice_to_the_doctor(self, _search):
        alcohol = self.observation(
            "social-history",
            {"text": "Alcohol"},
            valueCodeableConcept={"text": "Occasional"},
        )

        texts = self.answers(bundle(alcohol)).texts

        self.assertNotIn(ALCOHOL, texts)
        self.assertEqual(texts[ALCOHOL_DETAILS], ["Occasional"])

    def test_tobacco_chewing_is_not_smoking(self, _search):
        chewing = self.observation(
            "social-history",
            {"text": "Tobacco chewing (gutka)"},
            valueString="current",
        )

        texts = self.answers(bundle(chewing)).texts

        self.assertEqual(texts[TOBACCO_CHEWING], ["Current"])
        self.assertNotIn(SMOKING, texts)

    def test_absent_finding_is_a_review_of_systems_negative(self, _search):
        absent = self.observation(
            "exam",
            {"text": "Blood in phlegm."},
            valueCodeableConcept={
                "coding": [{"system": SNOMED, "code": "2667000", "display": "Absent"}]
            },
        )
        crackles = self.observation(
            "exam",
            {"text": "Chest auscultation finding"},
            valueString="Crackles on the right lower side",
        )

        texts = self.answers(bundle(absent, crackles)).texts

        self.assertEqual(texts[REVIEW_OF_SYSTEMS], ["No blood in phlegm"])
        self.assertEqual(
            texts[PHYSICAL_EXAMINATION],
            ["Chest auscultation finding, Crackles on the right lower side"],
        )

    def test_blood_pressure_components_fill_systolic_and_diastolic(self, _search):
        pressure = self.observation(
            "vital-signs",
            {
                "coding": [{"system": "http://loinc.org", "code": "85354-9"}],
                "text": "Blood Pressure",
            },
            component=[
                {
                    "code": {
                        "coding": [{"system": "http://loinc.org", "code": "8480-6"}]
                    },
                    "valueQuantity": {"value": 128, "code": "mm[Hg]"},
                },
                {
                    "code": {
                        "coding": [{"system": "http://loinc.org", "code": "8462-4"}]
                    },
                    "valueQuantity": {"value": 82, "code": "mm[Hg]"},
                },
            ],
        )

        numbers = self.answers(bundle(pressure)).numbers

        self.assertEqual((numbers[SYSTOLIC], numbers[DIASTOLIC]), (128, 82))

    def test_care_plan_without_a_category_is_advice(self, _search):
        plan = {
            "resource": {
                "resourceType": "CarePlan",
                "id": "cp-1",
                "status": "active",
                "intent": "plan",
                "description": "Take rest for at least 3 days",
            }
        }

        texts = self.answers(bundle(plan)).texts

        self.assertEqual(texts[ADVICE], ["Take rest for at least 3 days"])

    def test_answer_for_a_question_the_questionnaire_lacks_goes_to_notes(self, _search):
        answers = self.answers()
        self.questionnaire.questions = [q for q in QUESTIONS if q["text"] != ASSESSMENT]

        with self.assertLogs("care_scribe.vaarta_draft", "WARNING") as logs:
            responses, unmatched = draft_responses(answers, self.questionnaire)

        self.assertEqual(unmatched, 1)
        self.assertIn("reason=field_not_found", logs.output[0])
        notes = text_of(responses, NOTES)
        self.assertIn("Assessment: ", notes)

    def test_fields_are_found_by_title_in_a_re_created_form(self, _search):
        # The same form saved again gets new link ids; the titles are what care_scribe keys on.
        recreated = copy.deepcopy(QUESTIONS)
        renumber(recreated)
        self.questionnaire.questions = recreated

        responses, unmatched = draft_responses(self.answers(), self.questionnaire)

        self.assertEqual(unmatched, 0)
        medications = next(
            r
            for r in responses
            if r["link_id"]
            == form_fields(recreated)[normalized(PRESCRIBED_MEDICATIONS)]["link_id"]
        )
        self.assertEqual(medications["structured_type"], "medication_request")

    def test_a_title_used_twice_is_matched_only_with_its_group(self, _search):
        fields = form_fields(
            [
                group("Patient", [field("Name", "Q_1")]),
                group("Referral Doctor", [field("Name", "Q_2")]),
            ]
        )

        self.assertNotIn("name", fields)
        self.assertEqual(fields["patient > name"]["link_id"], "Q_1")
        self.assertEqual(fields["referral doctor > name"]["link_id"], "Q_2")

    def test_drug_allergy_is_an_allergy_record_and_a_group_row(self, _search):
        allergy = drug_allergy(
            reaction=[
                {
                    "manifestation": [{"text": "Rash"}, {"text": "Swelling"}],
                    "severity": "moderate",
                    "description": "After the second dose",
                }
            ],
            onsetString="2019",
            note=[{"text": "Confirmed by skin test"}],
        )

        answers = self.answers(bundle(allergy))

        (row,) = answers.rows[ALLERGIES]
        self.assertEqual(row["category"], "medication")
        self.assertEqual(
            row["note"],
            "Reaction: Rash, Swelling, Severity: Moderate, Since 2019, "
            "After the second dose, Confirmed by skin test",
        )
        self.assertEqual(
            answers.groups[DRUG_ALLERGIES],
            [
                {
                    "Drug / Drug Class": "Penicillins",
                    "Reaction": "Rash, Swelling",
                    "Severity": "Moderate",
                    "Details": "Since 2019, After the second dose, Confirmed by skin test",
                }
            ],
        )

    def test_drug_allergy_takes_the_most_severe_reaction(self, _search):
        allergy = drug_allergy(
            reaction=[{"severity": "mild"}, {"severity": "severe"}, {"severity": "odd"}]
        )

        (row,) = self.answers(bundle(allergy)).groups[DRUG_ALLERGIES]

        self.assertEqual(row["Severity"], "Severe")

    def test_drug_allergy_with_only_a_name_fills_only_the_drug(self, _search):
        (row,) = self.answers(bundle(drug_allergy())).groups[DRUG_ALLERGIES]

        self.assertEqual(row, {"Drug / Drug Class": "Penicillins"})

    def test_r5_reaction_manifestation_is_read_too(self, _search):
        allergy = drug_allergy(
            reaction=[{"manifestation": [{"concept": {"text": "Hives"}}]}]
        )

        (row,) = self.answers(bundle(allergy)).groups[DRUG_ALLERGIES]

        self.assertEqual(row["Reaction"], "Hives")

    def test_drug_allergies_group_is_saved_as_cares_form_saves_it(self, _search):
        allergy = drug_allergy(reaction=[{"severity": "severe"}])
        answers = self.answers(bundle(allergy))

        responses, unmatched = draft_responses(answers, self.questionnaire)

        self.assertEqual(unmatched, 0)
        group_id = link_id(DRUG_ALLERGIES)
        (response,) = [r for r in responses if r["link_id"] == group_id]
        group_fields = form_fields(
            form_fields(QUESTIONS)[normalized(DRUG_ALLERGIES)]["questions"]
        )
        self.assertEqual(response["values"], [])
        self.assertIsNone(response["structured_type"])
        (row,) = response["sub_results"]
        self.assertEqual(
            {a["link_id"]: a["values"] for a in row},
            {
                group_fields["drug / drug class"]["link_id"]: [
                    {"type": "string", "value": "Penicillins"}
                ],
                group_fields["severity"]["link_id"]: [
                    {"type": "string", "value": "Severe"}
                ],
            },
        )
        for answer in row:
            self.assertTrue(answer["question_id"])
            self.assertIsNone(answer["structured_type"])

    def test_drug_allergies_without_the_group_go_to_notes(self, _search):
        answers = self.answers(bundle(drug_allergy()))
        self.questionnaire.questions = [
            q for q in QUESTIONS if q["text"] != DRUG_ALLERGIES
        ]

        with self.assertLogs("care_scribe.vaarta_draft", "WARNING"):
            responses, _unmatched = draft_responses(answers, self.questionnaire)

        self.assertIn(
            "Drug Allergies: Drug / Drug Class: Penicillins", text_of(responses, NOTES)
        )

    def test_coded_fields_are_found_whatever_their_titles_and_link_ids(self, _search):
        changed = copy.deepcopy(QUESTIONS)
        renumber(changed)
        assessment = next(q for q in changed if q["text"] == ASSESSMENT)
        assessment["text"] = "Clinical impression"
        self.questionnaire.questions = changed

        responses, unmatched = draft_responses(self.answers(), self.questionnaire)

        self.assertEqual(unmatched, 0)
        found = next(r for r in responses if r["link_id"] == assessment["link_id"])
        self.assertEqual(found["structured_type"], "diagnosis")

    def test_every_field_is_its_own_question_on_the_form(self, _search):
        constants = [v for v in vars(vaarta_draft).values() if isinstance(v, Field)]
        constants += [f for h in vaarta_draft.HABITS for f in (h.status, h.details)]
        constants += [v.key for v in vaarta_draft.VITALS]
        fields = form_fields(QUESTIONS)

        found = {key: find_field(fields, key) for key in constants}

        self.assertEqual([k for k, q in found.items() if q is None], [])
        self.assertEqual(len({q["link_id"] for q in found.values()}), len(found))
        for key, question in found.items():
            self.assertEqual((question.get("code") or {}).get("code"), key.code, key)

    def test_the_first_form_without_codes_is_filled_by_title(self, _search):
        self.questionnaire.questions = json.loads(
            (FIXTURES / "nha_vtt_questions.json").read_text()
        )

        with self.assertLogs("care_scribe.vaarta_draft", "WARNING") as logs:
            responses, unmatched = draft_responses(self.answers(), self.questionnaire)

        # Procedures Performed is free text there, which cannot hold a procedure record.
        self.assertEqual(unmatched, 1)
        self.assertIn("field=Procedures Performed", logs.output[0])
        self.assertTrue(
            any(r["structured_type"] == "medication_request" for r in responses)
        )

    def test_food_allergy_found_by_text_keeps_what_was_said(self, search):
        search.side_effect = lambda *_: [
            SimpleNamespace(system=SNOMED, code="1", display="Prawn")
        ]
        prawns = drug_allergy(category=["food"], code={"text": "Prawns"})

        (row,) = self.answers(bundle(prawns)).rows[ALLERGIES]

        self.assertEqual(row["code"]["display"], "Prawn")
        self.assertEqual(row["note"], "Stated as: Prawns")

    def test_drug_allergy_is_never_recorded_as_a_near_match(self, search):
        search.side_effect = lambda *_: [
            SimpleNamespace(system=SNOMED, code="1", display="Penicillinase")
        ]

        answers = self.answers(bundle(drug_allergy()))

        self.assertNotIn(ALLERGIES, answers.rows)
        self.assertEqual(answers.groups[DRUG_ALLERGIES][0][DRUG], "Penicillins")

    def test_drug_allergy_finding_is_recorded_as_its_substance(self, search):
        search.side_effect = lambda _v, _s, text: [
            SimpleNamespace(system=SNOMED, code="2", display=text.capitalize())
        ]
        finding = drug_allergy(code={"text": "Allergy to sulfonamide"})

        (row,) = self.answers(bundle(finding)).rows[ALLERGIES]

        self.assertEqual(row["code"]["display"], "Sulfonamide")
        self.assertEqual(row["note"], "Stated as: Allergy to sulfonamide")

    def admission(self, text):
        section = {"title": "IP Admission", "text": {"div": f"<div>{text}</div>"}}
        return self.answers(
            bundle({"resource": {"resourceType": "Composition", "section": [section]}})
        )

    def test_admission_section_ticks_admission_and_fills_its_notes(self, _search):
        answers = self.admission("Surgical ward in two days")

        self.assertEqual(answers.typed[ADMISSION], {"type": "boolean", "value": True})
        self.assertEqual(answers.texts[ADMISSION_NOTES], ["Surgical ward in two days"])

    def test_admission_not_needed_is_not_ticked(self, _search):
        answers = self.admission("Not required")

        self.assertNotIn(ADMISSION, answers.typed)
        self.assertIn("IP Admission: Not required", answers.texts[NOTES])

    def test_drug_allergy_without_a_code_still_fills_the_group(self, search):
        search.side_effect = lambda *_: []

        answers = self.answers(bundle(drug_allergy()))

        self.assertNotIn(ALLERGIES, answers.rows)
        self.assertEqual(len(answers.groups[DRUG_ALLERGIES]), 1)

    def referral(self, text):
        plan = {
            "resource": {
                "resourceType": "CarePlan",
                "category": [{"text": "Referral"}],
                "description": text,
            }
        }
        (row,) = self.answers(bundle(plan)).groups[REFERRAL]
        return row

    def test_referral_is_split_into_doctor_specialty_and_reason(self, _search):
        self.assertEqual(
            self.referral(
                "Referral: Dr. A \u2014 Cardiology \u2014 ECG \u2014 opinion"
            ),
            {
                "Doctor": "Dr. A",
                "Specialty": "Cardiology",
                "Reason": "ECG \u2014 opinion",
            },
        )

    def referral_order(self, text: str, **fields) -> dict:
        order = self.order("unused", text)
        order["resource"] |= {
            "category": [{"coding": [{"system": SNOMED, "code": "3457005"}]}],
            "code": {"text": text},
            **fields,
        }
        return order

    def test_order_in_the_referral_category_is_a_referral_row(self, _search):
        answers = self.answers(
            bundle(
                self.referral_order(
                    "Referral to Cardiology",
                    performer=[{"display": "Dr. A"}],
                    reasonCode=[{"text": "ECG changes."}],
                ),
                self.referral_order(
                    "Referral to Endocrinology",
                    performer=[{"display": "Dr. B"}],
                    reasonCode=[{"text": "Diabetes control."}],
                    note=[{"text": "Before surgery"}],
                ),
            )
        )

        self.assertEqual(
            answers.groups[REFERRAL],
            [
                {
                    "Doctor": "Dr. A",
                    "Specialty": "Cardiology",
                    "Reason": "ECG changes.",
                },
                {
                    "Doctor": "Dr. B",
                    "Specialty": "Endocrinology",
                    "Reason": "Diabetes control.\nBefore surgery",
                },
            ],
        )
        self.assertNotIn(NOTES, answers.texts)

    def test_referral_order_with_other_wording_keeps_its_whole_title(self, _search):
        answers = self.answers(bundle(self.referral_order("Cardiac opinion")))

        self.assertEqual(answers.groups[REFERRAL], [{"Specialty": "Cardiac opinion"}])

    def mapping_lines(self, *entries: dict) -> list[str]:
        with self.assertLogs("care_scribe.vaarta_draft", "INFO") as logs:
            build_answers(
                [bundle(*entries)],
                self.encounter,
                self.user,
                self.questionnaire,
                PUBLISHED,
                "session-1",
            )
        return [m for r in logs.records if "step=map_item" in (m := r.getMessage())]

    def test_each_item_logs_the_question_it_was_mapped_to(self, _search):
        condition = copy.deepcopy(
            next(
                e
                for e in BUNDLE["entry"]
                if e["resource"]["resourceType"] == "Condition"
                and "encounter-diagnosis" in json.dumps(e["resource"]["category"])
            )
        )

        diagnosis, medicine, referral, order = self.mapping_lines(
            condition,
            medication_entry(),
            self.referral_order("Referral to Cardiology"),
            self.order("27171005", "Urinalysis"),
        )

        self.assertIn(
            "vaarta mapped Condition[encounter-diagnosis] -> diagnosis+51848-0"
            ' "Assessment" found_by=type_and_loinc status=mapped step=map_item',
            diagnosis,
        )
        self.assertIn("-> medication_request+29551-9", medicine)
        self.assertIn(
            'ServiceRequest[3457005] -> none+57133-1 "Referral" found_by=loinc',
            referral,
        )
        self.assertIn(
            'ServiceRequest[103693007] -> none+48767-8 "Notes" found_by=loinc'
            " status=notes reason=no_facility_test",
            order,
        )
        for line in (diagnosis, medicine, referral, order):
            self.assertIn("session_id=session-1", line)
            self.assertIn(f"note_id={bundle().document_id}", line)
            self.assertIn(f"encounter_id={self.encounter.external_id}", line)
            self.assertIn(f"user_id={self.user.external_id}", line)
            self.assertIn(f"facility_id={self.facility.external_id}", line)

    def test_mapping_log_never_holds_the_clinical_content(self, _search):
        order = self.order("27171005", "Urinalysis")
        order["resource"]["id"] = "sr-1"
        self.patient(name="Asha Rao")
        lines = self.mapping_lines(
            medication_entry(),
            self.referral_order(
                "Referral to Cardiology",
                performer=[{"display": "Dr. Secret"}],
                reasonCode=[{"text": "private reason"}],
            ),
            order,
        )

        logged = "\n".join(lines)
        medicine = medication_entry()["resource"]["medication"]["concept"]
        for private in (
            "Cardiology",
            "Dr. Secret",
            "private reason",
            "Urinalysis",
            "27171005",
            fhir.CodeableConcept.model_validate(medicine).label,
            "Asha Rao",
        ):
            self.assertNotIn(private, logged)

    def test_medicine_lines_say_how_the_medicine_was_coded(self, _search):
        def medicine(*coding: dict) -> dict:
            return medication_entry(
                medication={"concept": {"text": "Brand X", "coding": list(coding)}}
            )

        brand = {"system": SNOMED, "code": "1234561000189101", "display": "Brand X"}
        for coding, generic, accepted, expected in (
            ([{"system": SNOMED, "code": "111"}], None, True, "snomed vaarta_code"),
            ([{"system": SNOMED, "code": "111"}], None, False, "snomed name_search"),
            ([], None, False, "none name_search"),
            ([brand], "222", "222", "snomed_india brand_to_generic"),
            ([brand], None, False, "snomed_india not_matched"),
        ):
            with (
                self.subTest(expected),
                mock.patch(
                    "care_scribe.vaarta_draft.in_valueset",
                    side_effect=lambda _slug, _system, code, ok=accepted: (
                        ok if isinstance(ok, bool) else code == ok
                    ),
                ),
                mock.patch(
                    "care_scribe.vaarta_draft.generic_for", return_value=generic
                ),
                mock.patch(
                    "care_scribe.vaarta_draft.snomed_display", return_value="Generic"
                ),
            ):
                (line,) = self.mapping_lines(medicine(*coding))
                sent, coded_by = expected.split()
                self.assertIn(f" vaarta_code={sent} coded_by={coded_by} ", line)
                self.assertNotIn("Brand X", line)
                self.assertNotIn("1234561000189101", line)

    def test_only_medicine_lines_say_how_they_were_coded(self, _search):
        medicine, order = self.mapping_lines(
            medication_entry(), self.order("27171005", "Urinalysis")
        )

        self.assertIn("coded_by=", medicine)
        self.assertNotIn("coded_by=", order)

    def test_items_that_fill_nothing_are_logged_as_skipped(self, _search):
        unsupported, empty = self.mapping_lines(
            {"resource": {"resourceType": "Device", "id": "a b\nfake line"}},
            {"resource": {"resourceType": "CarePlan", "id": "cp-1"}},
        )

        self.assertIn(
            "vaarta skipped Device[none] -> none status=skipped"
            " reason=unsupported_resource step=map_item item=a_b_fake_line",
            unsupported,
        )
        self.assertIn("reason=nothing_to_file", empty)

    def test_item_whose_question_is_missing_is_logged_under_notes(self, _search):
        self.questionnaire.questions = [
            q for q in self.questionnaire.questions if q["text"] != "Referral"
        ]

        (line,) = self.mapping_lines(self.referral_order("Referral to Cardiology"))

        self.assertIn('"Notes" found_by=not_found status=notes', line)
        self.assertIn("reason=field_not_found", line)

    def test_referral_in_another_form_goes_whole_to_reason(self, _search):
        self.assertEqual(
            self.referral("See a cardiologist before admission"),
            {"Reason": "See a cardiologist before admission"},
        )

    def test_narrative_section_fills_present_illness_and_entry_sections_do_not(
        self, _search
    ):
        composition = {
            "resource": {
                "resourceType": "Composition",
                "section": [
                    {
                        "title": "History of Present Illness",
                        "text": {"div": "<div>Pain &amp; fever<br/>Five days</div>"},
                    },
                    {
                        "title": "Advice",
                        "text": {"div": "<div>repeated</div>"},
                        "entry": [{"reference": "CarePlan/1"}],
                    },
                ],
            }
        }

        texts = self.answers(bundle(composition)).texts

        self.assertEqual(texts["Narrative"], ["Pain & fever\nFive days"])
        self.assertNotIn(ADVICE, texts)

    def test_travel_observation_fills_travel_history(self, _search):
        trip = {
            "resource": {
                "resourceType": "Observation",
                "category": [{"coding": [{"code": "social-history"}]}],
                "code": {"text": "Visited Kerala for 4 days"},
            }
        }

        texts = self.answers(bundle(trip)).texts

        self.assertEqual(len(texts[TRAVEL_HISTORY]), 1)
        self.assertNotIn(NOTES, texts)

    def test_procedure_becomes_a_procedure_record_row(self, _search):
        procedure = {
            "resource": {
                "resourceType": "Procedure",
                "status": "completed",
                "code": {"text": "Electrocardiogram"},
                "note": [{"text": "Normal sinus rhythm"}],
            }
        }

        (row,) = self.answers(bundle(procedure)).rows[PROCEDURES_PERFORMED]

        self.assertEqual(
            (row["status"], row["code"]["display"], row["note"], row["dirty"]),
            ("completed", "Electrocardiogram", "Normal sinus rhythm", True),
        )

    def test_demographics_come_from_care_and_visit_type_from_the_note(self, _search):
        patient = self.encounter.patient
        patient.gender, patient.phone_number = "female", "+910000000000"
        patient.date_of_birth = date(1990, 5, 4)
        self.encounter.period = {"start": "2026-12-10T10:00:00+05:30"}
        visit = {
            "resource": {"resourceType": "Encounter", "type": [{"text": "First visit"}]}
        }

        answers = self.answers(bundle(visit))
        responses, unmatched = draft_responses(answers, self.questionnaire)

        self.assertEqual(unmatched, 0)
        values = {r["link_id"]: r["values"][0] for r in responses if r["values"]}
        by_title = lambda title: values[link_id(title)]  # noqa: E731
        self.assertEqual(by_title("Gender")["value"], "Female")
        self.assertEqual(by_title("Contact")["value"], "+910000000000")
        self.assertEqual(
            by_title("Date of Birth"), {"type": "date", "value": "1990-05-04T00:00:00"}
        )
        self.assertEqual(by_title("Visit Date/Time")["type"], "dateTime")
        self.assertEqual(by_title("Visit Type")["value"], "First visit")
