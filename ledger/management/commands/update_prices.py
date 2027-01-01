from django.core.management.base import BaseCommand, CommandError

from ledger.services.prices import (
    fetch_and_store_frankfurter_rates,
    validate_price_params,
)


class Command(BaseCommand):
    help = 'Download currency exchange rates from api.frankfurter.app (ECB data)'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=90,
                            help='Number of past days to download (default: 90)')
        parser.add_argument('--base', type=str, default='EUR',
                            help='Base currency (default: EUR)')

    def handle(self, *args, **options):
        try:
            base, days = validate_price_params(options['base'], options['days'])
        except ValueError as exc:
            raise CommandError(str(exc))

        self.stdout.write(f'Downloading {base} rates for the last {days} day(s)…')
        try:
            result = fetch_and_store_frankfurter_rates(base, days)
        except Exception as e:
            self.stderr.write(self.style.ERROR(f'Download failed: {e}'))
            return

        if not result['dates']:
            self.stdout.write(self.style.WARNING('No rates returned.'))
            return

        self.stdout.write(self.style.SUCCESS(
            f"Done: {result['created']} created, {result['updated']} updated across {result['dates']} trading days."
        ))
