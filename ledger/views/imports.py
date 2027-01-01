from datetime import date as date_type
import os
import tempfile

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import connection
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from ledger.amex_import import import_file as import_amex_file
from ledger.cedolino_import import import_file as import_cedolino_file
from ledger.fineco_import import import_file as import_fineco_file
from ledger.gnucash_import import import_file as import_gnucash_file
from ledger.models import Account, ImportJob

from .common import _make_throttled_progress_cb


def _max_upload_bytes():
    import ledger.views as views_pkg
    return views_pkg._MAX_UPLOAD_BYTES


def _run_background_import(job_id, tmp_path, runner):
    """Execute an import runner in a background thread with throttled progress and cleanup."""
    connection.close()
    progress_cb = _make_throttled_progress_cb(job_id)

    try:
        ImportJob.objects.filter(pk=job_id).update(status=ImportJob.RUNNING)
        stats = runner(tmp_path, progress_cb)
        job = ImportJob.objects.get(pk=job_id)
        job.status = ImportJob.DONE
        job.set_result(stats)
        job.phase = 'Done'
        job.save(update_fields=['status', 'result_json', 'phase'])
    except Exception as exc:
        ImportJob.objects.filter(pk=job_id).update(
            status=ImportJob.ERROR,
            error_msg=str(exc),
            phase='Error',
        )
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        connection.close()


def _start_import_job(user, uploaded, suffix, kind, runner):
    """Persist an uploaded file to a temp path, create an ImportJob, and start its worker thread."""
    import ledger.views as views_pkg

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        for chunk in uploaded.chunks():
            tmp.write(chunk)
        tmp_path = tmp.name

    job = ImportJob.objects.create(user=user, kind=kind)
    thread = views_pkg.threading.Thread(
        target=_run_background_import,
        args=(job.pk, tmp_path, runner),
        daemon=True,
    )
    thread.start()
    return job


@login_required
def import_gnucash(request):
    if request.method == 'POST' and request.FILES.get('gnucash_file'):
        uploaded = request.FILES['gnucash_file']
        if uploaded.size > _max_upload_bytes():
            messages.error(request, 'File is too large (maximum 25 MB).')
            return render(request, 'ledger/import.html')

        job = _start_import_job(
            request.user,
            uploaded,
            '.gnucash',
            ImportJob.GNUCASH,
            lambda path, cb: import_gnucash_file(path, progress_cb=cb),
        )
        return redirect('import_job_status', job_id=job.pk)

    return render(request, 'ledger/import.html')


@login_required
def import_job_status(request, job_id):
    job = get_object_or_404(ImportJob, pk=job_id, user=request.user)
    templates_by_kind = {
        ImportJob.FINECO: 'ledger/import_fineco_progress.html',
        ImportJob.AMEX: 'ledger/import_amex_progress.html',
        ImportJob.CEDOLINO: 'ledger/import_cedolino_progress.html',
    }
    template = templates_by_kind.get(job.kind, 'ledger/import_progress.html')
    return render(request, template, {'job': job})


@login_required
def import_job_progress(request, job_id):
    job = get_object_or_404(ImportJob, pk=job_id, user=request.user)
    data = {
        'status': job.status,
        'phase': job.phase,
        'progress': job.progress,
        'total': job.total,
        'result': job.get_result() if job.status == ImportJob.DONE else None,
        'error': job.error_msg if job.status == ImportJob.ERROR else None,
    }
    return JsonResponse(data)


@login_required
def import_fineco(request):
    bank_accounts = Account.objects.filter(account_type=Account.BANK, hidden=False).order_by('name')
    credit_accounts = Account.objects.filter(account_type=Account.CREDIT, hidden=False).order_by('name')
    errors = []

    if request.method == 'POST':
        account_id = request.POST.get('account_id')
        card_account_id = request.POST.get('card_account_id')
        account = Account.objects.filter(pk=account_id, account_type=Account.BANK).first() if account_id else None
        card_account = Account.objects.filter(pk=card_account_id, account_type=Account.CREDIT).first() if card_account_id else None
        uploaded = request.FILES.get('fineco_file')

        if account is None:
            errors.append('Please choose a target bank account.')
        if card_account is None:
            errors.append('Please choose a target credit card account.')
        if not uploaded:
            errors.append('Please choose a PDF file.')
        elif uploaded.size > _max_upload_bytes():
            errors.append('File is too large (maximum 25 MB).')

        if not errors:
            acct_pk = account.pk
            card_pk = card_account.pk

            def _run(path, cb):
                return import_fineco_file(
                    path,
                    Account.objects.get(pk=acct_pk),
                    card_account=Account.objects.get(pk=card_pk),
                    progress_cb=cb,
                )

            job = _start_import_job(request.user, uploaded, '.pdf', ImportJob.FINECO, _run)
            return redirect('import_job_status', job_id=job.pk)

    return render(request, 'ledger/import_fineco.html', {
        'bank_accounts': bank_accounts,
        'credit_accounts': credit_accounts,
        'errors': errors,
    })


@login_required
def import_amex(request):
    credit_accounts = Account.objects.filter(account_type=Account.CREDIT, hidden=False).order_by('name')
    errors = []

    if request.method == 'POST':
        account_id = request.POST.get('account_id')
        account = Account.objects.filter(pk=account_id, account_type=Account.CREDIT).first() if account_id else None
        uploaded = request.FILES.get('amex_file')

        if account is None:
            errors.append('Please choose a target credit card account.')
        if not uploaded:
            errors.append('Please choose a PDF file.')
        elif uploaded.size > _max_upload_bytes():
            errors.append('File is too large (maximum 25 MB).')

        if not errors:
            acct_pk = account.pk

            def _run(path, cb):
                return import_amex_file(path, Account.objects.get(pk=acct_pk), progress_cb=cb)

            job = _start_import_job(request.user, uploaded, '.pdf', ImportJob.AMEX, _run)
            return redirect('import_job_status', job_id=job.pk)

    return render(request, 'ledger/import_amex.html', {
        'credit_accounts': credit_accounts,
        'errors': errors,
    })


@login_required
def import_cedolino(request):
    accounts = Account.objects.filter(hidden=False, placeholder=False).order_by('name')
    errors = []

    if request.method == 'POST':
        account_id = request.POST.get('account_id')
        post_date_str = request.POST.get('post_date', '')
        account = Account.objects.filter(pk=account_id).first() if account_id else None
        uploaded = request.FILES.get('cedolino_file')

        post_date = None
        if post_date_str:
            try:
                post_date = date_type.fromisoformat(post_date_str)
            except ValueError:
                pass

        if account is None:
            errors.append('Please choose a target account.')
        if post_date is None:
            errors.append('Please choose a valid post date.')
        if not uploaded:
            errors.append('Please choose a PDF file.')
        elif uploaded.size > _max_upload_bytes():
            errors.append('File is too large (maximum 25 MB).')

        if not errors:
            acct_pk = account.pk
            target_date = post_date

            def _run(path, cb):
                return import_cedolino_file(
                    path, Account.objects.get(pk=acct_pk), target_date, progress_cb=cb
                )

            job = _start_import_job(request.user, uploaded, '.pdf', ImportJob.CEDOLINO, _run)
            return redirect('import_job_status', job_id=job.pk)

    return render(request, 'ledger/import_cedolino.html', {
        'accounts': accounts,
        'default_date': date_type.today().isoformat(),
        'errors': errors,
    })
