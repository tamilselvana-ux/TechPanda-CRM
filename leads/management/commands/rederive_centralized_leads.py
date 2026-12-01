import logging
from django.core.management.base import BaseCommand
from django.db import transaction
from branches.models import Branch
from leads.models import Lead

logger = logging.getLogger(__name__)

# Branch matching keywords
BRANCH_KEYWORDS = [
    ('Anna Nagar', ['anna nagar', 'annanagar']),
    ('Velachery', ['velachery']),
    ('T. Nagar', ['t nagar', 't. nagar', 't.nagar', 'tnagar']),
    ('Tambaram', ['tambaram']),
    ('Porur', ['porur']),
    ('Sholinganallur', ['sholinganallur', 'omr']),
    ('Coimbatore', ['coimbatore', 'cbe', 'covai']),
]

def match_branch_from_text(text: str) -> str:
    if not text:
        return ""
    t = text.lower()
    for branch_name, keywords in BRANCH_KEYWORDS:
        for kw in keywords:
            if kw in t:
                return branch_name
    return ""


class Command(BaseCommand):
    help = (
        "Re-derives the branch for any leads previously saved with 'Centralized (All Branches)'. "
        "Resolution order: Form name keywords > Page branch > Assigned telecaller branch > No branch."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Simulate re-derivation without saving changes to the database.',
        )

    def handle(self, *args, **options):
        dry_run = options.get('dry_run', False)

        centralized_branch = Branch.objects.filter(name__icontains='centralized').first()
        if not centralized_branch:
            self.stdout.write(self.style.WARNING("No 'Centralized' branch found in database. Nothing to fix."))
            return

        leads = Lead.objects.filter(branch=centralized_branch).select_related('assigned_telecaller', 'assigned_telecaller__branch')
        total_count = leads.count()

        self.stdout.write(f"Found {total_count} leads currently assigned to '{centralized_branch.name}'.")
        if total_count == 0:
            self.stdout.write(self.style.SUCCESS("All leads are clean! No centralized leads found."))
            return

        # Pre-cache operational branches
        branch_cache = {b.name.lower(): b for b in Branch.objects.exclude(name__icontains='centralized')}

        from fb_leads.models import FacebookLead, FacebookPage
        page_branch_cache = {}
        for p in FacebookPage.objects.select_related('branch'):
            if p.branch and 'centralized' not in p.branch.name.lower():
                page_branch_cache[p.page_id] = p.branch

        updates = []
        for lead in leads:
            target_branch = None
            resolution_reason = "No branch"

            # Check related FacebookLead
            fb_lead = FacebookLead.objects.filter(lead=lead).select_related('fb_page', 'fb_page__branch').first()

            # Step 1: Form Name keyword
            if fb_lead and fb_lead.form_name:
                matched_name = match_branch_from_text(fb_lead.form_name)
                if matched_name and matched_name.lower() in branch_cache:
                    target_branch = branch_cache[matched_name.lower()]
                    resolution_reason = f"Form Name keyword ('{matched_name}')"

            # Step 2: Page Branch
            if not target_branch and fb_lead:
                # Check linked page
                if fb_lead.fb_page and fb_lead.fb_page.branch and 'centralized' not in fb_lead.fb_page.branch.name.lower():
                    target_branch = fb_lead.fb_page.branch
                    resolution_reason = f"Page branch ({fb_lead.fb_page.page_name} -> {target_branch.name})"
                elif fb_lead.page_id == '1160848877117619' and 'anna nagar' in branch_cache:
                    target_branch = branch_cache['anna nagar']
                    resolution_reason = "Anna Nagar Ads Page ID (1160848877117619)"
                elif fb_lead.page_id in page_branch_cache:
                    target_branch = page_branch_cache[fb_lead.page_id]
                    resolution_reason = f"Page ID cache ({fb_lead.page_id} -> {target_branch.name})"

            # Step 3: Assigned Telecaller's Branch
            if not target_branch and lead.assigned_telecaller and lead.assigned_telecaller.branch:
                t_branch = lead.assigned_telecaller.branch
                if 'centralized' not in t_branch.name.lower():
                    target_branch = t_branch
                    resolution_reason = f"Assigned Telecaller branch ({lead.assigned_telecaller.username} -> {target_branch.name})"

            target_name = target_branch.name if target_branch else "None (No branch)"
            updates.append((lead, target_branch, resolution_reason))
            self.stdout.write(f"  Lead #{lead.id} ({lead.name or lead.phone}): Centralized -> {target_name} [{resolution_reason}]")

        if dry_run:
            self.stdout.write(self.style.WARNING(f"\n[DRY RUN] Would update {len(updates)} leads. No changes committed."))
        else:
            with transaction.atomic():
                for lead, target_branch, reason in updates:
                    lead.branch = target_branch
                    lead.save(update_fields=['branch', 'updated_at'])
            self.stdout.write(self.style.SUCCESS(f"\n[SUCCESS] Successfully re-derived branches for {len(updates)} leads!"))
