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

from .models import CallDevice, GoogleCallNumber, normalize_google_number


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
    numbers = GoogleCallNumber.objects.select_related('branch', 'device', 'device__user').order_by('-is_active', 'branch__name', 'number')
    return render(request, 'admin/google_call_numbers.html', {
        'numbers': numbers, 'form': form, 'unmapped': numbers.filter(is_active=True, device__isnull=True).count(),
    })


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
