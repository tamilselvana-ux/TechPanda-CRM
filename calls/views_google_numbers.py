from __future__ import annotations

"""
Master Setup -> Google Call Numbers (Admin / Superadmin only): list, add, edit, activate / deactivate.
Never hard-deleted. Every change is a POST with CSRF.
"""

from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.permissions import admin_required
from branches.models import Branch

from .models import CallDevice, CallEvent, GoogleCallNumber, format_google_number, normalize_google_number


class GoogleCallNumberForm(forms.ModelForm):
    number = forms.CharField(max_length=20, help_text="10-digit number, e.g. 98846 78282 or +91 98846 78282")

    class Meta:
        model = GoogleCallNumber
        fields = ['number', 'label', 'branch', 'device', 'sim_account_id', 'is_active']
        widgets = {
            'label': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. T. Nagar primary'}),
            'branch': forms.Select(attrs={'class': 'form-select'}),
            'device': forms.Select(attrs={'class': 'form-select'}),
            'sim_account_id': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. 1 (blank = only Google SIM in that phone)'}),
        }
        labels = {'device': 'Phone (Call Sync device)', 'sim_account_id': 'SIM account id', 'is_active': 'Active'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['number'].widget.attrs.update({'class': 'form-control', 'placeholder': '98846 78282'})
        self.fields['branch'].queryset = Branch.objects.filter(status='Active').exclude(name__icontains='centralized').order_by('name')
        self.fields['device'].queryset = CallDevice.objects.select_related('user').order_by('user__first_name', 'user__username')
        self.fields['device'].required = False
        self.fields['device'].label_from_instance = lambda d: (
            f"{d.user.get_full_name() or d.user.username} ({d.user.username})"
            + (f" - app reports SIM {d.google_sim}" if d.google_sim and d.google_sim != 'all' else ''))

    def clean_number(self):
        number = normalize_google_number(self.cleaned_data.get('number'))
        if not number:
            raise forms.ValidationError("Enter a 10-digit phone number.")
        clash = GoogleCallNumber.objects.filter(number=number)
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise forms.ValidationError("This number is already in the list.")
        return number

    def clean_sim_account_id(self):
        value = str(self.cleaned_data.get('sim_account_id') or '').strip()
        return value or None

    def clean(self):
        data = super().clean()
        device, sim, active = data.get('device'), data.get('sim_account_id'), data.get('is_active')
        if device and active:
            same = GoogleCallNumber.objects.filter(device=device, is_active=True, sim_account_id=sim)
            if self.instance.pk:
                same = same.exclude(pk=self.instance.pk)
            if same.exists():
                raise forms.ValidationError(
                    "Another active number is already on this phone with the same SIM account id; "
                    "set a different SIM account id so calls can be told apart.")
        return data


@admin_required
def google_call_numbers(request):
    """List + add form (POST adds)."""
    form = GoogleCallNumberForm(initial={'is_active': True})
    if request.method == 'POST':
        form = GoogleCallNumberForm(request.POST)
        if form.is_valid():
            obj = form.save()
            messages.success(request, f"Google number {obj.formatted} added for {obj.branch.name}.")
            return redirect('google_call_numbers')
    numbers = list(GoogleCallNumber.objects.select_related('branch', 'device', 'device__user')
                   .order_by('-is_active', 'branch__name', 'number'))
    _annotate_reporting(numbers)
    return render(request, 'admin/google_call_numbers.html', {
        'numbers': numbers, 'form': form,
        'unmapped': sum(1 for n in numbers if n.is_active and n.device_id is None),
        'unreported': [n for n in numbers if n.is_active and not n.reporting_phones],
        'any_reports': any(n.reporting_phones for n in numbers),
        'phones': call_sync_phones(numbers),
    })


def call_sync_phones(numbers):
    """
    Call Sync phones that take Google calls (mapped to a number, reporting numbers, or with synced calls):
    user, app version, and whether the app sends the Google number with each call (v1.3+:
    X-Google-Numbers header / receiving_number) - "sending number: yes / no".
    """
    from django.db.models import Count, Max, Q
    mapped_ids = {n.device_id for n in numbers if n.device_id}
    devices = (CallDevice.objects.select_related('user')
               .annotate(n_calls=Count('calls'), last_call=Max('calls__started_at'),
                         last_numbered_call=Max('calls__started_at', filter=~Q(calls__receiving_number='')))
               .filter(Q(pk__in=mapped_ids) | ~Q(reported_numbers='') | Q(n_calls__gt=0))
               .order_by('user__first_name', 'user__username'))
    out = []
    for d in devices:
        reported = [format_google_number(x) for x in d.reported_numbers.split(',') if x]
        out.append({
            'device': d, 'user': d.user, 'app_version': d.app_version or '',
            'sending_number': bool(reported) or bool(d.last_numbered_call and d.last_numbered_call == d.last_call),
            'reported': reported, 'last_call': d.last_call, 'last_seen': d.last_seen_at,
        })
    return out


def _annotate_reporting(numbers):
    """
    n.reporting_phones: phones whose app (v1.3+) currently reports this number in X-Google-Numbers;
    n.last_call: latest call that rang on it (CallEvent.receiving_number, else a Google Call enquiry).
    Three queries for the whole list.
    """
    from django.db.models import Max
    from leads.models_enquiry import EnquirySource, LeadEnquiry
    reporting = {}
    for dev in CallDevice.objects.exclude(reported_numbers='').select_related('user'):
        for num in dev.reported_numbers.split(','):
            reporting.setdefault(num, []).append(dev)
    by_event = dict(CallEvent.objects.filter(receiving_number__in=[n.number for n in numbers])
                    .values('receiving_number').annotate(last=Max('started_at')).values_list('receiving_number', 'last'))
    forms = {}
    for n in numbers:
        forms[n.number] = n.number
        forms[format_google_number(n.number)] = n.number
    by_enquiry = {}
    for stored, last in (LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL, google_call_number__in=list(forms))
                         .values('google_call_number').annotate(last=Max('occurred_at'))
                         .values_list('google_call_number', 'last')):
        key = forms[stored]
        by_enquiry[key] = max(filter(None, [by_enquiry.get(key), last]))
    for n in numbers:
        n.reporting_phones = reporting.get(n.number, [])
        n.last_call = max(filter(None, [by_event.get(n.number), by_enquiry.get(n.number)]), default=None)


@admin_required
def google_call_number_edit(request, pk):
    obj = get_object_or_404(GoogleCallNumber, pk=pk)
    form = GoogleCallNumberForm(instance=obj)
    if request.method == 'POST':
        form = GoogleCallNumberForm(request.POST, instance=obj)
        if form.is_valid():
            obj = form.save()
            messages.success(request, f"Google number {obj.formatted} saved.")
            return redirect('google_call_numbers')
    return render(request, 'admin/google_call_number_edit.html', {'form': form, 'obj': obj})


@admin_required
@require_POST
def google_call_number_toggle(request, pk):
    obj = get_object_or_404(GoogleCallNumber, pk=pk)
    obj.is_active = not obj.is_active
    obj.save(update_fields=['is_active', 'updated_at'])
    messages.success(request, f"Google number {obj.formatted} {'activated' if obj.is_active else 'deactivated'}.")
    return redirect('google_call_numbers')
