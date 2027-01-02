from collections import defaultdict
from datetime import date as date_type
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render

from ledger.models import CURRENCIES, Account, Split
from ledger.services.prices import PriceLookupCache


@login_required
def accounts_overview(request):
    all_accounts = list(Account.objects.all())

    direct = defaultdict(lambda: Decimal('0'))
    for row in Split.objects.values('account_id').annotate(
        total=Sum(Coalesce('quantity_num', 'value_num'))
    ):
        direct[row['account_id']] = row['total'] or Decimal('0')

    by_id = {a.pk: a for a in all_accounts}
    for a in all_accounts:
        a.child_list = []
    children_map = defaultdict(list)
    for a in all_accounts:
        if a.parent_id and a.parent_id in by_id:
            children_map[a.parent_id].append(a.pk)
            by_id[a.parent_id].child_list.append(a)

    today = date_type.today()
    price_cache = PriceLookupCache(max_date=today)
    cum_cache = {}
    missing_prices = set()

    def cum_balance(acc_id, visiting=None):
        if acc_id in cum_cache:
            return cum_cache[acc_id]
        if visiting is None:
            visiting = set()
        if acc_id in visiting:
            return Decimal('0')
        visiting.add(acc_id)
        acc = by_id[acc_id]
        total = direct[acc_id]
        for child_id in children_map[acc_id]:
            child = by_id[child_id]
            child_total = cum_balance(child_id, visiting)
            if child_total == Decimal('0'):
                continue
            if child.commodity_mnemonic == acc.commodity_mnemonic:
                total += child_total
            else:
                rate = price_cache.get(child.commodity_mnemonic, acc.commodity_mnemonic, today)
                if rate is not None:
                    total += child_total * rate
                else:
                    missing_prices.add(f'{child.commodity_mnemonic}/{acc.commodity_mnemonic}')
        visiting.remove(acc_id)
        cum_cache[acc_id] = total
        return total

    for a in all_accounts:
        a.cum_balance = cum_balance(a.pk) * a.normal_balance

    def flatten(nodes, depth=0, ancestor_has_more=None, seen=None):
        if ancestor_has_more is None:
            ancestor_has_more = []
        if seen is None:
            seen = set()
        result = []
        sorted_nodes = sorted(nodes, key=lambda x: x.name)
        for i, node in enumerate(sorted_nodes):
            if node.pk in seen:
                continue
            seen.add(node.pk)
            is_last = (i == len(sorted_nodes) - 1)
            result.append({
                'account': node,
                'depth': depth,
                'has_children': bool(node.child_list),
                'ancestor_has_more': list(ancestor_has_more),
            })
            if node.child_list:
                result.extend(flatten(node.child_list, depth + 1, ancestor_has_more + [not is_last], seen))
        return result

    raw_roots = [a for a in all_accounts if a.parent_id is None]
    if len(raw_roots) == 1 and (raw_roots[0].placeholder or raw_roots[0].name == 'Root Account'):
        roots = raw_roots[0].child_list
    else:
        roots = raw_roots

    flat = flatten(sorted(roots, key=lambda x: x.name))

    return render(request, 'ledger/accounts.html', {
        'flat': flat,
        'missing_prices': sorted(missing_prices),
    })


def _sorted_parent_accounts(exclude_account=None):
    """Return candidate parent accounts sorted alphabetically by full path."""
    accounts = list(Account.objects.all())
    by_id = {a.pk: a for a in accounts}

    def _full_path(acct):
        parts = []
        cur = acct
        visited = set()
        while cur is not None and cur.pk not in visited:
            visited.add(cur.pk)
            parts.append(cur.name)
            cur = by_id.get(cur.parent_id) if cur.parent_id else None
        return ':'.join(reversed(parts))

    excluded_ids = set()
    if exclude_account is not None:
        excluded_ids.add(exclude_account.pk)
        changed = True
        while changed:
            changed = False
            for a in accounts:
                if a.pk not in excluded_ids and a.parent_id in excluded_ids:
                    excluded_ids.add(a.pk)
                    changed = True

    entries = [
        (a, _full_path(a))
        for a in accounts
        if a.pk not in excluded_ids
    ]
    entries.sort(key=lambda item: item[1].lower())
    for a, path in entries:
        a.cached_full_path = path
    return [a for a, _ in entries]


def _account_form_ctx(all_accounts, instance=None, post=None):
    """Build template context for the account form."""
    if post:
        initial = {
            'name': post.get('name', ''),
            'code': post.get('code', ''),
            'account_type': post.get('account_type', ''),
            'parent_id': post.get('parent', ''),
            'description': post.get('description', ''),
            'commodity_namespace': post.get('commodity_namespace', Account.NAMESPACE_CURRENCY),
            'commodity_mnemonic': post.get('commodity_mnemonic', 'EUR'),
            'smallest_fraction': post.get('smallest_fraction', '100'),
            'hidden': post.get('hidden') == '1',
            'placeholder': post.get('placeholder') == '1',
            'notes': post.get('notes', ''),
        }
    elif instance:
        initial = {
            'name': instance.name,
            'code': instance.code,
            'account_type': instance.account_type,
            'parent_id': str(instance.parent_id) if instance.parent_id else '',
            'description': instance.description,
            'commodity_namespace': instance.commodity_namespace,
            'commodity_mnemonic': instance.commodity_mnemonic,
            'smallest_fraction': str(instance.smallest_fraction),
            'hidden': instance.hidden,
            'placeholder': instance.placeholder,
            'notes': instance.notes,
        }
    else:
        initial = {
            'name': '', 'code': '', 'account_type': '', 'parent_id': '',
            'description': '',
            'commodity_namespace': Account.NAMESPACE_CURRENCY,
            'commodity_mnemonic': 'EUR',
            'smallest_fraction': '100',
            'hidden': False, 'placeholder': False, 'notes': '',
        }
    return {
        'all_accounts': all_accounts,
        'parent_accounts_json': [
            {
                'id': a.pk,
                'name': getattr(a, 'cached_full_path', None) or a.full_path(),
            }
            for a in all_accounts
        ],
        'type_choices': Account.TYPE_CHOICES,
        'namespace_choices': Account.NAMESPACE_CHOICES,
        'fraction_choices': Account.FRACTION_CHOICES,
        'currencies': CURRENCIES,
        'account': instance,
        'initial': initial,
    }


@login_required
def account_new(request):
    all_accounts = _sorted_parent_accounts()
    errors = []

    if request.method == 'POST':
        errors = _save_account(request, None)
        if not errors:
            messages.success(request, 'Account created.')
            return redirect('accounts_overview')

    ctx = _account_form_ctx(all_accounts, post=request.POST if errors else None)
    ctx['errors'] = errors
    return render(request, 'ledger/account_form.html', ctx)


@login_required
def account_edit(request, account_id):
    acct = get_object_or_404(Account, pk=account_id)
    all_accounts = _sorted_parent_accounts(exclude_account=acct)
    errors = []

    if request.method == 'POST':
        errors = _save_account(request, acct)
        if not errors:
            messages.success(request, 'Account saved.')
            return redirect('accounts_overview')

    ctx = _account_form_ctx(all_accounts, instance=acct, post=request.POST if errors else None)
    ctx['errors'] = errors
    return render(request, 'ledger/account_form.html', ctx)


def _save_account(request, acct):
    errors = []
    name = request.POST.get('name', '').strip()
    if not name:
        errors.append('Account name is required.')
    parent_id = request.POST.get('parent', '').strip()
    parent = None
    if parent_id:
        try:
            parent = Account.objects.get(pk=parent_id)
            if acct:
                if parent.pk == acct.pk:
                    errors.append('An account cannot be its own parent.')
                else:
                    cur = parent
                    visited = set()
                    while cur is not None and cur.pk not in visited:
                        visited.add(cur.pk)
                        if cur.pk == acct.pk:
                            errors.append('Cannot set a descendant account as parent (would create a cycle).')
                            break
                        cur = cur.parent
        except (Account.DoesNotExist, ValueError, TypeError):
            errors.append('Selected parent account does not exist.')

    account_type = request.POST.get('account_type', '').strip()
    valid_types = [t[0] for t in Account.TYPE_CHOICES]
    if account_type not in valid_types:
        errors.append('Invalid account type.')

    if errors:
        return errors

    commodity_namespace = request.POST.get('commodity_namespace', Account.NAMESPACE_CURRENCY)
    commodity_mnemonic = request.POST.get('commodity_mnemonic', 'EUR').strip().upper() or 'EUR'
    try:
        smallest_fraction = int(request.POST.get('smallest_fraction', '100'))
        if smallest_fraction not in [1, 10, 100, 1000]:
            smallest_fraction = 100
    except ValueError:
        smallest_fraction = 100

    if acct is None:
        acct = Account()
    acct.name = name
    acct.code = request.POST.get('code', '').strip()
    acct.account_type = account_type
    acct.parent = parent
    acct.commodity_namespace = commodity_namespace
    acct.commodity_mnemonic = commodity_mnemonic
    acct.smallest_fraction = smallest_fraction
    acct.description = request.POST.get('description', '').strip()
    acct.notes = request.POST.get('notes', '').strip()
    acct.hidden = request.POST.get('hidden') == '1'
    acct.placeholder = request.POST.get('placeholder') == '1'
    acct.save()
    return []
