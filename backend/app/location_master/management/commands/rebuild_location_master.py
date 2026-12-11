"""
Delete the location master (talukas, districts, pincode directory — and with --with-states the states too)
and recreate it from the India Post files, in one transaction.

    python manage.py rebuild_location_master --offices <current file> --talukas <old file> [--with-states]
                                             [--report <file.csv>] [--dry-run] --confirm

Nothing outside location_master points to districts or talukas, so they are simply deleted and recreated.
States ARE used elsewhere (employee work state, payroll PT / LWF state, statutory slabs, branches,
recruitment ...). Without --with-states the state rows are kept (same ids, names set to the official
spelling by the import). With --with-states they are deleted and recreated too; every link to a state is
remembered by name first and put back on the new row afterwards (Orissa = Odisha etc.). Links whose state
is not in the files are listed and left empty.
--dry-run   does everything, prints the result, rolls back
--confirm   required to run without --dry-run
"""
from collections import defaultdict
from io import StringIO

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster
from app.location_master.pincode import key


class DryRun(Exception):
    pass


def state_links():
    """Every (model, field) outside location_master that points to StateMaster."""
    out = []
    for rel in StateMaster._meta.get_fields(include_hidden=True):
        if rel.auto_created and not rel.concrete and (rel.one_to_many or rel.one_to_one):
            model = rel.related_model
            if model._meta.app_label != "location_master":
                out.append((model, rel.field.name))
    return out


class Command(BaseCommand):
    help = "Delete and recreate the location master from the pincode files."

    def add_arguments(self, parser):
        parser.add_argument("--offices", required=True)
        parser.add_argument("--talukas")
        parser.add_argument("--with-states", action="store_true")
        parser.add_argument("--report")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--confirm", action="store_true")

    def handle(self, *args, **opt):
        if not opt["dry_run"] and not opt["confirm"]:
            raise CommandError("This deletes the location master. Run with --dry-run first, then add --confirm.")
        w = self.stdout.write
        try:
            with transaction.atomic():
                self.rebuild(opt, w)
                if opt["dry_run"]:
                    raise DryRun()
        except DryRun:
            w("Dry run: everything rolled back, nothing changed.")
            return
        w(self.style.SUCCESS("Location master rebuilt."))

    def rebuild(self, opt, w):
        w(f"Before: states {StateMaster.objects.count()}, districts {DistrictMaster.objects.count()}, "
          f"talukas {TalukaMaster.objects.count()}, pincode offices {PincodeOffice.objects.count()}")

        saved = []                       # (model, field, pk, state key, state name)
        if opt["with_states"]:
            names = dict(StateMaster.objects.values_list("id", "state_name"))
            for model, field in state_links():
                for pk, sid in model._base_manager.exclude(**{field: None}).values_list("pk", field + "_id"):
                    saved.append((model, field, pk, key(names[sid]), names[sid]))
            per = defaultdict(int)
            for model, field, *_ in saved:
                per[f"{model._meta.label}.{field}"] += 1
            w(f"State links remembered: {len(saved)}" + (" (" + ", ".join(f"{k} {v}" for k, v in sorted(per.items())) + ")" if per else ""))

        PincodeOffice.objects.all().delete()
        TalukaMaster.objects.all().delete()
        DistrictMaster.objects.all().delete()
        if opt["with_states"]:
            StateMaster.objects.all().delete()       # links become empty (SET_NULL) and are restored below
        w("Deleted: pincode offices, talukas, districts" + (", states" if opt["with_states"] else ""))

        out = StringIO()
        kwargs = {"offices": opt["offices"], "stdout": out}
        if opt.get("talukas"):
            kwargs["talukas"] = opt["talukas"]
        if opt.get("report"):
            kwargs["report"] = opt["report"]
        call_command("import_pincodes", **kwargs)
        for line in out.getvalue().splitlines():
            if line.startswith(("Post offices", "Pincodes with", "States:", "Districts:", "Talukas:", "Master changes")):
                w(line)

        if opt["with_states"]:
            index = {key(s.state_name): s for s in StateMaster.objects.all()}
            restored, missing = 0, defaultdict(int)
            for model, field, pk, k, name in saved:
                st = index.get(k)
                if st is None:
                    missing[name] += 1
                    continue
                model._base_manager.filter(pk=pk).update(**{field: st})
                restored += 1
            w(f"State links restored: {restored}/{len(saved)}")
            for name, n in sorted(missing.items()):
                w(self.style.WARNING(f"  not in the files, link left empty: {name} ({n})"))

        w(f"After: states {StateMaster.objects.count()}, districts {DistrictMaster.objects.count()}, "
          f"talukas {TalukaMaster.objects.count()}, pincode offices {PincodeOffice.objects.count()}")
