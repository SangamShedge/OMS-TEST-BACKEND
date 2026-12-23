import os
import shutil
import tempfile
import subprocess
import logging

from django.conf import settings
from django.core.files import File
from django.db import connection
from django.core.files.storage import default_storage
from django.utils import timezone

from .models import DatabaseBackup

logger = logging.getLogger(__name__)

def get_mysql_config():

    db_config = connection.settings_dict

    if db_config.get("ENGINE") != "django.db.backends.mysql":
        raise ValueError("Database backup supports MySQL only.")

    return {
        "name": db_config.get("NAME"),
        "user": db_config.get("USER"),
        "password": db_config.get("PASSWORD"),
        "host": db_config.get("HOST") or "localhost",
        "port": str(db_config.get("PORT") or "3306"),
    }

def get_mysql_environment(config):

    env = os.environ.copy()

    # MYSQL_PWD avoids putting the database password
    # directly in the command-line arguments.
    env["MYSQL_PWD"] = config["password"] or ""

    return env

def get_mysql_command_arguments(config):

    return [
        "--user=" + config["user"],
        "--host=" + config["host"],
        "--port=" + config["port"],
        "--default-character-set=utf8mb4",
    ]

def create_database_backup(created_by):

    config = get_mysql_config()

    mysql_dump = (
        os.getenv("MYSQLDUMP_PATH")
        or shutil.which("mysqldump")
    )

    if not mysql_dump:
        raise RuntimeError(
            "mysqldump executable not found on the server."
        )

    temp_path = None
    backup = None

    try:

        with tempfile.NamedTemporaryFile(
            suffix=".sql",
            prefix="office_management_backup_",
            delete=False
        ) as temp_file:

            temp_path = temp_file.name

            command = [
                mysql_dump,
                *get_mysql_command_arguments(config),
                "--single-transaction",
                "--quick",
                "--routines",
                "--triggers",
                "--events",
                "--hex-blob",
                "--add-drop-table",
                "--no-tablespaces",
                config["name"],
            ]

            result = subprocess.run(
                command,
                stdout=temp_file,
                stderr=subprocess.PIPE,
                env=get_mysql_environment(config),
                timeout=getattr(
                    settings,
                    "DATABASE_BACKUP_TIMEOUT",
                    3600
                ),
            )

            if result.returncode != 0:
                error = result.stderr.decode(
                    "utf-8",
                    errors="replace"
                )

                logger.error(
                    "MySQL backup failed: %s",
                    error
                )

                raise RuntimeError(
                    "Unable to generate MySQL database backup."
                )

        file_size = os.path.getsize(temp_path)

        if file_size <= 0:
            raise RuntimeError("Generated SQL backup is empty.")

        timestamp = timezone.localtime().strftime(
            "%d_%m_%y_%H_%M_%S"
        )

        filename = (
            f"office_management_backup_{timestamp}.sql"
        )

        backup = DatabaseBackup(
            created_by=created_by,
            file_size=file_size,
        )

        with open(temp_path, "rb") as sql_file:
            backup.file.save(
                filename,
                File(sql_file),
                save=False
            )

        backup.save()

        return backup

    except Exception:

        if backup and backup.file and backup.file.name:
            try:
                default_storage.delete(backup.file.name)
            except Exception:
                logger.exception(
                    "Failed to remove incomplete backup from storage."
                )

        raise

    finally:

        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

def restore_database_from_upload(uploaded_file):

    config = get_mysql_config()

    mysql_client = (
        os.getenv("MYSQL_CLIENT_PATH")
        or shutil.which("mysql")
    )

    if not mysql_client:
        raise RuntimeError(
            "mysql client executable not found on the server."
        )

    temp_path = None

    try:

        with tempfile.NamedTemporaryFile(
            suffix=".sql",
            prefix="office_management_restore_",
            delete=False
        ) as temp_file:

            temp_path = temp_file.name

            for chunk in uploaded_file.chunks():
                temp_file.write(chunk)

        if os.path.getsize(temp_path) <= 0:
            raise ValueError("Uploaded SQL file is empty.")

        command = [
            mysql_client,
            *get_mysql_command_arguments(config),
            config["name"],
        ]

        # Close Django's connection before replacing database tables.
        connection.close()

        with open(temp_path, "rb") as sql_file:

            result = subprocess.run(
                command,
                stdin=sql_file,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=get_mysql_environment(config),
                timeout=getattr(
                    settings,
                    "DATABASE_RESTORE_TIMEOUT",
                    3600
                ),
            )

        if result.returncode != 0:

            error = result.stderr.decode(
                "utf-8",
                errors="replace"
            )

            logger.error(
                "MySQL database restore failed: %s",
                error
            )

            raise RuntimeError(
                "Database restore failed. "
                "The database may be partially restored."
            )

        return True

    finally:

        connection.close()

        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


# =========================================================
# Batch 60: automatic daily backup (beat "database-auto-backup", ~01:15)
# =========================================================

def run_auto_backup(force=False):
    """Make one AUTO backup when automatic backups are switched on (or force). Never raises.
    A failure is saved on BackupSettings and the platform team is alerted (in-app + email)."""
    import time as _time
    from .models import BackupSettings
    st = BackupSettings.get()
    if not st.auto_backup_enabled and not force:
        return {"status": "OFF"}
    started = _time.monotonic()
    st.last_run_at = timezone.now()
    try:
        backup = create_database_backup(created_by=None)
        backup.kind = "AUTO"
        backup.duration_seconds = int(_time.monotonic() - started)
        backup.save(update_fields=["kind", "duration_seconds"])
        st.last_status, st.last_error, st.last_backup = "DONE", "", backup
        st.save(update_fields=["last_run_at", "last_status", "last_error", "last_backup", "updated_at"])
        return {"status": "DONE", "backup_id": backup.id, "file_size": backup.file_size}
    except Exception as exc:                                   # noqa: BLE001
        logger.exception("Automatic database backup failed.")
        st.last_status, st.last_error = "FAILED", f"{type(exc).__name__}: {str(exc)[:500]}"
        st.save(update_fields=["last_run_at", "last_status", "last_error", "updated_at"])
        try:
            from app.platform_support.alerts import platform_alert
            platform_alert("BACKUP_FAILED", "Automatic database backup failed",
                           f"The daily backup at {timezone.localtime(st.last_run_at):%d %b %Y %H:%M} failed: "
                           f"{st.last_error}\nCheck the server (mysqldump, disk, file storage) and run a manual "
                           f"backup.", priority="HIGH", on_commit=False)
        except Exception:                                      # noqa: BLE001
            logger.exception("Backup failure alert failed.")
        return {"status": "FAILED", "error": st.last_error}


def backup_settings_row(st=None):
    from app.storage_manager.services import DB_BACKUP_DEFAULT_KEEP
    from app.storage_manager.models import StoragePolicy
    from .models import BackupSettings
    st = st or BackupSettings.get()
    pol = StoragePolicy.objects.filter(category="DB_BACKUPS").first()
    last_ok = DatabaseBackup.objects.filter(kind="AUTO").order_by("-created_at").first()
    return {
        "auto_backup_enabled": st.auto_backup_enabled, "runs_at": "01:15 (server time zone)",
        "keep_auto_backups": (pol.keep_last if pol and pol.keep_last else DB_BACKUP_DEFAULT_KEEP),
        "cleanup_rule_enabled": bool(pol.enabled) if pol else True,
        "keep_manual_days": st.keep_manual_days, "last_run_at": st.last_run_at, "last_status": st.last_status or None,
        "last_error": st.last_error or None,
        "last_auto_backup": ({"id": last_ok.id, "created_at": last_ok.created_at, "file_size": last_ok.file_size}
                             if last_ok else None),
        "counts": {"auto": DatabaseBackup.objects.filter(kind="AUTO").count(),
                   "manual": DatabaseBackup.objects.filter(kind="MANUAL").count()},
        "updated_at": st.updated_at,
    }
