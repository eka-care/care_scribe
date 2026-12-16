import logging
from urllib.parse import urlencode

from care.emr.models.encounter import Encounter
from care.emr.models.questionnaire import FormSubmission, Questionnaire
from care.security.authorization.base import AuthorizationController
from care.users.models import User
from care.utils.time_util import care_now
from django.db import transaction
from django.http import HttpResponseRedirect
from pydantic import ValidationError
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from care_scribe.fhir import request as fhir
from care_scribe.fhir.lookups import bundle_lookups
from care_scribe.fhir.service import InvalidEntryError
from care_scribe.handoff import (
    Handoff,
    HandoffError,
    decrypt_note,
    encounter_path,
    fetch_note,
    plugin_setting,
    state_ref,
    take_handoff,
)
from care_scribe.ingest.coding import prefetched_codes

try:  # local debugging module, gitignored: absent everywhere else
    from care_scribe.local_fhir_dump import dump_latest_fhir
except ImportError:
    dump_latest_fhir = None
from care_scribe.models import ScribeDocument
from care_scribe.vaarta_draft import build_answers, draft_responses, save_draft

logger = logging.getLogger(__name__)

MAX_NOTES = 10


def fields(values: dict) -> str:
    """key=value pairs for the message itself: CARE's log format prints the message, not extra."""
    return " ".join(f"{k}={v}" for k, v in values.items() if v not in ("", None))


def error_paths(errors: list) -> str:
    """Where validation failed, as field path and error type only; never the values."""
    return "; ".join(
        f"{'.'.join(str(p) for p in err.get('loc', ()))}:{err.get('type', '')}"
        for err in errors[:8]
    )


def vaarta_questionnaire() -> Questionnaire | None:
    """The current revision of the questionnaire Vaarta notes are drafted into."""
    return Questionnaire.objects.filter(
        slug=plugin_setting("VAARTA_QUESTIONNAIRE"),
        status="active",
        latest_revision__isnull=True,
    ).first()


def read_notes(
    handoff: Handoff, doc_urls: list[str], session_id: str
) -> list[fhir.Request]:
    """Fetches, decrypts and checks every note before anything is saved."""
    bundles = [decrypt_note(fetch_note(doc_url), handoff) for doc_url in doc_urls]
    keep_latest_fhir(bundles, session_id)
    notes = []
    for bundle in bundles:
        try:
            notes.append(
                fhir.Request.model_validate(
                    {"bundle": bundle, "session_id": session_id}
                )
            )
        except ValidationError as e:
            raise HandoffError(
                "bundle_invalid",
                error_paths(e.errors(include_url=False, include_input=False)),
            ) from e
    return notes


def keep_latest_fhir(bundles: list[dict], session_id: str) -> None:
    """Writes the raw bundles to the local debug file when that module is present; never fails the return."""
    if dump_latest_fhir is None:
        return
    try:
        dump_latest_fhir(bundles, session_id)
    except OSError:
        logger.warning(
            "vaarta fhir dump failed step=read_notes reason=%s",
            "fhir_dump_failed",
            exc_info=True,
        )


def earlier_draft(
    notes: list[fhir.Request], encounter: Encounter
) -> FormSubmission | None:
    """The open draft these notes already made, so a repeated publish reopens it instead of making another."""
    documents = list(
        ScribeDocument.objects.filter(
            document_id__in=[n.bundle.document_id for n in notes]
        )
    )
    if any(d.encounter_id != encounter.id for d in documents):
        raise HandoffError("document_in_other_encounter")
    if not documents:
        return None
    draft_ids = {d.result.get("draft_id") for d in documents}
    if None in draft_ids:
        # Filed by the earlier direct-filing path; a draft now would file it twice.
        raise HandoffError("document_already_filed")
    if len(documents) < len(notes) or len(draft_ids) > 1:
        return None
    return FormSubmission.objects.filter(
        external_id=draft_ids.pop(), status="draft"
    ).first()


def draft_notes(
    handoff: Handoff,
    encounter: Encounter,
    user: User,
    doc_urls: list[str],
    session_id: str,
) -> tuple[Questionnaire, FormSubmission, dict]:
    """Saves the notes as one Vaarta questionnaire draft for the doctor; returns (questionnaire, draft, counts for the log)."""
    if not AuthorizationController.call(
        "can_submit_encounter_questionnaire_obj", user, encounter
    ):
        raise HandoffError("forbidden")
    if not doc_urls:
        raise HandoffError("no_document")
    if len(doc_urls) > MAX_NOTES:
        raise HandoffError("too_many_documents", f"{len(doc_urls)} doc_url")
    questionnaire = vaarta_questionnaire()
    if questionnaire is None:
        raise HandoffError(
            "questionnaire_missing", plugin_setting("VAARTA_QUESTIONNAIRE")
        )
    notes = read_notes(handoff, doc_urls, session_id)
    if (draft := earlier_draft(notes, encounter)) is not None:
        return questionnaire, draft, {"reused": True}

    bundles = [n.bundle for n in notes]
    lookups = set().union(*(bundle_lookups(b) for b in bundles))
    now = care_now()
    try:
        with prefetched_codes(lookups):
            answers = build_answers(
                bundles, encounter, user, questionnaire, now, session_id
            )
    except InvalidEntryError as e:
        # The entry's field names (never its values) show what shape the scribe sent.
        resource = next(
            (
                n.bundle.entry[e.index].resource
                for n in notes
                if e.index < len(n.bundle.entry)
            ),
            {},
        )
        raise HandoffError(
            "invalid_entry",
            f"{e}: {error_paths(e.errors)} fields={','.join(sorted(resource))}",
        ) from e
    responses, unmatched = draft_responses(answers, questionnaire)
    with transaction.atomic():
        draft = save_draft(questionnaire, encounter, user, responses)
        for note in notes:
            ScribeDocument.objects.create(
                document_id=note.bundle.document_id,
                session_id=session_id,
                encounter=encounter,
                published_at=note.bundle.timestamp or now,
                payload=note.model_dump(mode="json", by_alias=True),
                result={"draft_id": str(draft.external_id)},
                created_by=user,
            )
    return (
        questionnaire,
        draft,
        {**answers.counts(), "answered": len(responses), "unmatched": unmatched},
    )


class VaartaReturnView(APIView):
    """Vaarta sends the doctor's browser here on Publish; the one-time state is the only credential."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        params = request.query_params
        state = params.get("state", "")
        log = {
            "step": "vaarta_return",
            "state_ref": state_ref(state) if state else "",
            "session_id": params.get("session_id", "")[:64],
        }
        handoff = take_handoff(state)
        encounter = user = None
        if handoff is not None:
            encounter = (
                Encounter.objects.select_related("facility", "patient")
                .filter(id=handoff.encounter_id)
                .first()
            )
            user = User.objects.filter(id=handoff.user_id, is_active=True).first()
        if encounter is None or user is None:
            log.update(reason="state_invalid", status="refused")
            logger.warning("vaarta return refused %s", fields(log), extra=log)
            return Response(
                {
                    "error": {
                        "code": "state_invalid",
                        "message": "This Vaarta link has expired or was already used. Start Vaarta again from the encounter.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        log.update(
            user_id=str(user.external_id),
            encounter_id=str(encounter.external_id),
            facility_id=str(encounter.facility.external_id),
        )
        back = encounter_path(encounter)

        vaarta_error = params.get("error")
        if vaarta_error:
            log.update(
                reason="vaarta_refused",
                status="refused",
                vaarta_error=vaarta_error[:64],
            )
            logger.warning("vaarta refused the handoff %s", fields(log), extra=log)
            query = {"error": vaarta_error}
            if params.get("error_description"):
                query["error_description"] = params["error_description"]
            return HttpResponseRedirect(f"{back}/vaarta/return?{urlencode(query)}")

        doc_urls = params.getlist("doc_url")
        try:
            questionnaire, draft, counts = draft_notes(
                handoff, encounter, user, doc_urls, params.get("session_id", "")
            )
        except HandoffError as e:
            log.update(
                reason=e.reason,
                status="failed",
                notes=len(doc_urls),
                error=e.detail[:500],
            )
            logger.warning("vaarta return failed %s", fields(log), extra=log)
            return HttpResponseRedirect(
                f"{back}/vaarta/return?{urlencode({'error': e.reason})}"
            )

        log.update(
            status="drafted",
            notes=len(doc_urls),
            draft_id=str(draft.external_id),
            **counts,
        )
        logger.info("vaarta draft ready %s", fields(log), extra=log)
        return HttpResponseRedirect(landing_url(back, questionnaire, draft))


def landing_url(back: str, questionnaire: Questionnaire, draft: FormSubmission) -> str:
    """CARE's form for the questionnaire (its external id, not its slug), opened on the draft."""
    query = urlencode({"continue_draft": str(draft.external_id)})
    return f"{back}/questionnaire/{questionnaire.external_id}?{query}"
