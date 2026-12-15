"""
Batch 51: field__codecontains=term — finds a code typed with or without hyphens / spaces, any case.
"EXP261215" finds "EXP-261215-07731"; "qs001" finds "QS001". Registered on CharField in AccountsConfig.ready().
"""
import re

from django.db.models import CharField, Lookup


class CodeContains(Lookup):
    lookup_name = "codecontains"

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        plain = re.sub(r"[\s\-]", "", str(self.rhs or "")).upper()
        plain = plain.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        # MySQL / MariaDB / PostgreSQL already use backslash as the LIKE escape (as Django's icontains does);
        # writing ESCAPE '\\' there breaks the SQL on MySQL (the backslash escapes the closing quote).
        escape = " ESCAPE '\\'" if connection.vendor == "sqlite" else ""
        return f"UPPER(REPLACE({lhs}, '-', '')) LIKE %s{escape}", list(lhs_params) + [f"%{plain}%"]


def register():
    CharField.register_lookup(CodeContains)
