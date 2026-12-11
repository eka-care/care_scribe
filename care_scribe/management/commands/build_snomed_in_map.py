from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from care_scribe.snomed_in import MAP_FILE, build_map, write_map


class Command(BaseCommand):
    help = "Rebuild the India brand to International generic map from a SNOMED CT India drug extension RF2 Snapshot folder"

    def add_arguments(self, parser):
        parser.add_argument(
            "folder", help="folder holding sct2_*_Snapshot_IN1000189_*.txt"
        )
        parser.add_argument("--out", default=str(MAP_FILE))

    def handle(self, *args, folder, out, **options):
        path = Path(folder)
        try:
            mapping = build_map(path)
        except ValueError as e:
            raise CommandError(
                f"expected one RF2 Snapshot file of each kind in {path}"
            ) from e
        write_map(mapping, Path(out))
        self.stdout.write(
            f"wrote {len(mapping['generic'])} brands (release {mapping['release']}) to {out}"
        )
