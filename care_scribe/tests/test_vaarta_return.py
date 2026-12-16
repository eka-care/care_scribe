import json
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from authlib.jose import JsonWebEncryption, JsonWebKey
from care.emr.models import (
    Condition,
    MedicationRequest,
    Questionnaire,
    QuestionnaireResponse,
)
from care.emr.models.questionnaire import FormSubmission
from care.security.permissions.encounter import EncounterPermissions
from care.utils.tests.base import CareAPITestBase
from django.test import SimpleTestCase

from care_scribe.api.vaarta_return import keep_latest_fhir
from care_scribe.models import ScribeDocument

BUNDLE = json.loads(
    (Path(__file__).parent / "fixtures" / "fhir_bundle.json").read_text()
)
QUESTIONS = json.loads(
    (Path(__file__).parent / "fixtures" / "nha_vtt_v2_questions.json").read_text()
)
DOC_URL = "https://vtt1.nha.gov.in/notes/doc-1_published.fhir.jwe"


def encrypt(bundle: dict, public_jwk: dict) -> str:
    header = {"alg": "RSA-OAEP-256", "enc": "A256GCM", "kid": public_jwk.get("kid")}
    return (
        JsonWebEncryption()
        .serialize_compact(
            header, json.dumps(bundle).encode(), JsonWebKey.import_key(public_jwk)
        )
        .decode()
    )


def served(body: str, status_code: int = 200):
    """A requests.get stand-in that serves body once, as fetch_note reads it."""
    res = mock.MagicMock()
    res.__enter__.return_value = res
    res.status_code = status_code
    res.raw.read.return_value = body.encode()
    return res


@mock.patch("care_scribe.ingest.coding._search", return_value=[])
@mock.patch("care_scribe.handoff.requests.get")
class VaartaReturnTests(CareAPITestBase):
    def setUp(self):
        # The local debug dump holds the last real note: a test must not write over it.
        no_dump = mock.patch("care_scribe.api.vaarta_return.dump_latest_fhir", None)
        no_dump.start()
        self.addCleanup(no_dump.stop)
        super().setUp()
        self.user = self.create_user()
        facility = self.create_facility(user=self.user)
        organization = self.create_facility_organization(facility=facility)
        role = self.create_role_with_permissions(
            [EncounterPermissions.can_submit_encounter_questionnaire.name]
        )
        self.attach_role_facility_organization_user(organization, self.user, role)
        self.encounter = self.create_encounter(
            patient=self.create_patient(),
            facility=facility,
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
        self.client.force_authenticate(self.user)

    def start(self):
        resp = self.client.post(
            f"/api/care_scribe/encounters/{self.encounter.external_id}/scribe/handoff/"
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data["public_key"], resp.data["callback_url"]

    def come_back(self, callback_url, **params):
        """The browser following Vaarta's redirect: no login, only the callback URL plus Vaarta's params."""
        self.client.force_authenticate(None)
        url = urlsplit(callback_url)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        query.setdefault("session_id", "vaarta-session-1")
        query.update(params)
        return self.client.get(url.path, query)

    def assertBackWithError(self, resp, code):
        self.assertEqual(resp.status_code, 302)
        location = urlsplit(resp["Location"])
        self.assertTrue(
            location.path.endswith(
                f"/encounter/{self.encounter.external_id}/vaarta/return"
            )
        )
        self.assertEqual(parse_qs(location.query)["error"], [code])

    def test_handoff_needs_permission_on_the_encounter(self, get, _search):
        self.client.force_authenticate(self.create_user())
        resp = self.client.post(
            f"/api/care_scribe/encounters/{self.encounter.external_id}/scribe/handoff/"
        )
        self.assertEqual(resp.status_code, 403)

    def test_handoff_gives_a_public_key_and_a_care_scribe_callback(self, get, _search):
        public_key, callback_url = self.start()
        self.assertEqual(set(public_key), {"kty", "n", "e", "kid"})
        self.assertEqual(public_key["kty"], "RSA")
        self.assertIn("/api/care_scribe/scribe/return/?state=", callback_url)

    def assertOpensDraft(self, resp) -> FormSubmission:
        self.assertEqual(resp.status_code, 302)
        location = urlsplit(resp["Location"])
        self.assertTrue(
            location.path.endswith(
                f"/encounter/{self.encounter.external_id}"
                f"/questionnaire/{self.questionnaire.external_id}"
            ),
            resp["Location"],
        )
        (draft_id,) = parse_qs(location.query)["continue_draft"]
        return FormSubmission.objects.get(external_id=draft_id)

    def test_return_drafts_the_note_and_opens_it_in_the_form(self, get, _search):
        public_key, callback_url = self.start()
        get.return_value = served(encrypt(BUNDLE, public_key))

        resp = self.come_back(callback_url, doc_url=DOC_URL)

        draft = self.assertOpensDraft(resp)
        self.assertEqual(draft.status, "draft")
        self.assertEqual(draft.encounter, self.encounter)
        self.assertEqual(draft.questionnaire, self.questionnaire)
        self.assertEqual(draft.created_by, self.user)
        self.assertTrue(draft.response_dump["questionnaireResponses"]["responses"])
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], DOC_URL)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        document = ScribeDocument.objects.get(encounter=self.encounter)
        self.assertEqual(document.result, {"draft_id": str(draft.external_id)})

    def test_nothing_is_filed_before_the_doctor_submits(self, get, _search):
        public_key, callback_url = self.start()
        get.return_value = served(encrypt(BUNDLE, public_key))

        self.come_back(callback_url, doc_url=DOC_URL)

        self.assertFalse(Condition.objects.filter(encounter=self.encounter).exists())
        self.assertFalse(
            MedicationRequest.objects.filter(encounter=self.encounter).exists()
        )
        self.assertFalse(
            QuestionnaireResponse.objects.filter(encounter=self.encounter).exists()
        )

    def test_same_note_published_again_reopens_its_draft(self, get, _search):
        public_key, callback_url = self.start()
        get.return_value = served(encrypt(BUNDLE, public_key))
        first = self.assertOpensDraft(self.come_back(callback_url, doc_url=DOC_URL))

        self.client.force_authenticate(self.user)
        public_key, callback_url = self.start()
        get.return_value = served(encrypt(BUNDLE, public_key))
        again = self.assertOpensDraft(self.come_back(callback_url, doc_url=DOC_URL))

        self.assertEqual(again, first)
        self.assertEqual(FormSubmission.objects.count(), 1)

    def test_missing_questionnaire_goes_back_with_an_error(self, get, _search):
        self.questionnaire.status = "draft"
        self.questionnaire.save()
        public_key, callback_url = self.start()
        get.return_value = served(encrypt(BUNDLE, public_key))

        resp = self.come_back(callback_url, doc_url=DOC_URL)

        self.assertBackWithError(resp, "questionnaire_missing")
        get.assert_not_called()
        self.assertFalse(FormSubmission.objects.exists())

    def test_state_works_once(self, get, _search):
        public_key, callback_url = self.start()
        get.return_value = served(encrypt(BUNDLE, public_key))
        self.come_back(callback_url, doc_url=DOC_URL)

        resp = self.come_back(callback_url, doc_url=DOC_URL)

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data["error"]["code"], "state_invalid")
        self.assertEqual(
            ScribeDocument.objects.filter(encounter=self.encounter).count(), 1
        )

    def test_unknown_state_is_refused(self, get, _search):
        self.client.force_authenticate(None)
        resp = self.client.get(
            "/api/care_scribe/scribe/return/", {"state": "made-up", "doc_url": DOC_URL}
        )
        self.assertEqual(resp.status_code, 400)
        get.assert_not_called()

    def test_doc_url_on_another_host_is_never_fetched(self, get, _search):
        _public_key, callback_url = self.start()

        resp = self.come_back(callback_url, doc_url="https://attacker.example/note.jwe")

        self.assertBackWithError(resp, "doc_host_not_allowed")
        get.assert_not_called()
        self.assertFalse(ScribeDocument.objects.exists())

    def test_note_for_another_key_is_refused(self, get, _search):
        _public_key, callback_url = self.start()
        other = JsonWebKey.generate_key("RSA", 2048, is_private=True).as_dict()
        get.return_value = served(encrypt(BUNDLE, other))

        resp = self.come_back(callback_url, doc_url=DOC_URL)

        self.assertBackWithError(resp, "key_mismatch")
        self.assertFalse(ScribeDocument.objects.exists())

    def test_plain_json_note_is_refused(self, get, _search):
        _public_key, callback_url = self.start()
        get.return_value = served(json.dumps(BUNDLE))

        resp = self.come_back(callback_url, doc_url=DOC_URL)

        self.assertBackWithError(resp, "note_not_encrypted")

    def test_failed_download_goes_back_with_an_error(self, get, _search):
        _public_key, callback_url = self.start()
        get.return_value = served("", status_code=403)

        resp = self.come_back(callback_url, doc_url=DOC_URL)

        self.assertBackWithError(resp, "doc_fetch_failed")

    def test_return_without_a_note_goes_back_with_an_error(self, get, _search):
        _public_key, callback_url = self.start()

        resp = self.come_back(callback_url)

        self.assertBackWithError(resp, "no_document")

    def test_vaarta_refusal_is_passed_back_to_the_encounter(self, get, _search):
        _public_key, callback_url = self.start()

        resp = self.come_back(
            callback_url, error="invalid_hfr_id", error_description="Unknown facility"
        )

        self.assertBackWithError(resp, "invalid_hfr_id")
        self.assertEqual(
            parse_qs(urlsplit(resp["Location"]).query)["error_description"],
            ["Unknown facility"],
        )
        get.assert_not_called()


class KeepLatestFhirTests(SimpleTestCase):
    def test_raw_bundles_go_to_the_local_dump_when_it_is_present(self):
        dump = mock.Mock()
        with mock.patch("care_scribe.api.vaarta_return.dump_latest_fhir", dump):
            keep_latest_fhir([{"resourceType": "Bundle"}], "s-1")
        dump.assert_called_once_with([{"resourceType": "Bundle"}], "s-1")

    def test_a_failed_dump_does_not_fail_the_return(self):
        dump = mock.Mock(side_effect=OSError("disk full"))
        with mock.patch("care_scribe.api.vaarta_return.dump_latest_fhir", dump):
            keep_latest_fhir([{"resourceType": "Bundle"}], "s-1")

    def test_nothing_happens_without_the_local_module(self):
        with mock.patch("care_scribe.api.vaarta_return.dump_latest_fhir", None):
            keep_latest_fhir([{"resourceType": "Bundle"}], "s-1")
