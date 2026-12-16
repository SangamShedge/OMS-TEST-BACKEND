"""
Renumber the tables that are copied to live by SQL to 1, 2, 3 ... (MySQL / MariaDB only). Used by the super admin
API accounts/platform/renumber/ (batch 52) and the command renumber_location_master (batch 51c).

Order (rows that are exported come first, so the exported ids start at 1):
  state_master            state name
  district_master         state (new id), district name
  taluka_master           district (new id), taluka name
  pincode_office          pincode, office name
  tax_rules               current and later tax years first, then tax year, regime
  statutory_rate_configs  platform rows still in force first (organization IS NULL AND effective_to IS NULL),
                          then code, start date
  statutory_slabs         rows still in force first (effective_to IS NULL), then type, state, gender, income

Every column pointing at these tables follows the new ids (read from the models). AUTO_INCREMENT is reset, so the
next new row gets max id + 1. A second run finds nothing to change.
"""
from django.db import connection, transaction
from django.utils import timezone

OFFSET = 1_000_000_000
LOCATION_KEYS = ("state", "district", "taluka", "office")
PLATFORM_KEYS = ("tax_rule", "rate_config", "slab")


class RenumberError(Exception):
    pass


def _q(name):
    return connection.ops.quote_name(name)


def _specs():
    from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster
    from app.payroll.models import StatutoryRateConfig, StatutorySlab
    from app.tax.engine import tax_year_for
    from app.tax.models import TaxRule
    year = tax_year_for(timezone.localdate())
    t = {k: _q(m._meta.db_table) for k, m in (("state", StateMaster), ("district", DistrictMaster),
                                               ("taluka", TalukaMaster), ("office", PincodeOffice),
                                               ("tax_rule", TaxRule), ("rate_config", StatutoryRateConfig),
                                               ("slab", StatutorySlab))}
    return [
        ("state", StateMaster, f"SELECT id, ROW_NUMBER() OVER (ORDER BY state_name, id) FROM {t['state']}", True),
        ("district", DistrictMaster,
         f"SELECT d.id, ROW_NUMBER() OVER (ORDER BY ms.new_id, d.district_name, d.id) FROM {t['district']} d "
         f"JOIN lm_map_state ms ON ms.old_id = d.state_id", True),
        ("taluka", TalukaMaster,
         f"SELECT x.id, ROW_NUMBER() OVER (ORDER BY md.new_id, x.taluka_name, x.id) FROM {t['taluka']} x "
         f"JOIN lm_map_district md ON md.old_id = x.district_id", True),
        ("office", PincodeOffice,
         f"SELECT id, ROW_NUMBER() OVER (ORDER BY pincode, office_name, id) FROM {t['office']}", False),
        ("tax_rule", TaxRule,
         f"SELECT id, ROW_NUMBER() OVER (ORDER BY (tax_year >= {int(year)}) DESC, tax_year, regime, id) "
         f"FROM {t['tax_rule']}", False),
        ("rate_config", StatutoryRateConfig,
         f"SELECT id, ROW_NUMBER() OVER (ORDER BY (organization_id IS NULL AND effective_to IS NULL) DESC, "
         f"component_code, effective_from, id) FROM {t['rate_config']}", False),
        ("slab", StatutorySlab,
         f"SELECT s.id, ROW_NUMBER() OVER (ORDER BY (s.effective_to IS NULL) DESC, s.slab_type, "
         f"COALESCE(ms.new_id, 0), s.gender, s.is_february_override, s.income_from, s.id) FROM {t['slab']} s "
         f"LEFT JOIN lm_map_state ms ON ms.old_id = s.state_id", False),
    ]


def _links(model):
    """Every foreign key / one-to-one pointing at model, hidden ones (related_name="+") included."""
    return [r.field for r in model._meta.get_fields(include_hidden=True)
            if r.auto_created and not r.concrete and (r.one_to_many or r.one_to_one)]


def renumber(apply=False, keys=LOCATION_KEYS + PLATFORM_KEYS):
    """Report {"tables": [...], "references": [...], "applied", "changes"}. apply=True renumbers.
    The location maps are always built (the slab order needs the new state ids)."""
    if connection.vendor != "mysql":
        raise RenumberError("Renumbering works on MySQL / MariaDB only.")
    specs = [s for s in _specs() if s[0] in set(keys) | {"state", "district"}]
    chosen = set(keys)
    with connection.cursor() as cur:
        names = ", ".join(f"lm_map_{k}" for k, *_ in specs)
        cur.execute(f"DROP TEMPORARY TABLE IF EXISTS {names}")
        for key, model, select, strict in specs:
            mp = f"lm_map_{key}"
            cur.execute(f"CREATE TEMPORARY TABLE {mp} (old_id BIGINT PRIMARY KEY, new_id BIGINT NOT NULL)")
            cur.execute(f"INSERT INTO {mp} {select}")

        tables, refs, changes = [], [], 0
        for key, model, _select, strict in specs:
            if key not in chosen:
                continue
            t, mp = _q(model._meta.db_table), f"lm_map_{key}"
            cur.execute(f"SELECT COUNT(*), COALESCE(MAX(id), 0) FROM {t}")
            n, mx = cur.fetchone()
            cur.execute(f"SELECT COUNT(*), COALESCE(SUM(old_id <> new_id), 0) FROM {mp}")
            mapped, changed = cur.fetchone()
            if strict and mapped != n:
                raise RenumberError(f"{model._meta.db_table}: {n - mapped} row(s) point at a missing parent; fix "
                                    "them first (nothing changed).")
            changes += int(changed)
            tables.append({"table": model._meta.db_table, "rows": int(n), "max_id": int(mx),
                           "ids_changing": int(changed)})
            for f in _links(model):
                cur.execute(f"SELECT COUNT(*) FROM {_q(f.model._meta.db_table)} x JOIN {mp} m "
                            f"ON m.old_id = x.{_q(f.column)} WHERE m.old_id <> m.new_id")
                refs.append({"table": f.model._meta.db_table, "column": f.column, "map": mp,
                             "rows": int(cur.fetchone()[0])})

        report = {"applied": False, "changes": changes, "tables": tables,
                  "references": [{k: r[k] for k in ("table", "column", "rows")} for r in refs]}
        if not apply or changes == 0:
            cur.execute(f"DROP TEMPORARY TABLE IF EXISTS {names}")
            return report

        try:
            cur.execute("SET FOREIGN_KEY_CHECKS = 0")
            with transaction.atomic():
                for r in refs:
                    if r["rows"]:
                        c = _q(r["column"])
                        cur.execute(f"UPDATE {_q(r['table'])} x JOIN {r['map']} m ON m.old_id = x.{c} "
                                    f"SET x.{c} = m.new_id + {OFFSET}")
                for r in refs:
                    if r["rows"]:
                        c = _q(r["column"])
                        cur.execute(f"UPDATE {_q(r['table'])} SET {c} = {c} - {OFFSET} WHERE {c} > {OFFSET}")
                for key, model, _s, _strict in specs:
                    if key not in chosen:
                        continue
                    t = _q(model._meta.db_table)
                    cur.execute(f"UPDATE {t} x JOIN lm_map_{key} m ON m.old_id = x.id SET x.id = m.new_id + {OFFSET}")
                    cur.execute(f"UPDATE {t} SET id = id - {OFFSET} WHERE id > {OFFSET}")
        finally:
            cur.execute("SET FOREIGN_KEY_CHECKS = 1")
        for key, model, _s, _strict in specs:
            if key in chosen:
                cur.execute(f"ALTER TABLE {_q(model._meta.db_table)} AUTO_INCREMENT = 1")

        bad = []
        for key, model, _s, _strict in specs:
            if key not in chosen:
                continue
            t = _q(model._meta.db_table)
            cur.execute(f"SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(MIN(id), 0) FROM {t}")
            n, mx, mn = cur.fetchone()
            if n and (mx != n or mn != 1):
                bad.append(model._meta.db_table)
            for f in _links(model):
                cur.execute(f"SELECT COUNT(*) FROM {_q(f.model._meta.db_table)} x LEFT JOIN {t} p "
                            f"ON p.id = x.{_q(f.column)} WHERE x.{_q(f.column)} IS NOT NULL AND p.id IS NULL")
                if cur.fetchone()[0]:
                    bad.append(f"{f.model._meta.db_table}.{f.column}")
        cur.execute(f"DROP TEMPORARY TABLE IF EXISTS {names}")
    if bad:
        raise RenumberError(f"Check failed for: {', '.join(bad)}. Restore the backup.")
    report["applied"] = True
    return report
