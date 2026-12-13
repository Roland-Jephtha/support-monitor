"""
Bulk-import accounts from the OutreachBrowser desktop app's SQLite database.

Usage:
    python manage.py import_profiles /path/to/app.db [--group-size 16] [--dry-run]

Reads the `profiles` table (and the discord.com login email from
`password_credentials`) and creates/updates one DiscordAccount per profile.
Accounts are seeded WITHOUT a token (status = NEEDS_TOKEN); tokens arrive later
from the desktop app's sync. Idempotent: safe to re-run.
"""

import os
import sqlite3

from django.core.management.base import BaseCommand, CommandError

from notifier.models import DiscordAccount


class Command(BaseCommand):
    help = "Import account profiles from the OutreachBrowser app.db into DiscordAccount rows."

    def add_arguments(self, parser):
        parser.add_argument("db_path", help="Path to the OutreachBrowser app.db file.")
        parser.add_argument(
            "--group-size",
            type=int,
            default=16,
            help="How many accounts per worker group (default 16 -> 64 accts = Groups 1-4).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would happen without writing to the database.",
        )

    def handle(self, *args, **options):
        db_path = options["db_path"]
        group_size = max(1, options["group_size"])
        dry_run = options["dry_run"]

        if not os.path.exists(db_path):
            raise CommandError(f"app.db not found: {db_path}")

        profiles = self._read_profiles(db_path)
        if not profiles:
            self.stdout.write(self.style.WARNING("No profiles found in app.db."))
            return

        used_labels = set()
        created_n = updated_n = 0

        for index, prof in enumerate(profiles):
            profile_id = prof["id"]
            name = (prof["name"] or "").strip() or f"Profile {profile_id}"
            email = (prof["email"] or "").strip()
            worker_group = index // group_size + 1
            notes = f"Email: {email or 'unknown'} | Mail: {prof['mail_provider'] or 'n/a'}"

            # Match on the stable OutreachBrowser profile id so every profile maps
            # to exactly one account (no accidental merges by shared email or name).
            account = DiscordAccount.objects.filter(
                source_profile_id=profile_id
            ).first()

            # Build a unique label (disambiguate duplicate names like "Aster").
            label = self._unique_label(
                name, used_labels, existing_pk=account.pk if account else None
            )
            used_labels.add(label)

            if account is None:
                if not dry_run:
                    account = DiscordAccount.objects.create(
                        label=label,
                        source_profile_id=profile_id,
                        source_email=email,
                        worker_group=worker_group,
                        is_active=bool(prof["is_active"]),
                        notes=notes,
                        status=DiscordAccount.STATUS_NEEDS_TOKEN,
                    )
                created_n += 1
                self.stdout.write(f"  + create  [G{worker_group}] {label}  <{email}>")
            else:
                account.label = label
                if email and not account.source_email:
                    account.source_email = email
                account.worker_group = worker_group
                account.is_active = bool(prof["is_active"])
                account.notes = notes
                # Only mark NEEDS_TOKEN if it still has no token (don't disturb live ones).
                if not account.token:
                    account.status = DiscordAccount.STATUS_NEEDS_TOKEN
                if not dry_run:
                    account.save()
                updated_n += 1
                self.stdout.write(f"  ~ update  [G{worker_group}] {label}  <{email}>")

        groups = (len(profiles) + group_size - 1) // group_size
        summary = (
            f"Imported {len(profiles)} profile(s): {created_n} created, "
            f"{updated_n} updated, across {groups} worker group(s)."
        )
        if dry_run:
            summary = "[DRY RUN] " + summary
        self.stdout.write(self.style.SUCCESS(summary))

    # ------------------------------------------------------------------ #
    @staticmethod
    def _read_profiles(db_path):
        """Read profiles + their first discord.com login email (read-only)."""
        uri = f"file:{db_path}?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        try:
            cur = con.cursor()
            rows = cur.execute(
                """
                SELECT p.id, p.name, p.mail_provider, p.is_active, p.sort_order,
                       (SELECT c.username FROM password_credentials c
                        WHERE c.profile_id = p.id AND c.origin LIKE '%discord%'
                        ORDER BY c.id LIMIT 1) AS email
                FROM profiles p
                ORDER BY p.sort_order, p.id
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    @staticmethod
    def _unique_label(base, used_labels, existing_pk=None):
        """Produce a label unique among this run and the DB (append a counter)."""
        base = base[:100]
        label = base
        i = 2
        while True:
            clash_run = label in used_labels
            qs = DiscordAccount.objects.filter(label=label)
            if existing_pk is not None:
                qs = qs.exclude(pk=existing_pk)
            clash_db = qs.exists()
            if not clash_run and not clash_db:
                return label
            suffix = f" ({i})"
            label = base[: 100 - len(suffix)] + suffix
            i += 1
