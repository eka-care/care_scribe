import logging
from urllib.parse import urlencode

from care.emr.models.encounter import Encounter
from care.security.authorization.base import AuthorizationController
from care.utils.shortcuts import get_object_or_404
from django.urls import reverse
from pydantic import ValidationError
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from care_scribe.fhir import request as fhir
from care_scribe.fhir.service import InvalidEntryError, ingest_fhir_bundle
from care_scribe.handoff import plugin_setting, start_handoff, state_ref
from care_scribe.ingest import request as scribe
from care_scribe.ingest.filing import DocumentInOtherEncounterError
from care_scribe.ingest.service import ingest_scribe_document

logger = logging.getLogger(__name__)


class ScribeViewSet(viewsets.ViewSet):
    def get_authenticate_header(self, request):
        return "Bearer"

    def create(self, request, encounter_external_id=None):
        return self.file(
            request, encounter_external_id, scribe.Request, ingest_scribe_document
        )

    @action(detail=False, methods=["post"], url_path="fhir")
    def fhir(self, request, encounter_external_id=None):
        return self.file(
            request, encounter_external_id, fhir.Request, ingest_fhir_bundle
        )

    @action(detail=False, methods=["post"], url_path="handoff")
    def handoff(self, request, encounter_external_id=None):
        """A key for Vaarta to encrypt the note to, and the URL it sends the doctor back to."""
        encounter = get_object_or_404(Encounter, external_id=encounter_external_id)
        if not AuthorizationController.call(
            "can_submit_encounter_questionnaire_obj", request.user, encounter
        ):
            raise PermissionDenied
        public_key, state = start_handoff(request.user, encounter)
        base = plugin_setting("CALLBACK_BASE_URL").rstrip("/")
        path = f"{reverse('care_scribe_vaarta_return')}?{urlencode({'state': state})}"
        callback_url = f"{base}{path}" if base else request.build_absolute_uri(path)
        log = {
            "step": "handoff",
            "state_ref": state_ref(state),
            "user_id": str(request.user.external_id),
            "encounter_id": str(encounter.external_id),
            "facility_id": str(encounter.facility.external_id),
            "kid": public_key["kid"],
        }
        logger.info(
            "vaarta handoff started %s",
            " ".join(f"{k}={v}" for k, v in log.items()),
            extra=log,
        )
        return Response({"public_key": public_key, "callback_url": callback_url})

    def file(self, request, encounter_external_id, request_model, ingest):
        encounter = get_object_or_404(Encounter, external_id=encounter_external_id)
        if not AuthorizationController.call(
            "can_submit_encounter_questionnaire_obj", request.user, encounter
        ):
            raise PermissionDenied
        try:
            req = request_model.model_validate(request.data)
        except ValidationError as e:
            return Response(
                {
                    "errors": e.errors(
                        include_url=False, include_input=False, include_context=False
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            result, created = ingest(encounter, request.user, req)
        except InvalidEntryError as e:
            return Response(
                {
                    "error": {"code": "invalid_entry", "message": str(e)},
                    "errors": e.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except DocumentInOtherEncounterError:
            return Response(
                {
                    "error": {
                        "code": "document_in_other_encounter",
                        "message": "This document is already filed under another encounter",
                    }
                },
                status=status.HTTP_409_CONFLICT,
            )
        return Response(
            result, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )
