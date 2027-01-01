from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render

from ledger.models import CURRENCIES, SystemSettings, UserPreferences


def _apply_preferences_post(prefs, post_data):
    """Validate and apply submitted UserPreferences fields; return list of errors."""
    valid_languages = {k for k, _ in UserPreferences.LANGUAGE_CHOICES}
    valid_date_formats = {k for k, _ in UserPreferences.DATE_FORMAT_CHOICES}
    valid_decimal_seps = {k for k, _ in UserPreferences.DECIMAL_SEP_CHOICES}
    valid_accents = {k for k, _ in UserPreferences.ACCENT_CHOICES}

    errors = []
    language = post_data.get('language', prefs.language)
    date_format = post_data.get('date_format', prefs.date_format)
    decimal_separator = post_data.get('decimal_separator', prefs.decimal_separator)
    accent_color = post_data.get('accent_color', prefs.accent_color)
    currency_symbol = post_data.get('currency_symbol', prefs.currency_symbol).strip()[:5]

    if language not in valid_languages:
        errors.append('Invalid language selection.')
    if date_format not in valid_date_formats:
        errors.append('Invalid date format selection.')
    if decimal_separator not in valid_decimal_seps:
        errors.append('Invalid decimal separator selection.')
    if accent_color not in valid_accents:
        errors.append('Invalid accent color selection.')

    if errors:
        return errors

    prefs.language = language
    prefs.date_format = date_format
    prefs.decimal_separator = decimal_separator
    prefs.currency_symbol = currency_symbol or prefs.currency_symbol
    prefs.currency_before = post_data.get('currency_before') == '1'
    prefs.accent_color = accent_color
    prefs.show_hidden_accounts = post_data.get('show_hidden_accounts') == '1'
    prefs.save()
    return []


@login_required
def preferences(request):
    prefs = UserPreferences.for_user(request.user)
    saved = False
    if request.method == 'POST':
        errors = _apply_preferences_post(prefs, request.POST)
        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            saved = True
    return render(request, 'ledger/preferences.html', {
        'prefs': prefs,
        'saved': saved,
    })


@login_required
def profile(request):
    user = request.user
    prefs = UserPreferences.for_user(user)
    saved_section = None

    if request.method == 'POST':
        section = request.POST.get('section')

        if section == 'identity':
            user.first_name = request.POST.get('first_name', '').strip()
            user.last_name = request.POST.get('last_name', '').strip()
            new_email = request.POST.get('email', '').strip()
            if new_email and new_email != user.email:
                user.email = new_email
            user.save()
            saved_section = 'identity'

        elif section == 'password':
            current = request.POST.get('current_password', '')
            new1 = request.POST.get('new_password1', '')
            new2 = request.POST.get('new_password2', '')
            if not user.check_password(current):
                messages.error(request, 'Current password is incorrect.')
            elif new1 != new2:
                messages.error(request, 'New passwords do not match.')
            else:
                try:
                    validate_password(new1, user=user)
                except ValidationError as exc:
                    for err in exc.messages:
                        messages.error(request, err)
                else:
                    user.set_password(new1)
                    user.save()
                    update_session_auth_hash(request, user)
                    saved_section = 'password'

        elif section == 'preferences':
            errors = _apply_preferences_post(prefs, request.POST)
            if errors:
                for err in errors:
                    messages.error(request, err)
            else:
                saved_section = 'preferences'

    return render(request, 'ledger/profile.html', {
        'prefs': prefs,
        'saved_section': saved_section,
    })


@login_required
def system_settings(request):
    if not request.user.is_staff:
        messages.error(request, 'Access denied.')
        return redirect('dashboard')

    sys_settings = SystemSettings.get()
    saved = False

    if request.method == 'POST':
        sys_settings.exchange_rate_api_key = request.POST.get('exchange_rate_api_key', '').strip()
        sys_settings.exchange_rate_provider = request.POST.get('exchange_rate_provider', 'frankfurter')
        sys_settings.base_currency = request.POST.get('base_currency', 'EUR').strip().upper()[:3]
        sys_settings.maintenance_mode = request.POST.get('maintenance_mode') == '1'
        sys_settings.registration_open = request.POST.get('registration_open') == '1'
        sys_settings.notes = request.POST.get('notes', '').strip()
        sys_settings.save()
        saved = True

    return render(request, 'ledger/system_settings.html', {
        'prefs': UserPreferences.for_user(request.user),
        'sys': sys_settings,
        'saved': saved,
        'currencies': CURRENCIES,
    })
