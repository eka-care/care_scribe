import copy
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from care.emr.models import Questionnaire
from care.emr.models.activity_definition import ActivityDefinition
from care.utils.tests.base import CareAPITestBase
from model_bakery import baker

from care_scribe import vaarta_draft
from care_scribe.fhir import request as fhir
from care_scribe.vaarta_draft import (
    ALLERGIES,
    AGE,
    ASSESSMENT,
    CHIEF_COMPLAINT,
    DRUG,
    DRUG_ALLERGIES,
    DRUG_ALLERGY_DETAILS,
    NOTES,
    PAST_MEDICAL_HISTORY,
    PATIENT_NAME,
    PRESCRIBED_INVESTIGATIONS,
    PRESCRIBED_MEDICATIONS,
    REACTION,
    SEVERITY,
    build_answers,
    draft_responses,
    save_draft,
)

FOLLOW_UP = "Q_1598d8ee"
ADVICE = "Q_901dceb1"
REVIEW_OF_SYSTEMS = "Q_73f40348"
PHYSICAL_EXAMINATION = "Q_39eb6a4b"
SMOKING, SMOKING_DETAILS = "Q_5b340002", "Q_8ac2de2a"
ALCOHOL, ALCOHOL_DETAILS = "Q_44161c70", "Q_85eb417e"
TOBACCO_CHEWING = "Q_32d8353a"
SYSTOLIC, DIASTOLIC = "Q_8e9dd68d", "Q_0c7a68b3"
FIXTURES = Path(__file__).parent / "fixtures"
BUNDLE = json.loads((FIXTURES / "fhir_bundle.json").read_text())
QUESTIONS = json.loads((FIXTURES / "nha_vtt_questions.json").read_text())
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
            slug="nha_vtt",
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

        self.assertNotIn(ALLERGIES, answers.rows)
        self.assertEqual(
            answers.groups[DRUG_ALLERGIES],
            [
                {
                    DRUG: "Penicillins",
                    DRUG_ALLERGY_DETAILS: "Inactive, Denied; Tolerated Augmentin previously",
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

        self.assertEqual(numbers["Q_3be70c64"], 36.9)  # 98.4 °F
        self.assertEqual(numbers["Q_6628dcfc"], 88.0)
        self.assertEqual((numbers["Q_8e9dd68d"], numbers["Q_0c7a68b3"]), (150, 94))
        self.assertEqual(numbers["Q_1e516696"], 97.0)
        self.assertEqual(numbers["Q_ed5d061c"], 0)
        self.assertIsInstance(numbers["Q_ed5d061c"], int)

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

        self.assertEqual(len(texts["Q_901dceb1"]), 7)  # Advice
        self.assertEqual(len(texts["Q_1598d8ee"]), 3)  # Follow-up
        self.assertEqual(len(texts["Q_73f40348"]), 7)  # Review of Systems
        self.assertEqual(len(texts["Q_e49d8eeb"]), 2)  # Prescribed Vaccinations
        notes = texts[NOTES]
        # Referral is a repeating group and History of Present Illness a group: both go to Notes.
        self.assertTrue(any(t.startswith("Referral: ") for t in notes))
        self.assertTrue(
            any(t.startswith("History of Present Illness: ") for t in notes)
        )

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
            r for r in form["responses"] if r["link_id"] == PRESCRIBED_MEDICATIONS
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

    def test_answer_for_a_question_the_questionnaire_lacks_is_counted(self, _search):
        self.questionnaire.questions = [
            q for q in QUESTIONS if q["link_id"] != ASSESSMENT
        ]
        _responses, unmatched = draft_responses(self.answers(), self.questionnaire)
        self.assertEqual(unmatched, 1)

    def test_drug_allergy_is_a_row_of_the_drug_allergies_group(self, _search):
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

        self.assertNotIn(ALLERGIES, answers.rows)
        self.assertEqual(
            answers.groups[DRUG_ALLERGIES],
            [
                {
                    DRUG: "Penicillins",
                    REACTION: "Rash, Swelling",
                    SEVERITY: "Moderate",
                    DRUG_ALLERGY_DETAILS: "Since 2019, After the second dose, Confirmed by skin test",
                }
            ],
        )

    def test_drug_allergy_takes_the_most_severe_reaction(self, _search):
        allergy = drug_allergy(
            reaction=[{"severity": "mild"}, {"severity": "severe"}, {"severity": "odd"}]
        )

        (row,) = self.answers(bundle(allergy)).groups[DRUG_ALLERGIES]

        self.assertEqual(row[SEVERITY], "Severe")

    def test_drug_allergy_with_only_a_name_fills_only_the_drug(self, _search):
        (row,) = self.answers(bundle(drug_allergy())).groups[DRUG_ALLERGIES]

        self.assertEqual(row, {DRUG: "Penicillins"})

    def test_r5_reaction_manifestation_is_read_too(self, _search):
        allergy = drug_allergy(
            reaction=[{"manifestation": [{"concept": {"text": "Hives"}}]}]
        )

        (row,) = self.answers(bundle(allergy)).groups[DRUG_ALLERGIES]

        self.assertEqual(row[REACTION], "Hives")

    def test_drug_allergies_group_is_saved_as_cares_form_saves_it(self, _search):
        allergy = drug_allergy(reaction=[{"severity": "severe"}])
        answers = self.answers(bundle(allergy))

        responses, unmatched = draft_responses(answers, self.questionnaire)

        self.assertEqual(unmatched, 0)
        (response,) = [r for r in responses if r["link_id"] == DRUG_ALLERGIES]
        self.assertEqual(response["values"], [])
        self.assertIsNone(response["structured_type"])
        (row,) = response["sub_results"]
        self.assertEqual(
            {a["link_id"]: a["values"] for a in row},
            {
                DRUG: [{"type": "string", "value": "Penicillins"}],
                SEVERITY: [{"type": "string", "value": "Severe"}],
            },
        )
        for answer in row:
            self.assertTrue(answer["question_id"])
            self.assertIsNone(answer["structured_type"])

    def test_every_field_id_is_on_the_form(self, _search):
        # Ids are written in the code: a form saved again gets new ones, and answers would be lost.
        on_form = re.findall(r"Q_[0-9a-f]{8}", json.dumps(QUESTIONS))
        in_code = re.findall(
            r"Q_[0-9a-f]{8}", Path(vaarta_draft.__file__).read_text(encoding="utf-8")
        )

        self.assertEqual(set(in_code) - set(on_form), set())
