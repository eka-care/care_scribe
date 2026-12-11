import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from care_scribe.snomed_in import build_map, is_india_code

RELEASE = "IN1000189_20260313T120000Z"
DOLO_650 = "1148541000189109"  # branded clinical drug, International parent only
DOLO = "981401000189107"  # branded medicinal product
INDIA_COMBO = "2123061000189107"  # branded clinical drug whose generic is India-only
INDIA_GENERIC = "2480081000189104"
TWO_PARENTS = "854101000189100"  # branded clinical drug with two International parents
PARACETAMOL_650 = "370151002"


def write(folder: Path, kind: str, header: str, rows: list[list[str]]) -> None:
    lines = [header] + ["\t".join(r) for r in rows]
    (folder / f"sct2_{kind}_{RELEASE}.txt").write_text("\n".join(lines) + "\n")


def is_a(source: str, destination: str, active: str = "1") -> list[str]:
    return [
        "r",
        "20260313",
        active,
        "m",
        source,
        destination,
        "0",
        "116680003",
        "x",
        "y",
    ]


def fsn(concept: str, term: str) -> list[str]:
    return ["d", "20260313", "1", "m", concept, "en", "900000000000003001", term, "c"]


class BuildMapTests(SimpleTestCase):
    def build(self) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            concepts = [DOLO_650, DOLO, INDIA_COMBO, INDIA_GENERIC, TWO_PARENTS]
            write(
                folder,
                "Concept_Snapshot",
                "id\teffectiveTime\tactive\tmoduleId\tdefinitionStatusId",
                [[c, "20260313", "1", "m", "d"] for c in concepts],
            )
            write(
                folder,
                "Description_Snapshot-en",
                "id\teffectiveTime\tactive\tmoduleId\tconceptId\tlanguageCode\ttypeId\tterm\tcaseSignificanceId",
                [
                    fsn(DOLO_650, "Dolo 650 mg oral tablet (real clinical drug)"),
                    fsn(DOLO, "Dolo (paracetamol) (real medicinal product)"),
                    fsn(INDIA_COMBO, "Maxclopar SP oral tablet (real clinical drug)"),
                    fsn(INDIA_GENERIC, "Losartan and levamlodipine (clinical drug)"),
                    fsn(TWO_PARENTS, "Zifi o oral tablet (real clinical drug)"),
                ],
            )
            write(
                folder,
                "Relationship_Snapshot",
                "id\teffectiveTime\tactive\tmoduleId\tsourceId\tdestinationId\trelationshipGroup\ttypeId\tcharacteristicTypeId\tmodifierId",
                [
                    is_a(DOLO_650, PARACETAMOL_650),
                    is_a(DOLO_650, DOLO),
                    is_a(DOLO_650, "999999999", active="0"),
                    is_a(DOLO, "90332006"),
                    is_a(INDIA_COMBO, INDIA_GENERIC),
                    is_a(TWO_PARENTS, "111111111"),
                    is_a(TWO_PARENTS, "222222222"),
                ],
            )
            return build_map(folder)

    def test_brand_maps_to_its_single_international_parent(self):
        mapping = self.build()

        self.assertEqual(mapping["release"], "20260313T120000Z")
        self.assertEqual(mapping["generic"], {DOLO_650: PARACETAMOL_650})

    def test_india_codes_are_told_by_their_namespace(self):
        self.assertTrue(is_india_code(DOLO_650))
        self.assertFalse(is_india_code(PARACETAMOL_650))
        self.assertFalse(is_india_code("386661006"))
